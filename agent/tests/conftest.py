import pytest


@pytest.fixture
def payload() -> dict:
    """Trimmed copy of what Alertmanager sends for DemoServiceDown on payments."""
    return {
        "receiver": "kubesentinel-agent",
        "status": "firing",
        "version": "4",
        "groupKey": '{}/{namespace="demo"}:{alertname="DemoServiceDown", namespace="demo", service="payments"}',
        "truncatedAlerts": 0,
        "groupLabels": {"alertname": "DemoServiceDown", "namespace": "demo", "service": "payments"},
        "commonLabels": {"alertname": "DemoServiceDown", "namespace": "demo", "service": "payments", "severity": "critical"},
        "commonAnnotations": {"summary": "Demo service payments is down"},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "DemoServiceDown", "namespace": "demo", "service": "payments", "severity": "critical"},
                "annotations": {"summary": "Demo service payments is down"},
                "startsAt": "2026-11-27T10:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus/graph",
                "fingerprint": "abc123",
            }
        ],
    }
