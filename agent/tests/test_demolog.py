import logging

import pytest

from app import demolog


@pytest.fixture
def demo_on(capsys):  # capsys first, so the demo handler writes to the captured stdout
    demolog.configure(True)
    yield
    demolog.configure(False)


def test_off_by_default(monkeypatch, capsys):
    monkeypatch.delenv("DEMO_LOG", raising=False)
    assert demolog.enabled_from_env() is False
    demolog.configure(demolog.enabled_from_env())
    demolog.step("alert", "nothing")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes"])
def test_enabled_values(monkeypatch, value):
    monkeypatch.setenv("DEMO_LOG", value)
    assert demolog.enabled_from_env() is True


def test_one_line_per_step_with_marker(demo_on, capsys):
    demolog.step("propose_fix", "apps/demo/payments.yaml: resources.limits.memory 20Mi → 128Mi")
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert " DEMO 🛠️ [propose_fix]  apps/demo/payments.yaml" in out


def test_columns_line_up():
    a, b = demolog.line("alert", "Q"), demolog.line("propose_fix", "Q")
    assert a.index("Q") - a.index("[") == b.index("Q") - b.index("[") == demolog.WIDTH


def test_tokens_are_redacted(demo_on, capsys):
    demolog.step("error", "failed with xoxb-123-abc and ghp_ABCdef123 and github_pat_11AA_bb")
    out = capsys.readouterr().out
    assert "xoxb-" not in out and "ghp_" not in out and "github_pat_" not in out
    assert out.count("[redacted]") == 3


def test_not_in_structured_stream(demo_on):
    seen = []

    class Collect(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    root = logging.getLogger()
    handler = Collect()
    root.addHandler(handler)
    try:
        demolog.step("alert", "hello")
    finally:
        root.removeHandler(handler)
    assert seen == []


def test_evidence_summary_oom():
    ev = {
        "deployments": [{"name": "payments", "replicas_desired": 1, "replicas_ready": 0, "containers": [
            {"image": "kubesentinel-demo-payments:dev", "limits": {"memory": "20Mi"}}]}],
        "pods": [{"app": "payments", "containers": [
            {"restarts": 4, "waiting": "CrashLoopBackOff",
             "last_termination": {"reason": "OOMKilled", "exit_code": 137, "finished_epoch": 10}}]}],
        "errors": [],
    }
    assert demolog.evidence_summary(ev, "payments") == (
        "payments: 0/1 ready, 4 restarts, waiting CrashLoopBackOff, last OOMKilled (exit 137), "
        "limit 20Mi, image :dev")


def test_evidence_summary_missing_service():
    assert demolog.evidence_summary({"errors": ["kubernetes: boom"]}, "redis") == (
        "redis: no deployment or pods found, 1 collection error(s)")


def test_short():
    assert demolog.short("a  b\nc") == "a b c"
    assert demolog.short("x" * 200, 10) == "x" * 9 + "…"
