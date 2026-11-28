import pytest
from pydantic import ValidationError

from app.alertmanager import AlertGroup


def test_parses_webhook_payload(payload):
    g = AlertGroup.model_validate(payload)
    assert g.status == "firing"
    assert g.alertname == "DemoServiceDown"
    assert g.severity == "critical"
    assert g.summary == "Demo service payments is down"
    assert g.group_key.endswith('service="payments"}')
    assert [a.fingerprint for a in g.firing] == ["abc123"]
    assert g.affected_services() == ["payments"]


def test_resolved_group_has_no_firing_alerts(payload):
    payload["status"] = "resolved"
    payload["alerts"][0]["status"] = "resolved"
    g = AlertGroup.model_validate(payload)
    assert g.status == "resolved" and g.firing == []


def test_service_from_container_or_pod_name(payload):
    payload["alerts"] = [
        {"status": "firing", "labels": {"container": "orders"}, "fingerprint": "1"},
        {"status": "firing", "labels": {"pod": "api-56f5d5cc94-8lmrh"}, "fingerprint": "2"},
        {"status": "firing", "labels": {"service": "monitoring-kube-state-metrics"}, "fingerprint": "3"},
    ]
    assert AlertGroup.model_validate(payload).affected_services() == ["orders", "api"]


def test_rejects_payload_without_group_key(payload):
    del payload["groupKey"]
    with pytest.raises(ValidationError):
        AlertGroup.model_validate(payload)


def test_webhook_endpoint_accepts_and_rejects(payload, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main

    calls = []

    async def fake_process(group):
        calls.append(group.alertname)

    monkeypatch.setattr(main, "process", fake_process)
    client = TestClient(main.app)
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.post("/alert", json=payload).status_code == 202
    assert calls == ["DemoServiceDown"]
    assert client.post("/alert", json={"status": "firing"}).status_code == 400
