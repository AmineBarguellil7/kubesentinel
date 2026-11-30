"""Slack interactivity over Socket Mode: the Approve and merge / Reject buttons.

Each button works once: the first click flips the incident's status under a lock and the
message is re-rendered without buttons; later clicks get an ephemeral "already handled".
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from slack_bolt.async_app import AsyncApp

from .github import GitHub
from .incident import IncidentStore, utcnow
from .notifier import SlackNotifier
from .slack_blocks import APPROVE_ACTION, REJECT_ACTION, build_simple_reply

log = logging.getLogger(__name__)


class Decisions:
    def __init__(self, store: IncidentStore, notifier: SlackNotifier, gh: GitHub | None,
                 approvers: frozenset[str], on_merged: Callable):
        self.store, self.notifier, self.gh, self.approvers = store, notifier, gh, approvers
        self.on_merged = on_merged
        self._tasks: set[asyncio.Task] = set()

    async def handle(self, action: str, incident_id: str, user: str) -> str | None:
        """Returns an ephemeral message for the clicker, or None if the click was taken."""
        inc = self.store.by_id.get(incident_id)
        if inc is None:
            return "This incident is not known to the agent any more (it restarted). Handle the PR in GitHub."
        if self.approvers and user not in self.approvers:
            return "You are not allowed to approve or reject KubeSentinel fixes."
        if self.gh is None or not inc.pr:
            return "There is no PR to act on."
        async with inc.decision_lock:
            if inc.status != "awaiting_approval":
                return f"Already handled ({inc.status})."
            inc.status = "merging" if action == "approve" else "rejecting"
            inc.decision = {"action": "Approve" if action == "approve" else "Reject", "user": user, "at": utcnow().isoformat()}
        log.info("decision incident=%s action=%s user=%s", inc.id, action, user)
        await asyncio.to_thread(self.notifier.update_incident, inc)  # buttons gone

        pr = inc.pr
        try:
            if action == "approve":
                title = f"{(inc.proposal or {}).get('field', 'fix')} fix for incident {inc.id} (#{pr['number']})"
                sha = await asyncio.to_thread(self.gh.merge_pr, pr["number"], pr["head_sha"], title)
                inc.merged_at = utcnow()
                inc.decision["merge_sha"] = sha
                inc.status = "merged"
                await asyncio.to_thread(self.gh.delete_branch, pr["branch"])
                text, blocks = build_simple_reply(
                    f":rocket: Merged `{sha[:7]}` into main. Waiting for Argo CD to deploy it and for the rollout to become healthy…"
                )
                await asyncio.to_thread(self.notifier.reply, inc, text, blocks)
                task = asyncio.create_task(self.on_merged(inc))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                await asyncio.to_thread(self.gh.close_pr, pr["number"])
                await asyncio.to_thread(self.gh.delete_branch, pr["branch"])
                inc.status = "rejected"
        except Exception as exc:
            log.exception("decision failed incident=%s", inc.id)
            inc.status = "failed"
            inc.decision["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        await asyncio.to_thread(self.notifier.update_incident, inc)
        return None


def create_bolt_app(bot_token: str, decisions: Decisions) -> AsyncApp:
    # Socket Mode: no public endpoint, so no request signing secret is involved.
    app = AsyncApp(token=bot_token, signing_secret="unused-in-socket-mode", process_before_response=False)

    async def on_click(action: str, ack, body, respond):
        await ack()
        incident_id = body["actions"][0].get("value", "")
        user = body["user"]["id"]
        msg = await decisions.handle(action, incident_id, user)
        if msg:
            await respond(text=msg, response_type="ephemeral", replace_original=False)

    @app.action(APPROVE_ACTION)
    async def approve(ack, body, respond):
        await on_click("approve", ack, body, respond)

    @app.action(REJECT_ACTION)
    async def reject(ack, body, respond):
        await on_click("reject", ack, body, respond)

    return app
