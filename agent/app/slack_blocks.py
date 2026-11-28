"""Slack Block Kit messages. Pure functions: no network, easy to test.

Everything that comes from the cluster or the LLM is escaped, so it cannot ping
(<!channel>), link or format beyond plain mrkdwn.
"""

from __future__ import annotations

from .alertmanager import AlertGroup

SECTION_LIMIT = 3000  # Slack's limit for a section's text
HEADER_LIMIT = 150
RAW_EVIDENCE_LIMIT = 2800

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


def build_firing_message(
    group: AlertGroup,
    diagnosis: dict | None,
    evidence_text: str,
    error: str | None = None,
    model: str = "",
) -> tuple[str, list[dict]]:
    """Returns (fallback text, blocks). With diagnosis=None, the raw evidence is posted instead."""
    sev = group.severity
    sev_emoji = SEVERITY_EMOJI.get(sev, ":white_circle:")
    services = ", ".join(group.affected_services()) or "n/a"
    blocks: list[dict] = [
        _header(f"🚨 {group.alertname} firing"),
        _section(escape(group.summary)),
    ]

    if diagnosis:
        conf = diagnosis.get("confidence", "low")
        suspected = diagnosis.get("suspected_service") or "unknown"
        blocks.append(
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Severity*\n{sev_emoji} {escape(sev)}"},
                    {"type": "mrkdwn", "text": f"*Suspected service*\n`{escape(suspected)}`"},
                    {"type": "mrkdwn", "text": f"*Confidence*\n{CONFIDENCE_EMOJI.get(conf, '')} {escape(conf)}"},
                    {"type": "mrkdwn", "text": f"*Alerting on*\n{escape(services)}"},
                ],
            }
        )
        blocks.append(_section(f"*Root cause*\n{escape(diagnosis.get('root_cause', ''))}"))
        bullets = "\n".join(f"• {escape(e)}" for e in diagnosis.get("evidence", []))
        blocks.append(_section(f"*Evidence*\n{bullets or '_none_'}"))
        blocks.append(_section(f"*Suggested fix* _(not applied, read-only agent)_\n{escape(diagnosis.get('suggested_fix', ''))}"))
        footer = f"KubeSentinel · AI diagnosis by {escape(model) or 'LLM'} · verify before acting"
        text = f"{group.alertname} firing: {diagnosis.get('root_cause', '')}"
    else:
        blocks.append(
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Severity*\n{sev_emoji} {escape(sev)}"},
                    {"type": "mrkdwn", "text": f"*Alerting on*\n{escape(services)}"},
                ],
            }
        )
        reason = escape(error or "unknown error")
        blocks.append(_section(f":warning: *AI diagnosis unavailable* ({reason}). Raw evidence:"))
        raw = _truncate(evidence_text, RAW_EVIDENCE_LIMIT).replace("```", "'''")
        blocks.append(_section(f"```{escape(raw)}```"))
        footer = "KubeSentinel · raw evidence, no diagnosis"
        text = f"{group.alertname} firing (no AI diagnosis): {group.summary}"

    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    return text, blocks


def build_resolved_message(group: AlertGroup) -> tuple[str, list[dict]]:
    text = f"✅ Resolved: {group.alertname}"
    names = ", ".join(group.affected_services()) or group.summary
    return text, [_section(f"✅ *Resolved*: {escape(group.alertname)} ({escape(names)})")]


def build_update_message(group: AlertGroup, new_count: int) -> tuple[str, list[dict]]:
    text = f"{new_count} more alert(s) joined {group.alertname}"
    names = ", ".join(group.affected_services()) or "n/a"
    return text, [_section(f":heavy_plus_sign: {new_count} more alert(s) joined this group ({escape(names)}). No new diagnosis.")]
