"""webhook-inspector - catch, inspect and replay HTTP requests locally.

Run:
    uvicorn app:app --reload --port 8787

Then point anything at http://localhost:8787/hook/<bucket>/<whatever>
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import json
import os
import random
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import seed

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

MAX_SEED_EVENTS = 200
MAX_IMPORT_BYTES = 5_000_000
MAX_IMPORT_EVENTS = 2_000
MAX_BODY_BYTES = 5_000_000
SEND_TIMEOUT = 2.0


async def read_body(request: Request) -> bytes:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise HTTPException(413, "request body is too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(413, "request body is too large")
    return raw


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    if os.environ.get("WI_SEED_ON_START") == "1" and not db.list_events(limit=1):
        count = max(1, min(MAX_SEED_EVENTS, int(os.environ.get("WI_SEED_COUNT", "20"))))
        seed.generate(count=count)
    yield


app = FastAPI(title="webhook-inspector", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers.setdefault("x-content-type-options", "nosniff")
    response.headers.setdefault("x-frame-options", "DENY")
    response.headers.setdefault("referrer-policy", "no-referrer")
    response.headers.setdefault(
        "content-security-policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self' ws: wss:; frame-ancestors 'none'",
    )
    return response


# Connected dashboard sockets. Small enough that a plain set is fine.
clients: set[WebSocket] = set()


async def broadcast(event: dict[str, Any]) -> None:
    """Fan an event out to every dashboard. Best effort - drop dead sockets."""
    if not clients:
        return
    payload = json.dumps({"type": "event", "event": event})
    sockets = list(clients)

    async def send(ws: WebSocket) -> None:
        await asyncio.wait_for(ws.send_text(payload), timeout=SEND_TIMEOUT)

    results = await asyncio.gather(*(send(ws) for ws in sockets), return_exceptions=True)
    for ws, result in zip(sockets, results):
        if isinstance(result, Exception):
            clients.discard(ws)


@app.websocket("/ws")
async def websocket(ws: WebSocket) -> None:
    await ws.accept()
    clients.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "hello", "buckets": db.buckets()}))
        while True:
            # We never expect a message. Reading keeps the connection open and
            # lets a browser close frame end the loop cleanly.
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)


# ---------------------------------------------------------------------------
# mock rules
# ---------------------------------------------------------------------------


def match_rule(bucket: str, method: str, path: str) -> dict[str, Any] | None:
    """First enabled rule that matches wins. Rules are checked oldest first."""
    for rule in db.list_rules(bucket):
        if not rule["enabled"]:
            continue
        if rule["method"] not in ("*", "ANY", method.upper()):
            continue
        pattern = rule["path_pattern"] or "*"
        if fnmatch.fnmatchcase(path, pattern):
            return rule
    return None


def render_mock(rule: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """Build the mock reply once, so what we log is what we return."""
    if rule["failure_rate"] and random.randint(1, 100) <= rule["failure_rate"]:
        body = {"error": "injected failure", "rule": rule["id"], "failure_rate": rule["failure_rate"]}
        return 500, {"content-type": "application/json"}, json.dumps(body).encode()

    headers = {
        k.lower(): v
        for k, v in (rule["headers"] or {}).items()
        if k.lower() not in {"content-length", "transfer-encoding", "connection"}
    }
    headers.setdefault("content-type", "application/json")
    headers["x-mock-rule"] = rule["id"]
    return rule["status"], headers, (rule["body"] or "").encode()


# ---------------------------------------------------------------------------
# capture endpoints
# ---------------------------------------------------------------------------


async def capture(bucket: str, path: str, request: Request, source: str) -> Response:
    started = time.perf_counter()
    raw = await read_body(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    query = request.url.query or ""

    rule = match_rule(bucket, request.method, "/" + path)
    if rule:
        if rule["latency_ms"]:
            await asyncio.sleep(rule["latency_ms"] / 1000)
        status, resp_headers, resp_body = render_mock(rule)
    else:
        status, resp_headers, resp_body = 200, {"content-type": "application/json"}, b""

    duration = (time.perf_counter() - started) * 1000
    event = db.insert_event(
        bucket=bucket,
        method=request.method,
        path="/" + path,
        query=query,
        headers=headers,
        body=raw,
        status=status,
        duration_ms=duration,
        source=source,
    )

    if not rule:
        # Echo the id back so the caller can look the event up straight away.
        resp_body = json.dumps(
            {"ok": True, "bucket": bucket, "path": "/" + path, "id": event["id"]}
        ).encode()

    await broadcast(event)
    return Response(content=resp_body, status_code=status, headers=resp_headers)


@app.api_route("/hook/{bucket}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
@app.api_route("/hook/{bucket}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def hook(bucket: str, request: Request, path: str = "") -> Response:
    return await capture(bucket, path, request, "capture")


@app.api_route("/proxy/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def proxy(path: str, request: Request) -> Response:
    target = request.query_params.get("target") or request.headers.get("x-target-url")
    if not target:
        raise HTTPException(400, "pass ?target=https://api.example.com/... or an X-Target-Url header")

    # Everything except the target selector is forwarded upstream.
    forwarded_params = [(k, v) for k, v in request.query_params.multi_items() if k != "target"]
    hop_by_hop = {"host", "content-length", "connection", "x-target-url", "accept-encoding"}
    forward_headers = {k: v for k, v in request.headers.items() if k.lower() not in hop_by_hop}

    started = time.perf_counter()
    raw = await read_body(request)
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
            upstream = await client.request(
                request.method,
                target,
                content=raw,
                headers=forward_headers,
                params=forwarded_params or None,
            )
    except httpx.HTTPError as exc:
        duration = (time.perf_counter() - started) * 1000
        event = db.insert_event(
            bucket="proxy",
            method=request.method,
            path="/" + path,
            query=request.url.query or "",
            headers={k.lower(): v for k, v in request.headers.items()},
            body=raw,
            status=502,
            duration_ms=duration,
            source="proxy",
        )
        await broadcast(event)
        raise HTTPException(502, f"upstream request failed: {exc}") from exc

    duration = (time.perf_counter() - started) * 1000
    event = db.insert_event(
        bucket="proxy",
        method=request.method,
        path="/" + path,
        query=request.url.query or "",
        headers={k.lower(): v for k, v in request.headers.items()},
        body=raw,
        status=upstream.status_code,
        duration_ms=duration,
        source="proxy",
    )
    await broadcast(event)

    passthrough = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() not in {"content-length", "content-encoding", "transfer-encoding", "connection"}
    }
    return Response(content=upstream.content, status_code=upstream.status_code, headers=passthrough)


# ---------------------------------------------------------------------------
# json api used by the dashboard
# ---------------------------------------------------------------------------


@app.get("/api/events")
async def api_events(
    bucket: str | None = None,
    method: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    return {
        "events": db.list_events(bucket=bucket, method=method, status=status, q=q, limit=limit),
        "buckets": db.buckets(),
    }


@app.get("/api/events/{event_id}")
async def api_event(event_id: str) -> dict[str, Any]:
    event = db.get_event(event_id)
    if not event:
        raise HTTPException(404, "event not found")
    return event


@app.delete("/api/events")
async def api_clear_events(bucket: str | None = None) -> dict[str, Any]:
    return {"deleted": db.clear_events(bucket)}


@app.delete("/api/events/{event_id}")
async def api_delete_event(event_id: str) -> dict[str, bool]:
    db.delete_event(event_id)
    return {"ok": True}


@app.get("/api/export")
async def api_export(bucket: str | None = None) -> Response:
    events = db.list_events(bucket=bucket, limit=20000)
    payload = "\n".join(json.dumps(event) for event in events)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", bucket or "all").strip("-") or "all"
    filename = f"webhook-inspector-{slug}.ndjson"
    return Response(
        content=(payload + "\n") if payload else "",
        media_type="application/x-ndjson",
        headers={"content-disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/import")
async def api_import(request: Request) -> dict[str, int]:
    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise HTTPException(413, f"capture file is larger than {MAX_IMPORT_BYTES // 1_000_000} MB")

    raw = raw_bytes.decode("utf-8", "replace")
    created = 0
    skipped = 0
    for line in raw.splitlines():
        if created >= MAX_IMPORT_EVENTS:
            break
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            headers = item.get("headers")
            if not isinstance(headers, dict):
                headers = {}
            body = item.get("body") or ""
            if isinstance(body, str) and body.startswith("base64:"):
                data = base64.b64decode(body[7:])
            elif isinstance(body, str):
                data = body.encode()
            else:
                data = json.dumps(body).encode()
            event = db.insert_event(
                bucket=str(item.get("bucket") or "imported"),
                method=str(item.get("method") or "POST"),
                path=str(item.get("path") or "/imported"),
                query=str(item.get("query") or ""),
                headers=headers,
                body=data,
                status=int(item.get("status") or 200),
                duration_ms=float(item.get("duration_ms") or 0),
                source="import",
            )
            await broadcast(event)
            created += 1
        except (ValueError, TypeError, KeyError, AttributeError):
            skipped += 1
    return {"created": created, "skipped": skipped}


@app.delete("/api/buckets/{bucket}")
async def api_delete_bucket(bucket: str) -> dict[str, bool]:
    db.delete_bucket(bucket)
    return {"ok": True}


class RuleIn(BaseModel):
    bucket: str = "default"
    method: str = "*"
    path_pattern: str = "*"
    status: int = Field(default=200, ge=100, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = Field(default="", max_length=1_000_000)
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    failure_rate: int = Field(default=0, ge=0, le=100)


@app.get("/api/rules")
async def api_rules(bucket: str | None = None) -> dict[str, Any]:
    return {"rules": db.list_rules(bucket)}


@app.post("/api/rules")
async def api_create_rule(rule: RuleIn) -> dict[str, Any]:
    payload = rule.model_dump()
    payload["headers"] = json.dumps(payload["headers"])
    payload["enabled"] = 1
    return db.create_rule(payload)


class RulePatch(BaseModel):
    bucket: str | None = None
    method: str | None = None
    path_pattern: str | None = None
    status: int | None = Field(default=None, ge=100, le=599)
    headers: dict[str, str] | None = None
    body: str | None = Field(default=None, max_length=1_000_000)
    latency_ms: int | None = Field(default=None, ge=0, le=60_000)
    failure_rate: int | None = Field(default=None, ge=0, le=100)
    enabled: bool | None = None


@app.patch("/api/rules/{rule_id}")
async def api_update_rule(rule_id: str, patch: RulePatch) -> dict[str, Any]:
    updated = db.update_rule(rule_id, patch.model_dump(exclude_none=True))
    if not updated:
        raise HTTPException(404, "rule not found")
    return updated


@app.delete("/api/rules/{rule_id}")
async def api_delete_rule(rule_id: str) -> dict[str, bool]:
    db.delete_rule(rule_id)
    return {"ok": True}


class ReplayIn(BaseModel):
    method: str = "POST"
    url: str = Field(min_length=1, max_length=2048)
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, str] = Field(default_factory=dict)
    body: str = Field(default="", max_length=5_000_000)


@app.post("/api/replay")
async def api_replay(payload: ReplayIn) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.request(
                payload.method.upper(),
                payload.url,
                headers=payload.headers,
                params=payload.query or None,
                content=payload.body.encode() if payload.body else None,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"request failed: {exc}") from exc

    duration = (time.perf_counter() - started) * 1000
    event = db.insert_event(
        bucket="replay",
        method=payload.method,
        path=payload.url,
        query=json.dumps(payload.query),
        headers={k.lower(): v for k, v in payload.headers.items()},
        body=payload.body.encode(),
        status=r.status_code,
        duration_ms=duration,
        source="replay",
    )
    await broadcast(event)
    return {
        "status": r.status_code,
        "duration_ms": round(duration, 2),
        "headers": dict(r.headers),
        "body": r.text[:100_000],
        "event": event,
    }


@app.post("/api/seed")
async def api_seed(
    count: int = Query(default=12, ge=1, le=MAX_SEED_EVENTS),
    bucket: str = "demo",
) -> dict[str, Any]:
    count = max(1, min(MAX_SEED_EVENTS, count))
    events = seed.generate(count=count, bucket=bucket)
    for event in events:
        await broadcast(event)
        await asyncio.sleep(0.01)
    return {"created": len(events), "bucket": bucket}


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/stats")
async def api_stats(bucket: str | None = None) -> dict[str, Any]:
    return db.stats(bucket)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
