import asyncio
import math
import os
import re
import uuid
from contextlib import asynccontextmanager
from urllib.parse import unquote_plus

from botocore.exceptions import ClientError
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import db, lifecycle, storage

MIB = 1024 * 1024
PART_SIZE = 16 * MIB
MAX_PARTS = 10_000
MAX_SIZE = 5 * 1024 * 1024 * MIB  # 5 TiB, the S3 object limit
URL_TTL = int(os.getenv("URL_TTL", "900"))
RECONCILE_EVERY = int(os.getenv("RECONCILE_EVERY", "60"))
STALE_AFTER = int(os.getenv("STALE_AFTER", "60"))
EXPIRE_AFTER = int(os.getenv("EXPIRE_AFTER", "3600"))

# Demo switch: when False the webhook answers 503, as if the receiver were down.
webhook_enabled = True


async def reconcile_forever():
    while True:
        await asyncio.sleep(RECONCILE_EVERY)
        try:
            await run_in_threadpool(lifecycle.reconcile, STALE_AFTER, EXPIRE_AFTER)
        except Exception:
            lifecycle.log.exception("reconcile pass failed")


@asynccontextmanager
async def lifespan(_app):
    db.query(db.SCHEMA)
    task = asyncio.create_task(reconcile_forever())
    yield
    task.cancel()


app = FastAPI(title="BlobGuard", lifespan=lifespan)


class NewUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=MAX_SIZE)


def make_key(upload_pk: uuid.UUID, filename: str) -> str:
    return f"uploads/{upload_pk}/{re.sub(r'[^A-Za-z0-9._-]', '_', filename)}"


def find(upload_pk: uuid.UUID) -> dict:
    row = db.get(upload_pk)
    if row is None:
        raise HTTPException(404, "unknown upload")
    return row


def find_multipart(upload_pk: uuid.UUID) -> dict:
    row = find(upload_pk)
    if row["status"] not in db.OPEN or not row["upload_id"]:
        raise HTTPException(409, f"upload is {row['status']}")
    return row


@app.api_route("/", methods=["GET", "HEAD"])  # RustFS health-checks with HEAD /
def root():
    return {"service": "backend"}


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/api/uploads", status_code=201)
def create_upload(body: NewUpload):
    pk = uuid.uuid4()
    key = make_key(pk, body.filename)
    part_size = max(PART_SIZE, math.ceil(body.size / MAX_PARTS))
    upload_id = storage.s3.create_multipart_upload(Bucket=storage.BUCKET, Key=key)["UploadId"]
    db.query(
        "INSERT INTO uploads (id, filename, object_key, declared_size, part_size, upload_id, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'PENDING')",
        (pk, body.filename, key, body.size, part_size, upload_id),
    )
    return find(pk)


@app.get("/api/uploads")
def list_uploads():
    return db.query("SELECT * FROM uploads ORDER BY created_at DESC LIMIT 50")


@app.get("/api/uploads/{pk}")
def get_upload(pk: uuid.UUID):
    return find(pk)


@app.post("/api/uploads/{pk}/parts/{number}/url")
def sign_part(pk: uuid.UUID, number: int, ttl: int = URL_TTL):
    row = find_multipart(pk)
    if not 1 <= number <= math.ceil(row["declared_size"] / row["part_size"]):
        raise HTTPException(422, "part number out of range")
    url = storage.signer.generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": storage.BUCKET,
            "Key": row["object_key"],
            "UploadId": row["upload_id"],
            "PartNumber": number,
        },
        ExpiresIn=max(1, min(ttl, URL_TTL)),
    )
    db.query(
        "UPDATE uploads SET status = 'UPLOADING', updated_at = now() "
        "WHERE id = %s AND status = ANY(%s)",
        (pk, list(db.OPEN)),
    )
    return {"url": url}


@app.get("/api/uploads/{pk}/parts")
def uploaded_parts(pk: uuid.UUID):
    """What storage already has, so a client can resume."""
    row = find_multipart(pk)
    parts = storage.list_parts(row["object_key"], row["upload_id"])
    return [{"number": p["PartNumber"], "size": p["Size"]} for p in parts]


@app.post("/api/uploads/{pk}/complete")
def complete(pk: uuid.UUID):
    row = find(pk)
    if row["status"] == "AVAILABLE":
        return row
    row = find_multipart(pk)
    try:
        # Part list and ETags come from storage, not from the client.
        parts = storage.list_parts(row["object_key"], row["upload_id"])
        received = sum(p["Size"] for p in parts)
        if received != row["declared_size"]:
            raise HTTPException(409, f"have {received} of {row['declared_size']} bytes")
        db.transition(pk, "COMPLETING")
        storage.s3.complete_multipart_upload(
            Bucket=storage.BUCKET,
            Key=row["object_key"],
            UploadId=row["upload_id"],
            MultipartUpload={
                "Parts": [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in parts]
            },
        )
    except ClientError as e:
        # A repeated "complete" finds the multipart upload already gone.
        if e.response["Error"]["Code"] != "NoSuchUpload" or not storage.head(row["object_key"]):
            raise
    # Deliberately not marked AVAILABLE here: the storage event does that.
    return find(pk)


@app.delete("/api/uploads/{pk}")
def abort_upload(pk: uuid.UUID):
    row = find_multipart(pk)
    if storage.head(row["object_key"]):
        raise HTTPException(409, "object is already stored")
    storage.abort(row["object_key"], row["upload_id"])
    return db.transition(pk, "ABORTED", "client")


@app.post("/api/proxy-upload")
async def proxy_upload(request: Request, filename: str):
    """The naive way, kept for comparison: the whole file passes through the service."""
    pk = uuid.uuid4()
    key = make_key(pk, filename)
    declared = int(request.headers.get("content-length", 0))
    await run_in_threadpool(
        db.query,
        "INSERT INTO uploads (id, filename, object_key, declared_size, status) "
        "VALUES (%s, %s, %s, %s, 'UPLOADING')",
        (pk, filename, key, declared),
    )
    body = await request.body()  # all of it in memory
    await run_in_threadpool(storage.s3.put_object, Bucket=storage.BUCKET, Key=key, Body=body)
    return await run_in_threadpool(find, pk)


@app.post("/webhooks/s3")
def s3_event(payload: dict, authorization: str = Header("")):
    if authorization != f"Bearer {os.environ['WEBHOOK_TOKEN']}":
        raise HTTPException(401, "bad token")
    if not webhook_enabled:
        raise HTTPException(503, "webhook disabled for demo")
    for record in payload.get("Records", []):
        key = unquote_plus(record["s3"]["object"]["key"])
        for row in db.query("SELECT * FROM uploads WHERE object_key = %s", (key,)):
            # An error here returns 500, so storage keeps the event and retries.
            lifecycle.confirm(row, "webhook")
    return {"ok": True}


@app.post("/admin/webhook")
def toggle_webhook(enabled: bool):
    global webhook_enabled
    webhook_enabled = enabled
    return {"enabled": webhook_enabled}


@app.post("/admin/reconcile")
def run_reconcile(stale_after: int = STALE_AFTER, expire_after: int = EXPIRE_AFTER):
    return lifecycle.reconcile(stale_after, expire_after)
