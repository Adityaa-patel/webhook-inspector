"""Tiny sqlite layer for webhook-inspector.

Everything lives in one file on purpose - it keeps the project easy to read
while the schema is still small.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DB_PATH = Path(os.environ.get("WI_DB", Path(__file__).with_name("webhooks.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          TEXT PRIMARY KEY,
    bucket      TEXT NOT NULL,
    method      TEXT NOT NULL,
    path        TEXT NOT NULL,
    query       TEXT NOT NULL DEFAULT '',
    headers     TEXT NOT NULL DEFAULT '{}',
    body        TEXT NOT NULL DEFAULT '',
    body_b64    INTEGER NOT NULL DEFAULT 0,
    size        INTEGER NOT NULL DEFAULT 0,
    status      INTEGER NOT NULL DEFAULT 200,
    duration_ms REAL NOT NULL DEFAULT 0,
    source      TEXT NOT NULL DEFAULT 'capture',
    created_at  REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_bucket_time ON events(bucket, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);

CREATE TABLE IF NOT EXISTS rules (
    id           TEXT PRIMARY KEY,
    bucket       TEXT NOT NULL,
    method       TEXT NOT NULL DEFAULT '*',
    path_pattern TEXT NOT NULL DEFAULT '*',
    status       INTEGER NOT NULL DEFAULT 200,
    headers      TEXT NOT NULL DEFAULT '{}',
    body         TEXT NOT NULL DEFAULT '',
    latency_ms   INTEGER NOT NULL DEFAULT 0,
    failure_rate INTEGER NOT NULL DEFAULT 0,
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   REAL NOT NULL
);
"""

RULES_EDITABLE = {
    "bucket",
    "method",
    "path_pattern",
    "status",
    "headers",
    "body",
    "latency_ms",
    "failure_rate",
    "enabled",
}

MAX_LATENCY_MS = 60_000


class Connection(sqlite3.Connection):
    """Close the handle when a `with` block ends, not just commit."""

    def __exit__(self, *exc_info):
        try:
            return super().__exit__(*exc_info)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    # One short-lived connection per operation. SQLite is quick enough here and
    # it avoids shared-connection locking headaches under uvicorn.
    conn = sqlite3.connect(DB_PATH, timeout=10, factory=Connection)
    conn.row_factory = sqlite3.Row
    return conn


def init() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)


def _event_out(row: Mapping[str, Any]) -> dict[str, Any]:
    body = row["body"] or ""
    if row["body_b64"]:
        body = "base64:" + body
    return {
        "id": row["id"],
        "bucket": row["bucket"],
        "method": row["method"],
        "path": row["path"],
        "query": row["query"],
        "headers": json.loads(row["headers"] or "{}"),
        "body": body,
        "size": row["size"],
        "status": row["status"],
        "duration_ms": round(row["duration_ms"], 2),
        "source": row["source"],
        "created_at": row["created_at"],
    }


def insert_event(
    *,
    bucket: str,
    method: str,
    path: str,
    query: str,
    headers: dict[str, str],
    body: bytes,
    status: int,
    duration_ms: float,
    source: str = "capture",
    created_at: float | None = None,
) -> dict[str, Any]:
    try:
        text = body.decode("utf-8")
        b64 = 0
        if text.startswith("base64:"):
            # The prefix is our binary sentinel on the way out, so a literal
            # text body starting with it must be encoded too, or it would be
            # decoded into different bytes on export/replay.
            text = base64.b64encode(body).decode("ascii")
            b64 = 1
    except UnicodeDecodeError:
        text = base64.b64encode(body).decode("ascii")
        b64 = 1

    event = {
        "id": uuid.uuid4().hex,
        "bucket": bucket,
        "method": method.upper(),
        "path": path,
        "query": query,
        "headers": json.dumps(headers),
        "body": text,
        "body_b64": b64,
        "size": len(body),
        "status": status,
        "duration_ms": duration_ms,
        "source": source,
        "created_at": created_at if created_at is not None else time.time(),
    }
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO events (id, bucket, method, path, query, headers, body,
                                body_b64, size, status, duration_ms, source, created_at)
            VALUES (:id, :bucket, :method, :path, :query, :headers, :body,
                    :body_b64, :size, :status, :duration_ms, :source, :created_at)
            """,
            event,
        )
    return _event_out(event)


def list_events(
    *,
    bucket: str | None = None,
    method: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM events WHERE 1=1"
    args: list[Any] = []
    if bucket:
        sql += " AND bucket = ?"
        args.append(bucket)
    if method:
        sql += " AND method = ?"
        args.append(method.upper())
    if status:
        status = status.lower()
        if len(status) == 3 and status.endswith("xx") and status[0].isdigit():
            base = int(status[0]) * 100
            sql += " AND status >= ? AND status < ?"
            args.extend([base, base + 100])
        elif status.isdigit():
            sql += " AND status = ?"
            args.append(int(status))
        else:
            # Unrecognised filter matches nothing, rather than everything.
            sql += " AND 1 = 0"
    if q:
        sql += " AND (body LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\' OR headers LIKE ? ESCAPE '\\')"
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        args.extend([like, like, like])
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(limit, 20000)))
    with connect() as conn:
        return [_event_out(r) for r in conn.execute(sql, args)]


def get_event(event_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return _event_out(row) if row else None


def delete_event(event_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))


def clear_events(bucket: str | None = None) -> int:
    with connect() as conn:
        if bucket:
            cur = conn.execute("DELETE FROM events WHERE bucket = ?", (bucket,))
        else:
            cur = conn.execute("DELETE FROM events")
        return cur.rowcount


def delete_bucket(bucket: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM events WHERE bucket = ?", (bucket,))
        conn.execute("DELETE FROM rules WHERE bucket = ?", (bucket,))


def _rule_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "bucket": row["bucket"],
        "method": row["method"],
        "path_pattern": row["path_pattern"],
        "status": row["status"],
        "headers": json.loads(row["headers"] or "{}"),
        "body": row["body"],
        "latency_ms": row["latency_ms"],
        "failure_rate": row["failure_rate"],
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
    }


def list_rules(bucket: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
    sql = "SELECT * FROM rules"
    args: list[Any] = []
    if bucket:
        sql += " WHERE bucket = ?"
        args.append(bucket)
    sql += " ORDER BY created_at ASC LIMIT ?"
    args.append(max(1, min(limit, 5000)))
    with connect() as conn:
        return [_rule_out(r) for r in conn.execute(sql, args)]


def get_rule(rule_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
    return _rule_out(row) if row else None


def create_rule(rule: dict[str, Any]) -> dict[str, Any]:
    stored = {
        "id": uuid.uuid4().hex,
        "bucket": rule.get("bucket") or "default",
        "method": (rule.get("method") or "*").upper(),
        "path_pattern": rule.get("path_pattern") or "*",
        "status": int(rule.get("status") or 200),
        "headers": rule.get("headers") or "{}",
        "body": rule.get("body") or "",
        "latency_ms": max(0, min(MAX_LATENCY_MS, int(rule.get("latency_ms") or 0))),
        "failure_rate": max(0, min(100, int(rule.get("failure_rate") or 0))),
        "enabled": 1 if rule.get("enabled", 1) else 0,
        "created_at": time.time(),
    }
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO rules (id, bucket, method, path_pattern, status, headers,
                               body, latency_ms, failure_rate, enabled, created_at)
            VALUES (:id, :bucket, :method, :path_pattern, :status, :headers,
                    :body, :latency_ms, :failure_rate, :enabled, :created_at)
            """,
            stored,
        )
    return _rule_out(stored)


