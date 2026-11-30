"""Slack Block Kit messages. Pure functions: no network, easy to test.

Everything that comes from the cluster or the LLM is escaped, so it cannot ping (<!channel>),
link or format beyond plain mrkdwn.
"""

from __future__ import annotations

from .incident import Incident, fmt_duration

SECTION_LIMIT = 3000  # Slack's limit for a section's text
HEADER_LIMIT = 150
RAW_EVIDENCE_LIMIT = 2800
DIFF_LIMIT = 2500

APPROVE_ACTION = "approve_fix"
REJECT_ACTION = "reject_fix"

SEVERITY_EMOJI = {"critical": ":red_circle:", "warning": ":large_orange_circle:"}
CONFIDENCE_EMOJI = {"high": ":large_green_circle:", "medium": ":large_yellow_circle:", "low": ":white_circle:"}


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _section(md: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": _truncate(md, SECTION_LIMIT)}}


def _header(text: str) -> dict:
    return {"type": "header", "text": {"type": "plain_text", "text": _truncate(text, HEADER_LIMIT), "emoji": True}}


def _code(text: str, limit: int) -> str:
    return f"```{escape(_truncate(text, limit).replace('```', chr(39) * 3))}```"


def _alert_line(a, resolved: bool = False) -> str:
    name = escape(a.labels.get("alertname", "?"))
    sev = a.labels.get("severity", "none")
    target = a.labels.get("service") or a.labels.get("container") or a.labels.get("pod") or ""
    target = f" (`{escape(target)}`)" if target else ""
    summary = escape(a.annotations.get("summary", ""))
    if resolved:
        return f"• :white_check_mark: ~{name}~{target}"
    return f"• {SEVERITY_EMOJI.get(sev, ':white_circle:')} *{name}*{target}: {summary}"


def _buttons(inc: Incident) -> dict:
    return {
        "type": "actions",
        "block_id": f"fix:{inc.id}",
        "elements": [
            {
                "type": "button",
                "action_id": APPROVE_ACTION,
                "style": "primary",
                "text": {"type": "plain_text", "text": "Approve and merge"},
                "value": inc.id,
                "confirm": {
                    "title": {"type": "plain_text", "text": "Merge this fix?"},
                    "text": {"type": "mrkdwn", "text": f"Squash-merge PR #{inc.pr['number']} into main. Argo CD then deploys it."},
                    "confirm": {"type": "plain_text", "text": "Merge"},
                    "deny": {"type": "plain_text", "text": "Cancel"},
                },
            },
            {
                "type": "button",
                "action_id": REJECT_ACTION,
                "style": "danger",
                "text": {"type": "plain_text", "text": "Reject"},
                "value": inc.id,
            },
        ],
    }


def _decision_line(inc: Incident) -> str | None:
    d = inc.decision or {}
    who = f"<@{d['user']}>" if d.get("user") else "someone"
    if inc.status == "merging":
        return f":hourglass_flowing_sand: Approved by {who}, merging…"
    if inc.status == "rejecting":
        return f":hourglass_flowing_sand: Rejected by {who}, closing the PR…"
    if inc.status == "merged":
        return f":white_check_mark: *Approved by {who}, merged `{d.get('merge_sha', '')[:7]}`*"
    if inc.status == "rejected":
        return f":x: *Rejected by {who}*. PR closed, branch deleted."
    if inc.status == "failed":
        return f":warning: *{escape(d.get('action', 'Action'))} by {who} failed*: {escape(d.get('error', ''))}. Handle the PR in GitHub."
    return None


def build_incident_message(inc: Incident, model: str = "") -> tuple[str, list[dict]]:
    """The single message of an incident, re-rendered on every change."""
    firing, resolved = inc.firing, inc.resolved_alerts
    if inc.resolved_at:
        head = f"✅ Incident {inc.id} resolved · {inc.namespace}"
    else:
        head = f"🚨 Incident {inc.id} · {inc.namespace} · {len(firing)} alert{'s' if len(firing) != 1 else ''} firing"
    blocks: list[dict] = [_header(head)]
    lines = [_alert_line(a) for a in firing] + [_alert_line(a, resolved=True) for a in resolved]
    blocks.append(_section("*Alerts*\n" + ("\n".join(lines) or "_none_")))

    d = inc.diagnosis
    sev = inc.severity
    if d:
        conf = d.get("confidence", "low")
        blocks.append({
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Suspected service*\n`{escape(d.get('suspected_service') or 'unknown')}`"},
                {"type": "mrkdwn", "text": f"*Confidence*\n{CONFIDENCE_EMOJI.get(conf, '')} {escape(conf)}"},
                {"type": "mrkdwn", "text": f"*Severity*\n{SEVERITY_EMOJI.get(sev, ':white_circle:')} {escape(sev)}"},
                {"type": "mrkdwn", "text": f"*Started*\n<!date^{int(inc.started_at.timestamp())}^{{time_secs}}|{inc.started_at:%H:%M:%SZ}>"},
            ],
        })
        blocks.append(_section(f"*Root cause*\n{escape(d.get('root_cause', ''))}"))
        bullets = "\n".join(f"• {escape(e)}" for e in d.get("evidence", []))
        blocks.append(_section(f"*Evidence*\n{bullets or '_none_'}"))
        blocks.append(_section(f"*Suggested fix*\n{escape(d.get('suggested_fix', ''))}"))
    else:
        reason = escape(inc.diagnosis_error or "unknown error")
        blocks.append(_section(f":warning: *AI diagnosis unavailable* ({reason}). Raw evidence:"))
        blocks.append(_section(_code(inc.evidence_text, RAW_EVIDENCE_LIMIT)))

    if inc.pr:
        reason = escape((inc.proposal or {}).get("reason", ""))
        note = f"\n_{escape(inc.fix_note)}_" if inc.fix_note else ""
        blocks.append(_section(f"*Fix PR* <{inc.pr['url']}|#{inc.pr['number']}> · {reason}{note}"))
        blocks.append(_section(_code(inc.diff, DIFF_LIMIT)))
        if inc.status == "awaiting_approval":
            blocks.append(_buttons(inc))
    elif inc.fix_note:
        blocks.append(_section(f"*Fix*: {escape(inc.fix_note)}"))

    if line := _decision_line(inc):
        blocks.append(_section(line))

    footer = f"KubeSentinel · AI diagnosis by {escape(model) or 'LLM'} · read-only on the cluster; changes only via approved PRs"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    root = d.get("root_cause", "") if d else "no AI diagnosis"
    return f"Incident {inc.id}: {len(firing)} alert(s) firing. {root}", blocks


