"""KubeSentinel agent v2: Alertmanager webhook -> incident -> diagnosis -> fix PR -> Slack approval.

Read-only on the cluster. Changes reach main only through the merge of a PR approved in Slack.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import ValidationError

from .alertmanager import AlertGroup
from .config import load_settings
from .github import GitHub
from .graph import build_graph
from .incident import IncidentStore, utcnow
from .notifier import SlackNotifier
from .slack_blocks import build_resolved_reply
from .watch import watch_recovery

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("kubesentinel")


class _NoHealthz(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_NoHealthz())

settings = load_settings()
for name in ("groq_api_key", "slack_bot_token", "slack_app_token", "slack_channel_id", "github_token"):
    if not getattr(settings, name):
        log.warning("%s is not set", name.upper())

store = IncidentStore()
notifier = SlackNotifier(settings.slack_bot_token, settings.slack_channel_id, settings.groq_model)
gh = GitHub(settings.github_token, settings.gitops_repo, settings.gitops_base) if settings.github_token else None
graph = build_graph(settings, notifier, gh)

# One lock per alert group (a "resolved" waits for the "firing" still being processed), and one
# global lock around new incidents, so bursts stay under the LLM's tokens-per-minute limit.
_group_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_pipeline_lock = asyncio.Lock()


async def _on_merged(inc) -> None:
    await watch_recovery(inc, notifier, settings.target_namespace)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    handler = None
    if settings.slack_app_token and settings.slack_bot_token:
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

        from .slack_app import Decisions, create_bolt_app

        decisions = Decisions(store, notifier, gh, settings.approvers, _on_merged)
        handler = AsyncSocketModeHandler(create_bolt_app(settings.slack_bot_token, decisions), settings.slack_app_token)
        await handler.connect_async()
        log.info("slack: socket mode connected")
    else:
        log.warning("slack: socket mode disabled (no app token); buttons will not work")
    yield
    if handler:
        await handler.close_async()


app = FastAPI(title="kubesentinel-agent", lifespan=lifespan)


async def process(group: AlertGroup) -> None:
    try:
        async with _group_locks[group.group_key]:
            if group.status == "resolved":
                inc = store.close(group.group_key)
                if inc is None:
                    log.info("resolved notification for unknown incident (agent restarted?), ignored")
                    return
                inc.update_alerts(group)
                inc.resolved_at = utcnow()
                await asyncio.to_thread(notifier.update_incident, inc)
                text, blocks = build_resolved_reply(inc)
                await asyncio.to_thread(notifier.reply, inc, text, blocks)
                return
            inc, created = store.get_or_create(group)
            changed = inc.update_alerts(group)
            if created:
                log.info("new incident=%s alerts=%d", inc.id, len(inc.firing))
                async with _pipeline_lock:
                    await asyncio.to_thread(graph.invoke, {"incident": inc})
            elif changed:  # same incident: update its message, no new diagnosis or PR
                log.info("incident=%s alerts changed: %d firing", inc.id, len(inc.firing))
                await asyncio.to_thread(notifier.update_incident, inc)
    except Exception:
        log.exception("processing failed alert=%s status=%s", group.alertname, group.status)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/alert", status_code=202)
async def alert(request: Request, background: BackgroundTasks) -> dict:
    try:
        group = AlertGroup.model_validate(await request.json())
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid Alertmanager payload: {exc}") from exc
    log.info("received group=%s status=%s alerts=%d", group.group_key, group.status, len(group.alerts))
    background.add_task(process, group)
    return {"status": "accepted"}
