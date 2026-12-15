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
import math
import os
import random
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

import db
import seed

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

MAX_SEED_EVENTS = 200
MAX_IMPORT_BYTES = 5_000_000
MAX_IMPORT_EVENTS = 2_000
MAX_BODY_BYTES = 5_000_000
SEND_TIMEOUT = 2.0


async def read_body(request: Request, limit: int | None = None) -> bytes:
    """Stream the body in, aborting the moment the cap is exceeded.

    Checking Content-Length first is not enough: chunked bodies have no
    length, and reading the whole stream before checking would buffer
    however much the sender feels like sending.
    """
    if limit is None:
        limit = MAX_BODY_BYTES
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, "request body is too large")
        chunks.append(chunk)
    return b"".join(chunks)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    if os.environ.get("WI_SEED_ON_START") == "1" and not db.list_events(limit=1):
        count = max(1, min(MAX_SEED_EVENTS, int(os.environ.get("WI_SEED_COUNT", "20"))))
        seed.generate(count=count)
    yield


app = FastAPI(title="webhook-inspector", version="0.1.0", lifespan=lifespan)

# Localhost names only by default: a Host header pointing anywhere else is
# refused, which stops DNS-rebinding pages reaching a loopback instance.
# Extend with WI_ALLOWED_HOSTS=host1,host2 when serving deliberately.
_allowed_hosts = ["127.0.0.1", "localhost", "testserver"]
_allowed_hosts += [h.strip() for h in os.environ.get("WI_ALLOWED_HOSTS", "").split(",") if h.strip()]
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts)


@app.middleware("http")
async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    # Browsers send Origin on cross-origin requests. The dashboard is
    # same-origin, so an /api call whose Origin host differs from the Host
    # is a foreign page driving the local API (import, seed, replay) —
    # refuse it. Non-browser clients send no Origin and pass through.
    origin = request.headers.get("origin")
    if (
        request.url.path.startswith("/api")
        and origin
        and urlparse(origin).netloc != request.headers.get("host", "")
    ):
        response = JSONResponse({"detail": "cross-origin API request refused"}, status_code=403)
    else:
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
            # Close it: the dashboard reconnects on close and resyncs,
            # whereas a forgotten socket looks "live" forever.
            try:
                await ws.close()
            except Exception:
                pass


@app.websocket("/ws")
async def websocket(ws: WebSocket) -> None:
    origin = ws.headers.get("origin")
    if origin and urlparse(origin).netloc != ws.headers.get("host", ""):
        await ws.close(code=1008)
        return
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

HEADER_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _safe_header_value(value: str) -> bool:
    if any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 for ch in value):
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def validated_headers(headers: dict[str, str]) -> dict[str, str]:
    """Rule/replay response headers must be sendable as-is.

    Anything else either breaks the response for every matching capture
    (non-latin-1 values, CR/LF in values) or is junk. Reject at input time.
    """
    if len(headers) > 64:
        raise ValueError("too many headers (max 64)")
    total = 0
    for name, value in headers.items():
        if not HEADER_TOKEN_RE.match(name or ""):
            raise ValueError(f"invalid header name: {name!r}")
        if not isinstance(value, str) or not _safe_header_value(value):
            raise ValueError(f"invalid value for header {name!r}")
        total += len(name) + len(value)
        if total > 16_384:
            raise ValueError("headers are too large")
    return headers


def _norm_bucket(value: Any) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("bucket must not be empty")
    if len(text) > 128:
        raise ValueError("bucket is too long")
    return text


def _norm_method(value: Any) -> str:
    text = str(value).strip().upper()
    if text != "*" and not HEADER_TOKEN_RE.match(text):
        raise ValueError("invalid method")
    return text


def _norm_path_pattern(value: Any) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("path_pattern must not be empty")
    if len(text) > 2048:
        raise ValueError("path_pattern is too long")
    return text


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
        and HEADER_TOKEN_RE.match(k or "")
        and _safe_header_value(str(v))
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


def _require_http_url(url: str, label: str = "url") -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, f"{label} must be an http(s) URL")
    if parsed.username or parsed.password:
        raise HTTPException(400, f"{label} must not contain credentials")


@app.api_route("/proxy/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def proxy(path: str, request: Request) -> Response:
    target = request.query_params.get("target") or request.headers.get("x-target-url")
    if not target:
        raise HTTPException(400, "pass ?target=https://api.example.com/... or an X-Target-Url header")
    _require_http_url(target, "target")

    # Everything except the target selector is forwarded upstream.
    forwarded_params = [(k, v) for k, v in request.query_params.multi_items() if k != "target"]
    hop_by_hop = {"host", "content-length", "connection", "x-target-url", "accept-encoding"}
    forward_headers = {k: v for k, v in request.headers.items() if k.lower() not in hop_by_hop}

    started = time.perf_counter()
    raw = await read_body(request)
    upstream_status = 502
    upstream_headers: httpx.Headers | dict[str, str] = {}
    upstream_body = b""
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
            async with client.stream(
                request.method,
                target,
                content=raw,
                headers=forward_headers,
                params=forwarded_params or None,
            ) as upstream:
                upstream_status = upstream.status_code
                upstream_headers = upstream.headers
                chunks: list[bytes] = []
                total = 0
                async for chunk in upstream.aiter_bytes():
                    if total < MAX_BODY_BYTES:
                        piece = chunk[: MAX_BODY_BYTES - total]
                        chunks.append(piece)
                        total += len(piece)
                upstream_body = b"".join(chunks)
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
        status=upstream_status,
        duration_ms=duration,
        source="proxy",
    )
    await broadcast(event)

    passthrough = {
        k: v
        for k, v in upstream_headers.items()
        if k.lower() not in {"content-length", "content-encoding", "transfer-encoding", "connection"}
    }
    return Response(content=upstream_body, status_code=upstream_status, headers=passthrough)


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


