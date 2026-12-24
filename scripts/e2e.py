#!/usr/bin/env python3
"""End-to-end checks against the running stack. Standard library only."""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "http://localhost:8000"
TOXI = "http://localhost:8474"
MIB = 1024 * 1024


def webhook_token():
    if "WEBHOOK_TOKEN" in os.environ:
        return os.environ["WEBHOOK_TOKEN"]
    lines = (Path(__file__).parent.parent / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)["WEBHOOK_TOKEN"]


def call(method, url, body=None, headers=None, timeout=60):
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        headers = {**(headers or {}), "Content-Type": "application/json"}
    req = urllib.request.Request(url, body, headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            status, raw, hdrs = res.status, res.read(), res.headers
    except urllib.error.HTTPError as e:
        status, raw, hdrs = e.code, e.read(), e.headers
    try:
        return status, json.loads(raw), hdrs
    except ValueError:
        return status, raw, hdrs


def api(method, path, body=None, expect=(200, 201), headers=None):
    status, data, _ = call(method, API + path, body, headers)
    assert status in expect, f"{method} {path} -> {status} {data}"
    return data


def new(size, name="big file (1).bin"):
    return api("POST", "/api/uploads", {"filename": name, "size": size})


def part_url(upload, n, ttl=900):
    return api("POST", f"/api/uploads/{upload['id']}/parts/{n}/url?ttl={ttl}")["url"]


def send(upload, data, n):
    size = upload["part_size"]
    status, body, _ = call("PUT", part_url(upload, n), data[(n - 1) * size : n * size])
    assert status == 200, (status, body)


def wait_for(upload, status, seconds=60):
    end = time.time() + seconds
    while True:
        row = api("GET", f"/api/uploads/{upload['id']}")
        if row["status"] == status:
            return row
        assert time.time() < end, f"still {row['status']}, wanted {status}"
        time.sleep(0.5)


def happy_path_and_resume():
    data = os.urandom(40 * MIB)
    upload = new(len(data))
    send(upload, data, 1)
    have = api("GET", f"/api/uploads/{upload['id']}/parts")
    assert [p["number"] for p in have] == [1], have
    api("POST", f"/api/uploads/{upload['id']}/complete", expect=(409,))  # incomplete
    send(upload, data, 2)
    send(upload, data, 3)
    api("POST", f"/api/uploads/{upload['id']}/complete")
    row = wait_for(upload, "AVAILABLE")
    assert row["resolved_by"] == "webhook", row
    api("POST", f"/api/uploads/{upload['id']}/complete")  # repeat is harmless
    return row


def browser_cors():
    upload = new(MIB)
    origin = {"Origin": API, "Access-Control-Request-Method": "PUT"}
    status, _, hdrs = call("OPTIONS", part_url(upload, 1), headers=origin)
    assert status < 300 and hdrs["Access-Control-Allow-Origin"] == API, (status, dict(hdrs))


def duplicate_and_forged_events(row):
    event = {"Records": [{"s3": {"object": {"key": row["object_key"].replace("/", "%2F")}}}]}
    api("POST", "/webhooks/s3", event, expect=(401,))
    api("POST", "/webhooks/s3", event, headers={"Authorization": f"Bearer {webhook_token()}"})
    assert api("GET", f"/api/uploads/{row['id']}") == row


def expired_url():
    upload = new(MIB)
    url = part_url(upload, 1, ttl=1)
    time.sleep(3)
    status, _, _ = call("PUT", url, b"x" * MIB)
    assert status == 403, status
    send(upload, b"x" * MIB, 1)  # a fresh URL works


def connection_reset():
    upload = new(MIB)
    toxic = {"name": "reset", "type": "reset_peer", "stream": "upstream", "attributes": {"timeout": 100}}
    assert call("POST", f"{TOXI}/proxies/s3/toxics", toxic)[0] == 200
    url = part_url(upload, 1)
    try:
        status = call("PUT", url, b"x" * MIB, timeout=10)[0]
        raise AssertionError(f"expected a broken connection, got {status}")
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        pass
    finally:
        call("DELETE", f"{TOXI}/proxies/s3/toxics/reset")
    send(upload, b"x" * MIB, 1)


def wrong_size():
    upload = new(MIB)
    assert call("PUT", part_url(upload, 1), b"x" * (MIB + 7))[0] == 200
    api("POST", f"/api/uploads/{upload['id']}/complete", expect=(409,))
    api("DELETE", f"/api/uploads/{upload['id']}")
    wait_for(upload, "ABORTED", 1)


def webhook_down_reconciler_repairs():
    api("POST", "/admin/webhook?enabled=false")
    try:
        upload = new(MIB)
        send(upload, b"x" * MIB, 1)
        api("POST", f"/api/uploads/{upload['id']}/complete")
        time.sleep(3)
        wait_for(upload, "COMPLETING", 1)  # stale: stored, but the database missed it
        api("POST", "/admin/reconcile?stale_after=0&expire_after=3600")
        assert wait_for(upload, "AVAILABLE", 1)["resolved_by"] == "reconciler"
    finally:
        api("POST", "/admin/webhook?enabled=true")


def webhook_down_event_redelivered():
    api("POST", "/admin/webhook?enabled=false")
    try:
        upload = new(MIB)
        send(upload, b"x" * MIB, 1)
        api("POST", f"/api/uploads/{upload['id']}/complete")
        time.sleep(3)
    finally:
        api("POST", "/admin/webhook?enabled=true")
    # The background reconciler could also get here first, so report who did.
    return wait_for(upload, "AVAILABLE", 180)["resolved_by"]


def abandoned_upload_expires():
    upload = new(MIB)
    api("POST", "/admin/reconcile?stale_after=0&expire_after=0")
    wait_for(upload, "EXPIRED", 1)


def proxy_upload():
    row = api("POST", "/api/proxy-upload?filename=p.bin", os.urandom(5 * MIB))
    wait_for(row, "AVAILABLE")


if __name__ == "__main__":
    row = happy_path_and_resume()
    print("ok   multipart upload, resume, webhook marks AVAILABLE")
    for check in (browser_cors, lambda: duplicate_and_forged_events(row), expired_url,
                  connection_reset, wrong_size, webhook_down_reconciler_repairs,
                  webhook_down_event_redelivered, proxy_upload, abandoned_upload_expires):
        name = "duplicate_and_forged_events" if check.__name__ == "<lambda>" else check.__name__
        result = check()
        print(f"ok   {name}" + (f" (resolved by {result})" if result else ""), flush=True)
