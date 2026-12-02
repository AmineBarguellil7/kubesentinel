import os

os.environ["DB_PATH"] = ":memory:"  # app.main opens the store when it is imported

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


from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def payments_yaml() -> str:
    """apps/demo/payments.yaml from the GitOps repo (Deployment + Service)."""
    return (FIXTURES / "payments.yaml").read_text()


def make_group(status="firing", alerts=None, group_key='{}/{namespace="demo"}:{namespace="demo"}') -> dict:
    alerts = alerts or [("DemoPodCrashLooping", "payments", "warning", "fp1", "2026-11-28T10:00:00Z")]
    return {
        "groupKey": group_key,
        "status": status,
        "groupLabels": {"namespace": "demo"},
        "commonLabels": {"namespace": "demo"},
        "alerts": [
            {
                "status": status,
                "labels": {"alertname": n, "namespace": "demo", "service": svc, "severity": sev},
                "annotations": {"summary": f"{n} on {svc}"},
                "startsAt": start,
                "fingerprint": fp,
            }
            for n, svc, sev, fp, start in alerts
        ],
    }


class FakeNotifier:
    def __init__(self):
        self.updates, self.replies, self.notices, self.replaced = [], [], [], []
        self.down = False

    def _check(self):
        if self.down:
            raise ConnectionError("slack is down")

    def update_incident(self, inc):
        self._check()
        self.updates.append((inc.state, inc.status))

    def reply(self, inc, text, blocks):
        self._check()
        self.replies.append(text)

    def post_notice(self, text, blocks):
        self._check()
        self.notices.append(text)

    def replace_message(self, ts, text, blocks):
        self._check()
        self.replaced.append((ts, blocks))