def _export_lines(bucket: str | None):
    for event in db.iter_events(bucket):
        yield json.dumps(event) + "\n"


@app.get("/api/export")
async def api_export(bucket: str | None = None) -> Response:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", bucket or "all").strip("-") or "all"
    filename = f"webhook-inspector-{slug}.ndjson"
    return StreamingResponse(
        _export_lines(bucket),
        media_type="application/x-ndjson",
        headers={"content-disposition": f'attachment; filename="{filename}"'},
    )


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _import_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    headers: dict[str, str] = {}
    for name, value in list(raw_headers.items())[:64]:
        if not isinstance(name, str) or not HEADER_TOKEN_RE.match(name):
            continue
        if isinstance(value, str):
            text = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            text = str(value)
        else:
            continue
        if _safe_header_value(text) and len(text) <= 8192:
            headers[name] = text
    return headers


@app.post("/api/import")
async def api_import(request: Request) -> dict[str, int]:
    raw_bytes = await read_body(request, limit=MAX_IMPORT_BYTES)

    raw = raw_bytes.decode("utf-8", "replace")
    created = 0
    skipped = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if created >= MAX_IMPORT_EVENTS:
            skipped += 1
            continue
        try:
            item = json.loads(line, parse_constant=_reject_constant)
            if not isinstance(item, dict):
                raise ValueError("line is not an object")

            status = item.get("status") or 200
            if isinstance(status, bool) or not isinstance(status, int) or not (100 <= status <= 599):
                raise ValueError("status out of range")
            duration = float(item.get("duration_ms") or 0)
            if not math.isfinite(duration) or not (0 <= duration <= 3_600_000):
                raise ValueError("duration_ms out of range")

            body = item.get("body") or ""
            if isinstance(body, str) and body.startswith("base64:"):
                data = base64.b64decode(body[7:], validate=True)
            elif isinstance(body, str):
                data = body.encode()
            else:
                data = json.dumps(body).encode()
            if len(data) > MAX_BODY_BYTES:
                raise ValueError("body too large")

            event = db.insert_event(
                bucket=_norm_bucket(item.get("bucket") or "imported"),
                method=_norm_method(item.get("method") or "POST"),
                path=str(item.get("path") or "/imported")[:2048],
                query=str(item.get("query") or "")[:8192],
                headers=_import_headers(item.get("headers")),
                body=data,
                status=status,
                duration_ms=duration,
                source="import",
            )
            await broadcast(event)
            created += 1
        except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            # One poison line must not abort the import or half-commit it.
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

    @field_validator("bucket")
    @classmethod
    def _check_bucket(cls, value: str) -> str:
        return _norm_bucket(value)

    @field_validator("method")
    @classmethod
    def _check_method(cls, value: str) -> str:
        return _norm_method(value)

    @field_validator("path_pattern")
    @classmethod
    def _check_path_pattern(cls, value: str) -> str:
        return _norm_path_pattern(value)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        return validated_headers(value)


@app.get("/api/rules")
async def api_rules(
    bucket: str | None = None,
    limit: int = Query(default=1000, ge=1, le=1000),
) -> dict[str, Any]:
    return {"rules": db.list_rules(bucket, limit=limit)}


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

    @field_validator("bucket")
    @classmethod
    def _check_bucket(cls, value: str | None) -> str | None:
        return None if value is None else _norm_bucket(value)

    @field_validator("method")
    @classmethod
    def _check_method(cls, value: str | None) -> str | None:
        return None if value is None else _norm_method(value)

    @field_validator("path_pattern")
    @classmethod
    def _check_path_pattern(cls, value: str | None) -> str | None:
        return None if value is None else _norm_path_pattern(value)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return None if value is None else validated_headers(value)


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

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        return validated_headers(value)


@app.post("/api/replay")
async def api_replay(payload: ReplayIn) -> dict[str, Any]:
    _require_http_url(payload.url)
    started = time.perf_counter()
    status = 502
    response_headers: dict[str, str] = {}
    response_body = b""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            async with client.stream(
                payload.method.upper(),
                payload.url,
                headers=payload.headers,
                params=payload.query or None,
                content=payload.body.encode() if payload.body else None,
            ) as r:
                status = r.status_code
                response_headers = dict(r.headers)
                chunks: list[bytes] = []
                total = 0
                async for chunk in r.aiter_bytes():
                    if total < MAX_BODY_BYTES:
                        piece = chunk[: MAX_BODY_BYTES - total]
                        chunks.append(piece)
                        total += len(piece)
                response_body = b"".join(chunks)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"request failed: {exc}") from exc

    duration = (time.perf_counter() - started) * 1000
    event = db.insert_event(
        bucket="replay",
        method=payload.method,
        path=payload.url,
        query=urlencode(payload.query),
        headers={k.lower(): v for k, v in payload.headers.items()},
        body=payload.body.encode(),
        status=status,
        duration_ms=duration,
        source="replay",
    )
    await broadcast(event)
    return {
        "status": status,
        "duration_ms": round(duration, 2),
        "headers": response_headers,
        "body": response_body.decode("utf-8", "replace")[:100_000],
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
