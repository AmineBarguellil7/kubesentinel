from app.alertmanager import AlertGroup
from app.diagnose import SYSTEM_PROMPT, Diagnosis, diagnose
from app.evidence import format_evidence

from .conftest import make_group
from .test_evidence import payments_down_evidence


class FakeLLM:
    """Returns the queued answers in order and records the prompts."""

    def __init__(self, *answers: str):
        self.answers = list(answers)
        self.calls: list[list] = []

    def invoke(self, messages):
        self.calls.append(messages)
        svc = self.answers.pop(0)
        return Diagnosis(suspected_service=svc, root_cause=f"{svc} is broken", evidence=["a", "b", "c"],
                         suggested_fix="fix it", confidence="high")


ALERTS = AlertGroup.model_validate(make_group(alerts=[
    ("DemoServiceDown", "payments", "critical", "1", "2026-11-28T10:00:00Z"),
    ("DemoHighErrorRate", "api", "critical", "2", "2026-11-28T10:00:30Z"),
    ("DemoHighErrorRate", "orders", "critical", "3", "2026-11-28T10:00:30Z"),
])).alerts


def run(llm):
    ev = payments_down_evidence()
    return diagnose(ALERTS, ev, format_evidence(ev), llm_factory=lambda: llm)


def test_prompt_carries_the_call_chain_and_the_rule():
    assert "api -> orders -> payments, and orders -> redis" in SYSTEM_PROMPT
    assert "first service in the call chain that is ITSELF broken" in SYSTEM_PROMPT
    llm = FakeLLM("payments")
    run(llm)
    user = llm.calls[0][1].content
    assert "- payments: BROKEN (scaled to 0 replicas" in user and "- api: OK" in user


def test_payments_at_zero_with_5xx_upstream_gives_payments():
    llm = FakeLLM("payments")
    d = run(llm)
    assert d.suspected_service == "payments" and d.confidence == "high" and len(llm.calls) == 1


def test_nearest_dependency_answer_is_corrected_by_asking_again():
    llm = FakeLLM("orders", "payments")
    d = run(llm)
    assert d.suspected_service == "payments" and d.confidence == "high"
    assert len(llm.calls) == 2 and "'payments' is the first service" in llm.calls[1][-1].content


def test_persistent_wrong_answer_is_overridden_with_low_confidence():
    d = run(FakeLLM("api", "orders"))
    assert d.suspected_service == "payments" and d.confidence == "low"
    assert d.root_cause.startswith("(Chain check: payments")
