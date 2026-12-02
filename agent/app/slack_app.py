"""Slack interactivity over Socket Mode: the Approve and merge / Reject buttons.

Each button works once: the first click flips the incident's status under a lock and the
message is re-rendered without buttons; later clicks get an ephemeral "already handled".
"""

from __future__ import annotations

import asyncio
import logging
from slack_bolt.async_app import AsyncApp

from . import demolog
from .github import GitHub
from .incident import IncidentStore, utcnow
from .lifecycle import Lifecycle
from .slack_blocks import APPROVE_ACTION, REJECT_ACTION, build_simple_reply

log = logging.getLogger(__name__)


class Decisions:
    def __init__(self, store: IncidentStore, lifecycle: Lifecycle, gh: GitHub | None, approvers: frozenset[str]):
        self.store, self.lifecycle, self.gh, self.approvers = store, lifecycle, gh, approvers

    async def handle(self, action: str, incident_id: str, user: str, user_name: str = "") -> str | None:
        """Returns an ephemeral message for the clicker, or None if the click was taken."""
        if self.approvers and user not in self.approvers:
            demolog.step("error", f"{action} click by {user_name or user} refused: not an approver")
            return "You are not allowed to approve or reject KubeSentinel fixes."
        inc = self.store.by_id.get(incident_id)
        if inc is None:
            log.warning("click refused: unknown incident action=%s user=%s", action, user)
            return "Refused: the agent does not know this incident. Nothing was changed; handle the PR in GitHub."
        async with inc.decision_lock:
            if not inc.active:
                log.warning("click refused: incident=%s is %s", inc.id, inc.state)
                by = f" by incident {inc.superseded_by}" if inc.superseded_by else ""
                await self.lifecycle.publish(inc)  # make sure its buttons are gone
                return f"Refused: incident {inc.id} is {inc.state}{by}. Nothing was changed."
            if self.gh is None or not inc.pr:
                return "There is no PR to act on."
            if inc.status != "awaiting_approval":
                return f"Already handled ({inc.status})."
            inc.status = "merging" if action == "approve" else "rejecting"
            inc.decision = {"action": "Approve" if action == "approve" else "Reject", "user": user, "at": utcnow().isoformat()}
        log.info("decision incident=%s action=%s user=%s", inc.id, action, user)
        who = user_name or user
        if action == "approve":
            demolog.step("approve", f"approved by {who} in Slack (incident {inc.id}, PR #{inc.pr['number']})")
        else:
            demolog.step("reject", f"rejected by {who} in Slack (incident {inc.id}, PR #{inc.pr['number']})")
        await self.lifecycle.publish(inc)  # buttons gone

        pr, reply = inc.pr, None
        try:
            if action == "approve":
                title = f"{(inc.proposal or {}).get('field', 'fix')} fix for incident {inc.id} (#{pr['number']})"
                sha = await asyncio.to_thread(self.gh.merge_pr, pr["number"], pr["head_sha"], title)
                inc.merged_at = utcnow()
                inc.decision["merge_sha"] = sha
                inc.status, inc.state = "merged", "open"  # Lifecycle verifies it from here
                demolog.step("merge", f"PR #{pr['number']} squash-merged into main (sha {sha[:7]})")
                demolog.step("watch", "waiting for Argo CD sync and a healthy rollout...")
                reply = build_simple_reply(
                    f":rocket: Merged `{sha[:7]}` into main. Waiting for Argo CD to deploy it, then for a healthy "
                    "and stable rollout and for the alerts to clear.")
            else:
                await asyncio.to_thread(self.gh.close_pr, pr["number"])
                inc.status = "rejected"
                demolog.step("reject", f"PR #{pr['number']} closed, nothing deployed")
        except Exception as exc:
            log.exception("decision failed incident=%s", inc.id)
            demolog.step("error", f"{action} failed for PR #{pr['number']}: {type(exc).__name__}")
            inc.status = "failed"
            inc.decision["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        await self.lifecycle.publish(inc, reply)
        if inc.status in ("merged", "rejected"):
            try:
                await asyncio.to_thread(self.gh.delete_branch, pr["branch"])
            except Exception as exc:  # cosmetic: the merge or close itself succeeded
                log.warning("could not delete branch %s: %s", pr["branch"], exc)
        return None


def create_bolt_app(bot_token: str, decisions: Decisions) -> AsyncApp:
    # Socket Mode: no public endpoint, so no request signing secret is involved.
    app = AsyncApp(token=bot_token, signing_secret="unused-in-socket-mode", process_before_response=False)

    async def on_click(action: str, ack, body, respond):
        await ack()
        incident_id = body["actions"][0].get("value", "")
        user = body["user"]["id"]
        # Block-action payloads carry the clicker's Slack username: no extra API scope needed.
        user_name = body["user"].get("name") or body["user"].get("username") or ""
        msg = await decisions.handle(action, incident_id, user, user_name)
        if msg:
            await respond(text=msg, response_type="ephemeral", replace_original=False)

    @app.action(APPROVE_ACTION)
    async def approve(ack, body, respond):
        await on_click("approve", ack, body, respond)

    @app.action(REJECT_ACTION)
    async def reject(ack, body, respond):
        await on_click("reject", ack, body, respond)

    return app
