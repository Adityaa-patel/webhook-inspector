import pytest
from fastapi.testclient import TestClient

import app
import db


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "hooks.db")
    with TestClient(app.app) as test_client:
        yield test_client


def test_capture_records_the_request(client) -> None:
    response = client.post("/hook/smoke/ping", json={"hello": "world"})
    assert response.status_code == 200
    assert response.json()["bucket"] == "smoke"

    events = client.get("/api/events?bucket=smoke").json()["events"]
    assert len(events) == 1
    assert events[0]["method"] == "POST"
    assert events[0]["path"] == "/ping"


def test_mock_rule_and_validation(client) -> None:
    rule = client.post(
        "/api/rules",
        json={
            "bucket": "smoke",
            "method": "POST",
            "path_pattern": "/mocked",
            "status": 201,
            "headers": {"x-test": "1"},
            "body": '{"ok":true}',
        },
    ).json()

    response = client.post("/hook/smoke/mocked")
    assert response.status_code == 201
    assert response.headers["x-mock-rule"] == rule["id"]

    assert client.post("/api/rules", json={"status": 999}).status_code == 422
    assert client.patch(f"/api/rules/{rule['id']}", json={"latency_ms": 999999}).status_code == 422


def test_export_uses_a_safe_filename(client) -> None:
    client.post("/hook/h\u00e9llo/x", json={"a": 1})
    response = client.get("/api/export", params={"bucket": "h\u00e9llo"})
    assert response.status_code == 200
    assert 'filename="webhook-inspector-h-llo.ndjson"' in response.headers["content-disposition"]


def test_body_limit(client, monkeypatch) -> None:
    monkeypatch.setattr(app, "MAX_BODY_BYTES", 8)
    response = client.post("/hook/smoke/limited", content=b"way too large")
    assert response.status_code == 413


def test_import_ignores_non_object_headers(client) -> None:
    payload = '{"bucket":"imported","headers":["nope"],"body":"hi"}\n' \
              '{"bucket":"imported","headers":{"a":"b"},"body":"yo"}\n'
    result = client.post("/api/import", content=payload.encode()).json()
    assert result == {"created": 2, "skipped": 0}

    events = client.get("/api/events?bucket=imported").json()["events"]
    assert all(isinstance(event["headers"], dict) for event in events)


def test_security_headers(client) -> None:
    response = client.get("/api/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_import_skips_poison_lines_instead_of_dying(client) -> None:
    payload = (
        '{"bucket":"imported","duration_ms":NaN,"body":"x"}\n'
        '{"bucket":"imported","status":1000000000000000000000,"body":"x"}\n'
        '{"bucket":"imported","duration_ms":Infinity,"body":"x"}\n'
        '{"bucket":"imported","body":"fine"}\n'
    )
    response = client.post("/api/import", content=payload.encode())
    assert response.status_code == 200
    assert response.json() == {"created": 1, "skipped": 3}
    # The surviving event reads back fine (no poisoned Infinity in sqlite).
    events = client.get("/api/events?bucket=imported").json()["events"]
    assert len(events) == 1


def test_rule_headers_are_validated(client) -> None:
    bad_name = client.post("/api/rules", json={"headers": {"x-bad\r\nInjected": "v"}})
    assert bad_name.status_code == 422
    bad_value = client.post("/api/rules", json={"headers": {"x-test": "snowman ☃"}})
    assert bad_value.status_code == 422


def test_patch_normalises_like_create(client) -> None:
    rule = client.post(
        "/api/rules",
        json={"bucket": "smoke", "method": "POST", "path_pattern": "/x"},
    ).json()
    patched = client.patch(f"/api/rules/{rule['id']}", json={"method": "post"}).json()
    assert patched["method"] == "POST"
    assert client.patch(f"/api/rules/{rule['id']}", json={"path_pattern": ""}).status_code == 422
    assert client.patch(f"/api/rules/{rule['id']}", json={"bucket": ""}).status_code == 422


def test_literal_base64_prefix_body_round_trips(client) -> None:
    client.post("/hook/smoke/raw", content=b"base64:aGVsbG8=")
    events = client.get("/api/events?bucket=smoke").json()["events"]
    stored = events[0]["body"]
    # Stored encoded (the prefix is the binary sentinel), but decoding once
    # gives back the exact bytes that were posted, not "hello".
    import base64

    assert base64.b64decode(stored[7:]).decode() == "base64:aGVsbG8="


def test_invalid_status_filter_matches_nothing(client) -> None:
    client.post("/hook/smoke/ping", json={"a": 1})
    assert client.get("/api/events", params={"status": "abc"}).json()["events"] == []
    assert len(client.get("/api/events", params={"status": "2xx"}).json()["events"]) == 1


def test_search_escapes_like_wildcards(client) -> None:
    client.post("/hook/smoke/a", content=b"100% sure")
    client.post("/hook/smoke/b", content=b"1000 sure")
    events = client.get("/api/events", params={"q": "100%"}).json()["events"]
    assert [event["path"] for event in events] == ["/a"]


def test_chunked_body_over_limit_is_rejected(client, monkeypatch) -> None:
    monkeypatch.setattr(app, "MAX_BODY_BYTES", 8)

    def chunks():
        yield b"12345"
        yield b"67890"

    response = client.post("/hook/smoke/chunked", content=chunks())
    assert response.status_code == 413


def test_trusted_host_and_cross_origin_guards(client) -> None:
    assert client.get("/api/health", headers={"host": "evil.example"}).status_code == 400
    foreign = client.post(
        "/api/seed",
        headers={"origin": "http://evil.example"},
    )
    assert foreign.status_code == 403


def test_proxy_and_replay_require_http_targets(client) -> None:
    rejected = client.get("/proxy/x", params={"target": "ftp://example.com/file"})
    assert rejected.status_code == 400
    replay = client.post("/api/replay", json={"method": "GET", "url": "file:///etc/passwd"})
    assert replay.status_code == 400
