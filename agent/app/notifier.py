"""Posts to Slack and remembers which message belongs to which alert group (in memory)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from slack_sdk import WebClient

from .alertmanager import AlertGroup
from .slack_blocks import build_firing_message, build_resolved_message, build_update_message

log = logging.getLogger(__name__)


@dataclass
class Thread:
    ts: str
    fingerprints: set[str] = field(default_factory=set)


class SlackNotifier:
    def __init__(self, token: str, channel: str, client: WebClient | None = None):
        self._client = client or WebClient(token=token, timeout=15)
        self._channel = channel
        # groupKey -> thread. Lost on restart: fine for the MVP.
        self.threads: dict[str, Thread] = {}

    def _post(self, text: str, blocks: list[dict], thread_ts: str | None = None) -> str:
        resp = self._client.chat_postMessage(
            channel=self._channel, text=text, blocks=blocks, thread_ts=thread_ts, unfurl_links=False
        )
        return resp["ts"]

    def post_firing(self, group: AlertGroup, diagnosis: dict | None, evidence_text: str,
                    error: str | None, model: str) -> str:
        text, blocks = build_firing_message(group, diagnosis, evidence_text, error, model)
        ts = self._post(text, blocks)
        self.threads[group.group_key] = Thread(ts, {a.fingerprint for a in group.firing})
        log.info("slack: posted firing message alert=%s ts=%s", group.alertname, ts)
        return ts

    def post_update(self, group: AlertGroup) -> None:
        """Repeat notification for a group that already has a message: only report new alerts."""
        thread = self.threads[group.group_key]
        new = {a.fingerprint for a in group.firing} - thread.fingerprints
        if not new:
            log.info("slack: repeat notification for alert=%s, nothing new", group.alertname)
            return
        thread.fingerprints |= new
        text, blocks = build_update_message(group, len(new))
        self._post(text, blocks, thread_ts=thread.ts)
        log.info("slack: posted update reply alert=%s thread_ts=%s", group.alertname, thread.ts)

    def post_resolved(self, group: AlertGroup) -> None:
        thread = self.threads.pop(group.group_key, None)
        text, blocks = build_resolved_message(group)
        ts = self._post(text, blocks, thread_ts=thread.ts if thread else None)
        if thread:
            log.info("slack: posted resolved reply alert=%s thread_ts=%s", group.alertname, thread.ts)
        else:
            log.info("slack: no known thread for alert=%s, posted resolved standalone ts=%s", group.alertname, ts)
