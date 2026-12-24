"""Rules that keep the database in step with what storage really holds."""
import logging

from . import db, storage

log = logging.getLogger("uvicorn.error")


def confirm(row: dict, source: str) -> dict:
    """Ask storage about the object and record the answer.

    The webhook and the reconciler both come through here. It is safe to call
    any number of times and in any order.
    """
    if row["status"] not in db.OPEN:
        return row
    meta = storage.head(row["object_key"])
    if meta is None:
        return row
    size = meta["ContentLength"]
    if size != row["declared_size"]:
        storage.s3.delete_object(Bucket=storage.BUCKET, Key=row["object_key"])
        error = f"size mismatch: declared {row['declared_size']}, stored {size}"
        return db.transition(row["id"], "FAILED", source, error)
    log.info("upload %s AVAILABLE (confirmed by %s)", row["id"], source)
    return db.transition(row["id"], "AVAILABLE", source)


def reconcile(stale_after: int, expire_after: int) -> dict:
    """Repair rows whose event never arrived and expire abandoned uploads."""
    rows = db.query(
        "SELECT *, extract(epoch FROM now() - updated_at) AS idle FROM uploads "
        "WHERE status = ANY(%s) AND updated_at <= now() - make_interval(secs => %s)",
        (list(db.OPEN), stale_after),
    )
    result = {"checked": len(rows), "resolved": 0, "expired": 0, "errors": 0}
    for row in rows:
        try:
            if confirm(row, "reconciler")["status"] not in db.OPEN:
                result["resolved"] += 1
            elif row["idle"] >= expire_after:
                if row["upload_id"]:
                    storage.abort(row["object_key"], row["upload_id"])
                db.transition(row["id"], "EXPIRED", "reconciler", "no activity")
                result["expired"] += 1
        except Exception:
            log.exception("reconcile failed for %s", row["id"])
            result["errors"] += 1
    return result
