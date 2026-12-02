"""Posts and updates the single Slack message of each incident, and its thread replies."""

from __future__ import annotations

import logging

from slack_sdk import WebClient

from .incident import Incident
from .slack_blocks import build_incident_message

log = logging.getLogger(__name__)


class SlackNotifier:
    def __init__(self, token: str, channel: str, model: str = "", client: WebClient | None = None):
        self._client = client or WebClient(token=token, timeout=15)
        self._channel = channel
        self._model = model

    def post_incident(self, inc: Incident) -> str:
        text, blocks = build_incident_message(inc, self._model)
        resp = self._client.chat_postMessage(channel=self._channel, text=text, blocks=blocks, unfurl_links=False)
        inc.slack_ts, inc.slack_channel = resp["ts"], resp["channel"]
        log.info("slack: posted incident=%s ts=%s", inc.id, inc.slack_ts)
        return inc.slack_ts

    def update_incident(self, inc: Incident) -> None:
        if not inc.slack_ts:
            self.post_incident(inc)
            return
        text, blocks = build_incident_message(inc, self._model)
        self._client.chat_update(channel=inc.slack_channel, ts=inc.slack_ts, text=text, blocks=blocks)
        log.info("slack: updated incident=%s status=%s", inc.id, inc.status)

    def post_notice(self, text: str, blocks: list[dict]) -> None:
        self._client.chat_postMessage(channel=self._channel, text=text, blocks=blocks, unfurl_links=False)
        log.info("slack: notice: %s", text[:80])

    def replace_message(self, ts: str, text: str, blocks: list[dict]) -> None:
        self._client.chat_update(channel=self._channel, ts=ts, text=text, blocks=blocks)

    def reply(self, inc: Incident, text: str, blocks: list[dict]) -> None:
        self._client.chat_postMessage(
            channel=inc.slack_channel or self._channel, thread_ts=inc.slack_ts, text=text, blocks=blocks, unfurl_links=False
        )
        log.info("slack: thread reply incident=%s: %s", inc.id, text[:80])
