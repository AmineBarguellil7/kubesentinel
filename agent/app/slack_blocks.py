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
    if inc.status == "merged" and not d.get("user"):
        return f":white_check_mark: *Merged in GitHub as `{d.get('merge_sha', '')[:7]}`*"
    if inc.status == "rejected" and not d.get("user"):
        return ":x: *PR closed in GitHub without merging.*"
    if inc.status == "merged":
        return f":white_check_mark: *Approved by {who}, merged `{d.get('merge_sha', '')[:7]}`*"
    if inc.status == "rejected":
        return f":x: *Rejected by {who}*. PR closed, branch deleted."
    if inc.status == "failed":
        return f":warning: *{escape(d.get('action', 'Action'))} by {who} failed*: {escape(d.get('error', ''))}. Handle the PR in GitHub."
    return None


def _headline(inc: Incident) -> str:
    n = len(inc.firing)
    where = f"Incident {inc.id} · {inc.namespace}"
    if inc.state == "resolved":
        return f"✅ {where} · resolved"
    if inc.state == "superseded":
        return f"⏩ {where} · superseded by {inc.superseded_by}"
    if inc.state == "closed":
        return f"⚪ {where} · closed without a fix"
    if inc.state == "quiet":
        return f"⚠️ {where} · alerts cleared without a fix"
    if inc.cleared_at and inc.status == "merged":
        return f"🛠️ {where} · fix merged, alerts cleared, verifying"
    return f"🚨 {where} · {n} alert{'s' if n != 1 else ''} firing"


def build_incident_message(inc: Incident, model: str = "") -> tuple[str, list[dict]]:
    """The single message of an incident, re-rendered on every change."""
    firing, resolved = inc.firing, inc.resolved_alerts
    blocks: list[dict] = [_header(_headline(inc))]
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
        if inc.status == "awaiting_approval" and inc.active:
            blocks.append(_buttons(inc))
    elif inc.fix_note:
        blocks.append(_section(f"*Fix*: {escape(inc.fix_note)}"))

    if line := _decision_line(inc):
        blocks.append(_section(line))

    footer = f"KubeSentinel · AI diagnosis by {escape(model) or 'LLM'} · read-only on the cluster; changes only via approved PRs"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    root = d.get("root_cause", "") if d else "no AI diagnosis"
    return f"Incident {inc.id}: {len(firing)} alert(s) firing. {root}", blocks


def _since(a, b) -> str:
    return fmt_duration((a - b).total_seconds())


def _reply(lines: list[str]) -> tuple[str, list[dict]]:
    text = "\n".join(l for l in lines if l)
    return text.replace("*", ""), [_section(text)]


def build_healthy_reply(inc: Incident, value: str, replicas: str) -> tuple[str, list[dict]]:
    p = inc.proposal or {}
    return _reply([
        f":large_green_circle: *Rollout healthy*: `{escape(p.get('name', ''))}` runs with "
        f"`{escape(p.get('field', ''))}={escape(value)}`, {escape(replicas)} ready.",
        f"• Merge → deployed: {_since(inc.synced_at, inc.merged_at)}",
        f"• Merge → healthy: *{_since(inc.healthy_at, inc.merged_at)}*",
        "_Not resolved yet: waiting for 3 minutes without restarts and for the alerts to clear._",
    ])


def build_resolved_reply(inc: Incident) -> tuple[str, list[dict]]:
    cleared = (f"• Merge → alerts cleared: {_since(inc.cleared_at, inc.merged_at)}"
               if inc.cleared_at >= inc.merged_at else "• The alerts had already cleared before the merge")
    return _reply([
        "✅ *Resolved*: the fix is deployed, the rollout is healthy with no restarts for 3 minutes, "
        f"and all alerts of incident {inc.id} cleared.",
        f"• Merge → deployed: {_since(inc.synced_at, inc.merged_at)}",
        f"• Merge → healthy: {_since(inc.healthy_at, inc.merged_at)}",
        f"• Merge → stable: {_since(inc.stable_at, inc.merged_at)}",
        cleared,
        f"• Merge → resolved: *{_since(inc.resolved_at, inc.merged_at)}*",
        f"• First alert → healthy (time to recovery): *{_since(inc.healthy_at, inc.started_at)}*",
    ])


def build_superseded_message(inc_id: str, note: str) -> tuple[str, list[dict]]:
    text = f"⏩ Incident {inc_id} · superseded"
    return text, [_header(text), _section(escape(note))]


def build_simple_reply(md: str) -> tuple[str, list[dict]]:
    return md, [_section(md)]
