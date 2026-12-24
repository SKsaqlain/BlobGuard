# BlobGuard

A local simulation of large-file uploads to S3-style storage: direct-to-storage
multipart uploads, failure handling, and storage events that keep the database
up to date.

```
Browser ──1. start upload──────────► Backend ──► Postgres (status)
   │    ◄─2. presigned part URLs───  ▲
   │                                 │ 4. event: ObjectCreated
   └──3. PUT parts──► Toxiproxy ──► Storage
```

## Layout

```
BlobGuard/
├── docker-compose.yml
├── frontend/          nginx: serves the page, forwards /api to the backend
│   ├── Dockerfile
│   ├── nginx.conf
│   └── index.html
├── backend/           FastAPI: signs URLs, tracks status, receives events
│   ├── Dockerfile
│   ├── requirements.txt
│   └── app/
├── storage/           RustFS settings (stock image)
│   └── rustfs.env
├── .env.example       names of the required secrets
└── scripts/           init-env.sh, e2e.py
```

Compose also runs `db` (Postgres), `toxiproxy` (injects faults between the
browser and storage) and a one-off `setup` job (bucket, CORS, event rule).

## Run

Needs Docker with Compose.

```sh
scripts/init-env.sh             # once: writes random credentials to .env
docker compose up -d --build
open http://localhost:8000
python3 scripts/e2e.py          # end-to-end checks, can take a few minutes
docker compose down             # add -v to wipe the data
```

## Secrets

Credentials live only in `.env`, which git ignores. Commit `.env.example`, never
`.env`. Postgres stores its password when its volume is first created, so after
changing it run `docker compose down -v`, which wipes the local data.

## Status flow

`PENDING → UPLOADING → COMPLETING → AVAILABLE`, or `FAILED` (wrong size),
`ABORTED` (client cancelled) or `EXPIRED` (abandoned). The last four are final.

Only a check against storage sets `AVAILABLE`. The `resolved_by` column shows
whether the storage event (`webhook`) or the periodic job (`reconciler`) did it.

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

**Missed events.** Disable the webhook, upload, and watch the row stay at
`COMPLETING` until the event is redelivered or the reconciler repairs it.

```sh
curl -X POST 'localhost:8000/admin/webhook?enabled=false'
curl -X POST 'localhost:8000/admin/reconcile?stale_after=0'
curl -X POST 'localhost:8000/admin/webhook?enabled=true'
```

## Settings

Environment variables on the `backend` service, in seconds.

| Name | Default | Meaning |
|---|---|---|
| `URL_TTL` | 900 | Lifetime of a presigned part URL |
| `RECONCILE_EVERY` | 60 | How often the reconciler runs |
| `STALE_AFTER` | 60 | Idle time before a row is checked against storage |
| `EXPIRE_AFTER` | 3600 | Idle time before an unfinished upload is aborted |

`EXPIRE_AFTER` counts from the last time a part URL was requested, so it must be
longer than the slowest single part takes.

## Not production ready

- No user authentication, and the `/admin` routes are open.
- Credentials are plain environment variables and traffic is plain HTTP.
- Content is checked by size only, not by checksum or file type.
- A crash between creating a multipart upload and saving its row leaves it in
  storage. On AWS, a lifecycle rule for incomplete uploads covers this.
