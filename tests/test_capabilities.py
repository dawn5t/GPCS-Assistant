import logging
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from assistant.App import create_app


def test_unconfigured_service_reports_unresolved_scope():
    with TestClient(create_app()) as client:
        response = client.get("/assistant/capabilities")

    assert response.status_code == 200
    assert response.json() == {
        "source": "GPCS",
        "scopeKey": None,
        "scopeLabel": "访问范围待核实",
        "accessMode": None,
        "readOnly": True,
        "recordTypes": [],
        "available": False,
        "reasonCode": "scope_unresolved",
    }


def test_configured_endpoints_do_not_grant_access(monkeypatch):
    monkeypatch.setenv("GPCS_ASSISTANT_ACCESS_MODE", "shared")
    monkeypatch.setenv("GPCS_ASSISTANT_GPCS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("GPCS_ASSISTANT_MODEL_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("GPCS_ASSISTANT_MODEL_API_KEY", "synthetic-model-key")
    with TestClient(create_app()) as client:
        response = client.get("/assistant/capabilities")

    data = response.json()
    assert data["accessMode"] == "shared"
    assert data["available"] is False
    assert data["recordTypes"] == []
    assert data["scopeKey"] is None
    assert "synthetic-model-key" not in response.text


@pytest.mark.parametrize("name,value", [
    ("ACCESS_MODE", "admin"),
    ("QUERY_ORCHESTRATOR_MODE", "unregistered"),
    ("GPCS_URL", "not-an-http-url"),
    ("MODEL_URL", "file:///private"),
    ("TURN_TIMEOUT_SECONDS", "0"),
    ("TURN_TIMEOUT_SECONDS", "-1"),
    ("TURN_TIMEOUT_SECONDS", "nan"),
    ("TURN_TIMEOUT_SECONDS", "inf"),
])
def test_invalid_configuration_prevents_startup(monkeypatch, name, value):
    monkeypatch.setenv("GPCS_ASSISTANT_" + name, value)
    with pytest.raises(ValidationError):
        create_app()


def test_environment_overrides_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "GPCS_ASSISTANT_ACCESS_MODE=shared\nGPCS_ASSISTANT_MODEL_URL=\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GPCS_ASSISTANT_ACCESS_MODE", "authenticated")
    with TestClient(create_app()) as client:
        data = client.get("/assistant/capabilities").json()
    assert data["accessMode"] == "authenticated"
    assert data["available"] is False


@pytest.mark.parametrize("path,status", [
    ("/assistant/capabilities", 200),
    ("/missing", 404),
])
def test_responses_have_private_request_logs(caplog, path, status):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    with TestClient(create_app()) as client:
        response = client.get(
            path + "?private=synthetic-query",
            headers={"Authorization": "Bearer synthetic-token",
                     "X-Assistant-Request-ID": "31a0e9ee-cf23-4aff-82f6-c73c28d969be"},
        )

    assert response.status_code == status
    request_id = response.headers["X-Request-ID"]
    assert str(UUID(request_id)) == request_id
    assert response.headers["Cache-Control"] == "no-store"
    messages = "\n".join(
        record.getMessage() for record in caplog.records
        if record.name == "uvicorn.error"
    )
    assert "request_id=" + request_id in messages
    assert "status=" + str(status) in messages
    assert "duration_ms=" in messages
    assert "synthetic-query" not in messages
    assert "synthetic-token" not in messages
    if path == "/assistant/capabilities":
        assert "stage=preflight query_id=31a0e9ee-cf23-4aff-82f6-c73c28d969be" in messages
        assert "available=False reason=scope_unresolved probe_error=-" in messages
