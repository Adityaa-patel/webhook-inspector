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
