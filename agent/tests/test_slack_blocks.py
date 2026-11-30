import json

from app.alertmanager import AlertGroup
from app.incident import IncidentStore
from app.slack_blocks import (APPROVE_ACTION, REJECT_ACTION, SECTION_LIMIT, build_incident_message,
                              build_resolved_reply)

from .conftest import make_group

DIAGNOSIS = {
    "suspected_service": "payments",
    "root_cause": "payments is OOMKilled: memory limit 20Mi <!channel>",
    "evidence": ["last terminated OOMKilled (exit 137)", "limits.memory=20Mi"],
    "suggested_fix": "Raise the memory limit",
    "confidence": "high",
}
DIFF = "--- a/apps/demo/payments.yaml\n+++ b/apps/demo/payments.yaml\n@@ -53 +53 @@\n-              memory: 20Mi\n+              memory: 128Mi\n"


def incident(**kw):
    g = AlertGroup.model_validate(make_group(alerts=[
        ("DemoPodCrashLooping", "payments", "warning", "1", "2026-11-28T10:00:00Z"),
        ("KubePodCrashLooping", "payments", "warning", "2", "2026-11-28T10:00:10Z"),
    ]))
    inc, _ = IncidentStore().get_or_create(g)
    inc.update_alerts(g)
    inc.diagnosis = DIAGNOSIS
    for k, v in kw.items():
        setattr(inc, k, v)
    return inc


def dump(blocks) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def actions(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def test_one_message_lists_every_firing_alert():
    _, blocks = build_incident_message(incident(), "m")
    s = dump(blocks)
    assert "2 alerts firing" in s and "DemoPodCrashLooping" in s and "KubePodCrashLooping" in s
    assert "`payments`" in s and "Root cause" in s and "OOMKilled" in s


def test_pr_link_diff_and_buttons_while_awaiting_approval():
    inc = incident(status="awaiting_approval", diff=DIFF, proposal={"reason": "raise the limit"},
                   pr={"number": 7, "url": "https://github.com/o/r/pull/7", "branch": "fix/x", "head_sha": "h"})
    _, blocks = build_incident_message(inc)
    s = dump(blocks)
    assert "<https://github.com/o/r/pull/7|#7>" in s
    assert "```--- a/apps/demo/payments.yaml" in s and "+              memory: 128Mi" in s
    assert actions(blocks) == [APPROVE_ACTION, REJECT_ACTION]
    approve = next(e for b in blocks if b["type"] == "actions" for e in b["elements"])
    assert approve["value"] == inc.id and "confirm" in approve


def test_buttons_disappear_after_a_decision():
    pr = {"number": 7, "url": "https://x/7", "branch": "fix/x", "head_sha": "h"}
    merged = incident(status="merged", pr=pr, diff=DIFF, decision={"user": "U123", "merge_sha": "abc1234def"})
    _, blocks = build_incident_message(merged)
    assert actions(blocks) == [] and "Approved by <@U123>, merged `abc1234`" in dump(blocks)

    rejected = incident(status="rejected", pr=pr, diff=DIFF, decision={"user": "U9"})
    _, blocks = build_incident_message(rejected)
    assert actions(blocks) == [] and "Rejected by <@U9>" in dump(blocks)

    merging = incident(status="merging", pr=pr, diff=DIFF, decision={"user": "U9"})
    assert actions(build_incident_message(merging)[1]) == []


def test_no_fix_note_and_escaping():
    _, blocks = build_incident_message(incident(fix_note="No automatic fix: pod was killed <@U1>"))
    s = dump(blocks)
    assert "No automatic fix" in s and actions(blocks) == []
    assert "<!channel>" not in s and "&lt;!channel&gt;" in s and "<@U1>" not in s


def test_fallback_raw_evidence_within_limits():
    inc = incident(diagnosis=None, diagnosis_error="RateLimitError: 429", evidence_text="x" * 10_000)
    _, blocks = build_incident_message(inc)
    assert "AI diagnosis unavailable" in dump(blocks)
    assert all(len(b["text"]["text"]) <= SECTION_LIMIT for b in blocks if b["type"] == "section" and "text" in b)


def test_resolved_header_and_reply_with_durations():
    from datetime import timedelta

    inc = incident()
    inc.merged_at = inc.started_at + timedelta(minutes=4)
    inc.resolved_at = inc.started_at + timedelta(minutes=12, seconds=5)
    _, blocks = build_incident_message(inc)
    assert "resolved" in blocks[0]["text"]["text"]
    text, _ = build_resolved_reply(inc)
    assert "12m 5s" in text and "8m 5s" in text
