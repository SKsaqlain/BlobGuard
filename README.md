# BlobGuard

A local simulation of large-file uploads to S3-style storage. It shows how to:

- send a file **straight from the browser to storage**, using URLs the backend signs
- upload in **parts**, so a failure costs one part and not the whole file
- keep the database accurate with **storage events** and a **reconciler**

**Contents:** [Quick start](#quick-start) ·
[The big picture](#the-big-picture) ·
[One upload, step by step](#one-upload-step-by-step) ·
[API reference](#api-reference) ·
[Presigned URLs](#how-presigned-urls-work) ·
[Multipart and stitching](#how-multipart-upload-and-stitching-work) ·
[Files on disk](#where-the-data-lives) ·
[Inside each container](#inside-each-container) ·
[Status and failures](#status-and-failure-handling) ·
[Experiments](#experiments) ·
[Reference](#reference)

---

## Quick start

Needs Docker with Compose.

```sh
scripts/init-env.sh             # once: writes random credentials to .env
docker compose up -d --build
open http://localhost:8000
python3 scripts/e2e.py          # end-to-end checks, can take a few minutes
docker compose down             # add -v to wipe the data
```

## The big picture

The one idea to remember: **the backend handles permission and bookkeeping,
storage handles bytes.**

```mermaid
flowchart LR
    B[Browser]
    F["frontend<br/>nginx :8000"]
    A["backend<br/>FastAPI :8000"]
    D[("db<br/>Postgres")]
    T["toxiproxy<br/>:9000"]
    S[("storage<br/>RustFS :9000")]

    B -- "page + /api calls" --> F --> A
    A -- "upload status" --> D
    A -- "create, list, complete, head" --> S
    B == "file bytes (PUT parts)" ==> T ==> S
    S -- "event: object created" --> A
```

| Container | Job | Reachable from your machine |
|---|---|---|
| `frontend` | Serves the page, forwards `/api`, `/admin`, `/webhooks` to the backend | `localhost:8000` |
| `backend` | Signs URLs, tracks status, receives events, reconciles | only through `frontend` |
| `db` | One table of upload rows | no |
| `storage` | S3-compatible object store | only through `toxiproxy` |
| `toxiproxy` | Sits between browser and storage to inject faults | `localhost:9000`, control on `8474` |
| `setup` | Runs once, then exits: bucket, CORS, event rule, proxy route | no |

Containers find each other by service name (`backend`, `storage`, `db`) on the
private network Compose creates. Those names mean nothing to your browser, which
is why it uses `localhost`.

### Startup order

1. `db` starts and passes its health check.
2. `backend` starts, creates the `uploads` table if missing, starts the
   reconciler, and reports healthy.
3. `storage` and `frontend` start. `toxiproxy` starts on its own.
4. `setup` runs [setup.py](backend/app/setup.py): creates the bucket, sets CORS,
   tells storage to send `s3:ObjectCreated:*` events to the webhook, and creates
   the Toxiproxy route from `:9000` to `storage:9000`.

## One upload, step by step

A 40 MB file, split into parts of 16, 16 and 8 MB.

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as Backend
    participant D as Postgres
    participant S as Storage

    B->>A: POST /api/uploads (filename, size)
    A->>S: CreateMultipartUpload
    S-->>A: upload_id
    A->>D: insert row, PENDING
    A-->>B: id, part_size

    loop each part, three at a time
        B->>A: POST /api/uploads/{id}/parts/{n}/url
        A->>D: UPLOADING
        A-->>B: presigned URL
        B->>S: PUT the bytes of part n (through Toxiproxy)
        S-->>B: 200 and the part's ETag
    end

    B->>A: POST /api/uploads/{id}/complete
    A->>S: ListParts
    A->>D: COMPLETING
    A->>S: CompleteMultipartUpload
    A-->>B: current row
    S->>A: POST /webhooks/s3 (ObjectCreated)
    A->>S: HeadObject (does it exist, is the size right?)
    A->>D: AVAILABLE, resolved_by = webhook
    B->>A: GET /api/uploads (every 2 s)
    A-->>B: AVAILABLE
```

The event and the `complete` response race each other, so `complete` may already
return `AVAILABLE`.

### What the page does

All of it is in [index.html](frontend/index.html), in plain JavaScript:

- `openUpload` looks in `localStorage` for an unfinished upload of the same file
  (matched by name, size and modified time). If found, it asks for the parts
  already stored.
- `directUpload` cuts the file with `file.slice()`, which reads nothing until the
  bytes are sent, and runs three workers over the missing part numbers.
- `sendPart` tries each part up to six times with exponential backoff, asking for
  a **fresh URL every time**.
- `put` uses `XMLHttpRequest` for progress events, and aborts after 30 seconds
  without progress.
- `refresh` reloads the status table every 2 seconds.

## API reference

All paths are on `http://localhost:8000`. The code is in
[main.py](backend/app/main.py).

| Method and path | Purpose | Errors |
|---|---|---|
| `POST /api/uploads` | Start an upload | 422 bad input |
| `GET /api/uploads` | Latest 50 rows | |
| `GET /api/uploads/{id}` | One row | 404 |
| `POST /api/uploads/{id}/parts/{n}/url` | Signed URL for part `n` | 404, 409 not open, 422 bad `n` |
| `GET /api/uploads/{id}/parts` | Parts storage already has | 404, 409 |
| `POST /api/uploads/{id}/complete` | Assemble the object | 404, 409 bytes missing |
| `DELETE /api/uploads/{id}` | Cancel | 404, 409 |
| `POST /api/proxy-upload?filename=` | Upload through the backend, for comparison | |
| `POST /webhooks/s3` | Storage events | 401 bad token, 503 disabled |
| `POST /admin/webhook?enabled=` | Turn the webhook off or on | |
| `POST /admin/reconcile` | Run the reconciler now | |

### `POST /api/uploads`

```json
{"filename": "demo file.bin", "size": 41943040}
```

The backend makes an ID, builds the object key
`uploads/<id>/<sanitised filename>`, chooses a part size (16 MiB, or larger so
there are never more than 10,000 parts), asks storage for an `upload_id` and
saves the row. It returns `201`:

```json
{
  "id": "2ea0cd31-33cf-46f0-a341-9049f976ff1c",
  "filename": "demo file.bin",
  "object_key": "uploads/2ea0cd31-33cf-46f0-a341-9049f976ff1c/demo_file.bin",
  "declared_size": 41943040,
  "part_size": 16777216,
  "upload_id": "NTRlNzQyMGUt...",
  "status": "PENDING",
  "resolved_by": null,
  "error": null
}
```

(`created_at` and `updated_at` are omitted here.)

### `POST /api/uploads/{id}/parts/{n}/url`

Returns `{"url": "http://localhost:9000/uploads/uploads/..."}` and marks the row
`UPLOADING`. Signing is pure computation: the backend does not contact storage.
`?ttl=` shortens the URL's life, up to `URL_TTL`.

The browser then sends `PUT <url>` with the raw bytes of that part. Storage
answers `200` with an `ETag` header, the MD5 of the part.

### `GET /api/uploads/{id}/parts`

```json
[{"number": 1, "size": 16777216}, {"number": 2, "size": 16777216}]
```

This comes from storage (`ListParts`), not the database. It is what makes resume
reliable: the client never has to remember what succeeded.

### `POST /api/uploads/{id}/complete`

No body. The backend:

1. lists the parts in storage
2. refuses with `409` unless their sizes add up to `declared_size`
3. marks the row `COMPLETING`
4. sends storage the part numbers and ETags (`CompleteMultipartUpload`)
5. returns the row, **without** marking it `AVAILABLE` itself

Calling it twice is safe.

### `DELETE /api/uploads/{id}`

Aborts the multipart upload, which discards its parts, and marks the row
`ABORTED`. Refused with `409` once the object exists.

### `POST /api/proxy-upload?filename=big.bin`

The body is the raw file. The backend reads **all of it into memory**, then does
one `PutObject`. It exists to show why you shouldn't do this: memory grows with
file size, a restart loses everything, and nothing can be resumed. One
`PutObject` is also limited to 5 GiB on S3.

### `POST /webhooks/s3`

Called by storage, with `Authorization: Bearer <WEBHOOK_TOKEN>`. A real event,
trimmed:

```json
{
  "EventName": "s3:ObjectCreated:CompleteMultipartUpload",
  "Records": [{
    "eventName": "s3:ObjectCreated:CompleteMultipartUpload",
    "s3": {
      "bucket": {"name": "uploads"},
      "object": {
        "key": "probe-capture%2Fobj.bin",
        "size": 11534336,
        "eTag": "32486c27098bc4f64fde605a1ab4e863-3"
      }
    }
  }]
}
```

The key is **URL-encoded**, so the backend decodes it, finds the row, and calls
`confirm`. It trusts nothing else in the event: size and existence come from its
own `HeadObject`. Any error returns `500`, so storage keeps the event and
retries.

### `POST /admin/reconcile?stale_after=0&expire_after=3600`

```json
{"checked": 1, "resolved": 1, "expired": 0, "errors": 0}
```

### Do an upload by hand

This is the whole protocol with no page involved. Needs `curl` and `jq`.

```sh
dd if=/dev/urandom of=demo.bin bs=1m count=20          # 2 parts: 16 MiB + 4 MiB
SIZE=$(wc -c < demo.bin | tr -d ' ')

ID=$(curl -s localhost:8000/api/uploads -H 'Content-Type: application/json' \
  -d "{\"filename\":\"demo.bin\",\"size\":$SIZE}" | jq -r .id)

for N in 1 2; do
  URL=$(curl -s -X POST localhost:8000/api/uploads/$ID/parts/$N/url | jq -r .url)
  dd if=demo.bin bs=16m skip=$((N-1)) count=1 2>/dev/null |
    curl -s -X PUT --data-binary @- -H 'Content-Type:' "$URL"
done

curl -s localhost:8000/api/uploads/$ID/parts | jq
curl -s -X POST localhost:8000/api/uploads/$ID/complete | jq .status
sleep 2
curl -s localhost:8000/api/uploads/$ID | jq '{status, resolved_by}'
rm demo.bin
```

## How presigned URLs work

Storage needs proof that a request is allowed. The browser must not have the
secret key, so the backend signs one specific request in advance.

```
http://localhost:9000/uploads/uploads/<id>/demo_file.bin     bucket / object key
  ?uploadId=...&partNumber=2                                 which part
  &X-Amz-Algorithm=AWS4-HMAC-SHA256                          Signature Version 4
  &X-Amz-Credential=<access key>/<date>/us-east-1/s3/...     who signed
  &X-Amz-Date=20261224T192207Z&X-Amz-Expires=900             valid for 15 minutes
  &X-Amz-SignedHeaders=host
  &X-Amz-Signature=<hex>                                     HMAC of all the above
```

The backend computes an HMAC of the method, path, query and `Host` header with a
key derived from the secret. Storage computes the same thing and compares. So:

- changing the key, part number or expiry makes it invalid
- it only works for the host it was signed for. The backend therefore has two S3
  clients in [storage.py](backend/app/storage.py): `s3` calls `storage:9000`,
  while `signer` signs for `localhost:9000`
- the file content is **not** covered, so anyone holding the URL can upload any
  bytes to that part until it expires. That is why size is checked afterwards

**CORS** is a separate, browser-only rule. The page comes from port 8000 and
uploads to port 9000, a different origin, so the browser first sends an `OPTIONS`
request. `setup` configures the bucket to allow `http://localhost:8000`.

## How multipart upload and stitching work

S3 multipart upload is three operations:

| Step | What storage does |
|---|---|
| `CreateMultipartUpload` | Returns an `upload_id`. No object exists yet |
| `UploadPart` (number, bytes) | Stores that part aside and returns its ETag. Any order, in parallel. Re-sending a number replaces it |
| `CompleteMultipartUpload` (numbers, ETags) | Checks the list and publishes one object |

Every part except the last must be at least 5 MiB. There can be at most 10,000.

**The parts are not glued into one big file.** After completion, RustFS still
holds them separately, and a metadata file records their order and sizes:

```
/data/uploads/probe-capture/obj.bin/          an object is a directory
├── xl.meta                                   metadata: part list, sizes, ETag
└── ad92e19e-.../                             data directory
    ├── part.1        5,243,040 bytes         5 MiB + checksums
    ├── part.1.meta
    ├── part.2        5,243,040 bytes
    ├── part.2.meta
    ├── part.3        1,048,608 bytes         1 MiB + checksum
    └── part.3.meta
```

"Stitching" is therefore a metadata update, not a copy of the data. On a
download, storage reads the parts in order and streams them as one object. A
range request that straddles two parts returns the right bytes.

Each part file is 32 bytes larger per 1 MiB than its content: a checksum per
block, used to detect corruption on disk.

**ETags.** For a multipart object the ETag is *not* the MD5 of the file. It is
the MD5 of the parts' MD5 digests, followed by the part count:

```
ETag = md5( md5(part1) + md5(part2) + md5(part3) ) + "-3"
```

To check a whole file end to end you need your own checksum. BlobGuard does not
do this yet.

This layout is specific to RustFS. AWS S3 behaves the same through the API but
does not document how it stores data.

## Where the data lives

| Data | Where | Survives `docker compose down`? |
|---|---|---|
| Objects and unfinished parts | volume `blobguard_s3data`, at `/data` in `storage` | yes |
| Upload rows | volume `blobguard_pgdata`, in `db` | yes |
| Undelivered events | `/tmp/rustfs-events` in `storage` | **no** |
| Resume pointer | the browser's `localStorage` | yes, it is in your browser |

`down -v` deletes both volumes.

Docker volumes live inside Docker's Linux VM, so you won't find them in Finder.
Look from inside the container:

```sh
docker compose exec storage ls -R /data/uploads          # finished objects
docker compose exec storage ls /data/.rustfs.sys/multipart   # unfinished uploads
```

- **Unfinished parts** sit under `/data/.rustfs.sys/multipart/<hash>/<upload>/`.
  Completing moves them into the object's directory. Aborting deletes them. Left
  alone, they use disk space forever, which is why abandoned uploads are expired.
- **Small objects** have no part files. Their bytes are stored inside `xl.meta`.

## Inside each container

### frontend: nginx

One master process and several workers
([nginx.conf](frontend/nginx.conf), [Dockerfile](frontend/Dockerfile)).

- Serves `index.html` from disk.
- Forwards `/api`, `/admin` and `/webhooks` to `backend:8000`. The browser sees
  one origin for both page and API, so API calls need no CORS.
- `proxy_request_buffering off` streams request bodies through instead of saving
  them first. `client_max_body_size 0` removes the upload size limit.
- `resolver 127.0.0.11` is Docker's DNS, so a recreated backend with a new IP is
  still found.

The HTML is copied into the image, so rebuild after editing it:
`docker compose up -d --build frontend`.

### backend: Uvicorn and FastAPI

One Python process.

- **Uvicorn** accepts HTTP. **FastAPI** routes requests and validates input.
- Ordinary `def` handlers run in a thread pool, so a slow storage call does not
  block other requests. `proxy_upload` is `async` and hands blocking calls to
  that pool.
- A background task runs the reconciler every 60 seconds.
- **boto3** is the S3 client. **psycopg** talks to Postgres, with a new
  connection per query: simple, but not what you'd do under load.

| File | What is in it |
|---|---|
| [main.py](backend/app/main.py) | Routes and settings |
| [lifecycle.py](backend/app/lifecycle.py) | `confirm` and `reconcile` |
| [storage.py](backend/app/storage.py) | The two S3 clients and helpers |
| [db.py](backend/app/db.py) | Table definition and status changes |
| [setup.py](backend/app/setup.py) | One-off provisioning |

The webhook on/off switch is held in memory, so restarting the backend turns the
webhook back on.

### storage: RustFS

One process serving the S3 API on port 9000 over the `/data` volume.

- Checks each request's signature, whether it is in headers or in the URL.
- Keeps bucket settings (CORS, event rules) under `/data/.rustfs.sys`.
- On object creation, writes the event to its queue directory, then POSTs it to
  the webhook. If delivery fails, the event stays queued and is retried. Events
  can arrive more than once.
- Its documentation says it also sends `HEAD /` to the webhook's host as a
  health check, so the backend answers that route.

Settings are in [rustfs.env](storage/rustfs.env). Credentials come from `.env`.

### db: Postgres

The usual Postgres processes, with data in `/var/lib/postgresql/data`. One table,
`uploads`:

| Column | Meaning |
|---|---|
| `id` | Upload ID used in the API |
| `object_key` | Where the object goes in the bucket, unique |
| `declared_size` | What the client said it would send |
| `part_size`, `upload_id` | Multipart details, empty for proxy uploads |
| `status`, `resolved_by`, `error` | Current state and who set it |
| `created_at`, `updated_at` | `updated_at` drives the reconciler |

```sh
docker compose exec db psql -U postgres -c \
  'SELECT filename, status, resolved_by, updated_at FROM uploads ORDER BY created_at DESC LIMIT 10'
```

### toxiproxy

A TCP proxy from `:9000` to `storage:9000`. It forwards bytes unchanged, so
signatures still match. "Toxics" added through its API on port 8474 slow or
break connections. It only affects the browser's path: backend calls go straight
to storage.

It keeps its route in memory. After restarting it, run `docker compose up -d` so
`setup` recreates the route.

## Status and failure handling

```mermaid
stateDiagram-v2
    [*] --> PENDING: upload created
    PENDING --> UPLOADING: URL signed
    UPLOADING --> COMPLETING: complete called
    COMPLETING --> AVAILABLE: confirmed in storage
    UPLOADING --> AVAILABLE: proxy upload confirmed
    COMPLETING --> FAILED: wrong size
    UPLOADING --> ABORTED: client cancels
    UPLOADING --> EXPIRED: idle too long
    AVAILABLE --> [*]
    FAILED --> [*]
    ABORTED --> [*]
    EXPIRED --> [*]
```

The diagram shows the usual paths. The exact rule is simpler: `PENDING`,
`UPLOADING` and `COMPLETING` are **open** and can move to any other status.
`AVAILABLE`, `FAILED`, `ABORTED` and `EXPIRED` are **final**.

### Why the database can't go stale

Storage is the source of truth, and the database catches up in two ways:

1. **Push:** storage sends an event.
2. **Pull:** the reconciler looks at rows that have been open and unchanged for
   60 seconds.

Both call `confirm` in [lifecycle.py](backend/app/lifecycle.py):

```
row already final?          → do nothing
object not in storage?      → do nothing
size differs from declared? → delete the object, FAILED
otherwise                   → AVAILABLE
```

`db.transition` updates a row only `WHERE status` is still open. Together this
means duplicate, late, out-of-order or replayed events change nothing.

If the object is still missing and the row has been idle for an hour, the
reconciler aborts the upload and marks it `EXPIRED`.

### Failure by failure

| What goes wrong | What handles it |
|---|---|
| Connection drops during a part | Browser retries that part with backoff |
| URL expires | Each retry asks for a new URL |
| Tab closed or reloaded | Same file picked again: `ListParts`, send the rest |
| Upload abandoned | Reconciler expires it and frees the parts |
| `complete` sent twice | Second call finds the object and returns the row |
| Parts missing at `complete` | `409`, nothing is published |
| Event lost or backend down | Storage retries, and the reconciler checks anyway |
| Event duplicated | `confirm` ignores final rows |
| Forged event | Token required, and storage is checked before any change |

## Experiments

Make a test file: `dd if=/dev/urandom of=big.bin bs=1m count=500`

**Proxy versus direct.** Run `docker stats`, then use each upload button. The
proxy path holds the whole file in the backend's memory. Run
`docker compose restart backend` during a proxy upload and it has to start over.

**Slow network, then resume.** Throttle storage, start a direct upload, reload
the page, and upload the same file again. Only missing parts are sent.

```sh
curl -X POST localhost:8474/proxies/s3/toxics \
  -d '{"name":"slow","type":"bandwidth","stream":"upstream","attributes":{"rate":2000}}'
curl -X DELETE localhost:8474/proxies/s3/toxics/slow
```

**Dropped connections.** About 30% of new connections are reset, and the
affected parts retry with backoff.

```sh
curl -X POST localhost:8474/proxies/s3/toxics \
  -d '{"name":"reset","type":"reset_peer","stream":"upstream","toxicity":0.3,"attributes":{"timeout":100}}'
curl -X DELETE localhost:8474/proxies/s3/toxics/reset
```

**Missed events.** Turn the webhook off and upload a file. The row stays at
`COMPLETING`. Then run the reconciler, or turn the webhook back on and wait for
redelivery.

```sh
curl -X POST 'localhost:8000/admin/webhook?enabled=false'
curl -X POST 'localhost:8000/admin/reconcile?stale_after=0'
curl -X POST 'localhost:8000/admin/webhook?enabled=true'
```

**Watch it happen.** `docker compose logs -f backend` shows each request and who
confirmed each upload. In the browser's Network tab, API calls go to port 8000
and part uploads to port 9000.

## Reference

### Layout

```
BlobGuard/
├── docker-compose.yml
├── frontend/          nginx and the page
├── backend/           FastAPI application
├── storage/           RustFS settings (stock image)
├── scripts/           init-env.sh, e2e.py
└── .env.example       names of the required secrets
```

### Settings

Environment variables of the backend, in seconds. To change one, add it under
`x-api-env` in [docker-compose.yml](docker-compose.yml).

| Name | Default | Meaning |
|---|---|---|
| `URL_TTL` | 900 | Lifetime of a presigned part URL |
| `RECONCILE_EVERY` | 60 | How often the reconciler runs |
| `STALE_AFTER` | 60 | Idle time before a row is checked against storage |
| `EXPIRE_AFTER` | 3600 | Idle time before an unfinished upload is aborted |

`EXPIRE_AFTER` counts from the last time a part URL was requested, so it must be
longer than the slowest single part takes.

### Secrets

Credentials live only in `.env`, which git ignores. Commit `.env.example`, never
`.env`. Postgres stores its password when its volume is first created, so after
changing it run `docker compose down -v`, which wipes the local data.

### Not production ready

- No user authentication, and the `/admin` routes are open.
- Credentials are plain environment variables and traffic is plain HTTP.
- Content is checked by size only, not by checksum or file type.
- A crash between creating a multipart upload and saving its row leaves it in
  storage. On AWS, a lifecycle rule for incomplete uploads covers this.
- Picking a file again just after its upload completed, before the row turns
  `AVAILABLE`, can fail until the event or the reconciler catches up.