def update_rule(rule_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    fields = {k: v for k, v in patch.items() if k in RULES_EDITABLE}
    if not fields:
        return get_rule(rule_id)
    # Normalise exactly like create_rule, or a PATCHed rule silently stops
    # matching (lowercase method) or starts matching everything (empty path).
    if "method" in fields:
        fields["method"] = str(fields["method"] or "*").strip().upper()
    if "bucket" in fields:
        fields["bucket"] = str(fields["bucket"] or "default").strip() or "default"
    if "path_pattern" in fields:
        fields["path_pattern"] = str(fields["path_pattern"] or "*").strip() or "*"
    if "status" in fields:
        fields["status"] = max(100, min(599, int(fields["status"])))
    if isinstance(fields.get("headers"), dict):
        fields["headers"] = json.dumps(fields["headers"])
    if "enabled" in fields:
        fields["enabled"] = 1 if fields["enabled"] else 0
    if "failure_rate" in fields:
        fields["failure_rate"] = max(0, min(100, int(fields["failure_rate"])))
    if "latency_ms" in fields:
        fields["latency_ms"] = max(0, min(MAX_LATENCY_MS, int(fields["latency_ms"])))

    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    fields["id"] = rule_id
    with connect() as conn:
        conn.execute(f"UPDATE rules SET {assignments} WHERE id = :id", fields)
    return get_rule(rule_id)


def delete_rule(rule_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))


def iter_events(bucket: str | None = None):
    """Yield events newest-first without materialising the whole table."""
    sql = "SELECT * FROM events"
    args: list[Any] = []
    if bucket:
        sql += " WHERE bucket = ?"
        args.append(bucket)
    sql += " ORDER BY created_at DESC"
    with connect() as conn:
        for row in conn.execute(sql, args):
            yield _event_out(row)


def buckets() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT bucket, COUNT(*) AS events, MAX(created_at) AS last_seen
            FROM events GROUP BY bucket ORDER BY last_seen DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def stats(bucket: str | None = None) -> dict[str, Any]:
    since = time.time() - 60
    where = "WHERE created_at >= ?"
    args: list[Any] = [since]
    if bucket:
        where += " AND bucket = ?"
        args.append(bucket)

    with connect() as conn:
        recent = conn.execute(
            f"""
            SELECT COUNT(*) AS requests,
                   COALESCE(AVG(duration_ms), 0) AS average,
                   COALESCE(SUM(CASE WHEN status >= 500 THEN 1 ELSE 0 END), 0) AS errors
            FROM events {where}
            """,
            args,
        ).fetchone()
        total = conn.execute(
            "SELECT COUNT(*) FROM events" + (" WHERE bucket = ?" if bucket else ""),
            ([bucket] if bucket else []),
        ).fetchone()[0]

    return {
        "requests": recent["requests"],
        "average_ms": round(recent["average"], 1),
        "errors": recent["errors"],
        "total": total,
    }
