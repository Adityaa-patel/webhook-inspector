"""Fake but believable traffic so the dashboard isn't empty on first run.

I copied the shapes from real webhook docs (Stripe / GitHub / Twilio) and
trimmed them down. Numbers are randomised a bit so the list doesn't look
copy-pasted.
"""

from __future__ import annotations

import json
import random
import time
from typing import Any

import db

STRIPE_PAYLOAD = {
    "id": "evt_1QxAbcDEFghiJKLmnoP",
    "object": "event",
    "type": "payment_intent.succeeded",
    "data": {
        "object": {
            "id": "pi_3QxAbcDEFghiJKLm",
            "amount": 4999,
            "currency": "usd",
            "status": "succeeded",
            "customer": "cus_Q1w2E3r4T5y6U7",
            "metadata": {"order_id": "ord_8812", "plan": "pro-monthly"},
        }
    },
}

GITHUB_PAYLOAD = {
    "ref": "refs/heads/main",
    "before": "8f4c2a1d9b7e6f5a4c3b2d1e0f9a8b7c6d5e4f3a",
    "after": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b",
    "repository": {"full_name": "Adityaa-patel/repo-xray", "private": False},
    "commits": [
        {"id": "1a2b3c4d", "message": "fix: handle cycles when grouping by folder", "author": {"name": "Aditya Patel"}},
        {"id": "9f8e7d6c", "message": "add hop distance colours", "author": {"name": "Aditya Patel"}},
    ],
    "pusher": {"name": "Adityaa-patel"},
}

TWILIO_PAYLOAD = {
    "CallSid": "CAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "AccountSid": "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "From": "+9198******21",
    "To": "+14155550123",
    "CallStatus": "completed",
    "Direction": "inbound",
    "CallDuration": "47",
}


def _pick_body() -> tuple[str, dict[str, str], str, int, float]:
    kind = random.choices(
        ["stripe", "github", "twilio", "timeout", "teapot"],
        weights=[42, 30, 14, 10, 4],
    )[0]

    if kind == "stripe":
        body = json.dumps(STRIPE_PAYLOAD)
        path = "/hook/stripe/payment"
        headers = {"content-type": "application/json", "stripe-signature": "t=1733,v1=deadbeef"}
        status, latency = 200, random.uniform(18, 90)
    elif kind == "github":
        body = json.dumps(GITHUB_PAYLOAD)
        path = "/hook/github/push"
        headers = {"content-type": "application/json", "x-github-event": "push"}
        status, latency = 200, random.uniform(30, 160)
    elif kind == "twilio":
        import urllib.parse

        body = urllib.parse.urlencode(TWILIO_PAYLOAD)
        path = "/hook/twilio/call"
        headers = {"content-type": "application/x-www-form-urlencoded"}
        status, latency = 204, random.uniform(10, 60)
    elif kind == "timeout":
        body = json.dumps({"error": "upstream timeout", "retry": True})
        path = "/hook/stripe/payment"
        headers = {"content-type": "application/json"}
        status, latency = 504, random.uniform(2900, 6200)
    else:
        body = json.dumps({"error": "short and stout"})
        path = "/hook/playground/teapot"
        headers = {"content-type": "application/json"}
        status, latency = 418, random.uniform(2, 8)

    return body, headers, path, status, latency


def generate(count: int = 12, bucket: str = "demo") -> list[dict[str, Any]]:
    """Insert `count` events spread over the last hour, oldest first."""
    now = time.time()
    # Cumulative gaps keep timestamps monotonic (an independent random
    # offset per row used to reshuffle the list after a reload), scaled so
    # the whole burst fits in the last hour however large count is.
    offsets: list[float] = []
    total = 0.0
    for _ in range(count):
        total += random.uniform(8, 55)
        offsets.append(total)
    scale = min(1.0, 3600.0 / total) if total > 0 else 1.0

    created: list[dict[str, Any]] = []
    for index, offset in enumerate(offsets):
        body, headers, path, status, latency = _pick_body()
        created.append(
            db.insert_event(
                bucket=bucket,
                method="POST",
                path=path,
                query="",
                headers=headers,
                body=body.encode(),
                status=status,
                duration_ms=latency,
                source="simulated",
                created_at=now - (offsets[-1] - offset) * scale,
            )
        )
    return created
