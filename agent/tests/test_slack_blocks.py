import json

from app.alertmanager import AlertGroup
from app.slack_blocks import SECTION_LIMIT, build_firing_message, build_resolved_message

DIAGNOSIS = {
    "suspected_service": "payments",
    "root_cause": "payments is scaled to 0 replicas <!channel>",
    "evidence": ["deployment payments replicas desired=0", "orders returns 502"],
    "suggested_fix": "Set replicas: 1 in apps/demo/payments.yaml",
    "confidence": "high",
}


def all_text(blocks) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def test_firing_with_diagnosis(payload):
    text, blocks = build_firing_message(AlertGroup.model_validate(payload), DIAGNOSIS, "ev", model="m")
    assert blocks[0]["type"] == "header" and "DemoServiceDown" in blocks[0]["text"]["text"]
    s = all_text(blocks)
    for needle in ("critical", "`payments`", "high", "Root cause", "• orders returns 502",
                   "Suggested fix", "apps/demo/payments.yaml"):
        assert needle in s
    assert "scaled to 0" in text


def test_llm_and_cluster_text_is_escaped(payload):
    _, blocks = build_firing_message(AlertGroup.model_validate(payload), DIAGNOSIS, "ev")
    s = all_text(blocks)
    assert "<!channel>" not in s and "&lt;!channel&gt;" in s


def test_fallback_posts_raw_evidence_within_limits(payload):
    raw = "x" * 10_000
    _, blocks = build_firing_message(AlertGroup.model_validate(payload), None, raw, error="RateLimitError: 429")
    s = all_text(blocks)
    assert "AI diagnosis unavailable" in s and "RateLimitError" in s
    for b in blocks:
        if b["type"] == "section" and "text" in b:
            assert len(b["text"]["text"]) <= SECTION_LIMIT


def test_resolved_message(payload):
    payload["status"] = "resolved"
    text, blocks = build_resolved_message(AlertGroup.model_validate(payload))
    assert text.startswith("✅ Resolved") and "DemoServiceDown" in text
    assert "payments" in all_text(blocks)