def build_resolved_reply(inc: Incident) -> tuple[str, list[dict]]:
    parts = [f"✅ *Resolved*: all alerts of incident {inc.id} cleared."]
    if inc.resolved_at:
        parts.append(f"Incident duration (first alert → resolved): *{fmt_duration((inc.resolved_at - inc.started_at).total_seconds())}*.")
        if inc.merged_at:
            parts.append(f"Merge → resolved in Alertmanager: {fmt_duration((inc.resolved_at - inc.merged_at).total_seconds())}.")
    text = " ".join(parts)
    return text.replace("*", ""), [_section(text)]


def build_recovered_reply(inc: Incident, target: str, value: str, replicas: str) -> tuple[str, list[dict]]:
    assert inc.merged_at and inc.healthy_at
    lines = [
        f":large_green_circle: *Recovered*: `{escape(target)}` is running with `{escape(value)}`, {escape(replicas)} replicas ready.",
        f"• Merge → deployed by Argo CD: {fmt_duration((inc.synced_at - inc.merged_at).total_seconds())}" if inc.synced_at else "",
        f"• Merge → healthy: *{fmt_duration((inc.healthy_at - inc.merged_at).total_seconds())}*",
        f"• First alert → healthy (time to recovery): *{fmt_duration((inc.healthy_at - inc.started_at).total_seconds())}*",
        "_The alerts clear in Alertmanager a little later (alert windows and group_interval)._",
    ]
    text = "\n".join(l for l in lines if l)
    return text.replace("*", ""), [_section(text)]


def build_simple_reply(md: str) -> tuple[str, list[dict]]:
    return md, [_section(md)]
