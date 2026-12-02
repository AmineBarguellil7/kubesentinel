"""KubeSentinel agent v2.1: Alertmanager webhook -> incident -> diagnosis -> fix PR -> Slack approval.

Incidents are kept in SQLite; lifecycle.py follows them until they are really resolved.
Read-only on the cluster. Changes reach main only through the merge of a PR approved in Slack.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import ValidationError

from . import demolog
from .alertmanager import AlertGroup
from .config import load_settings
from .evidence import classify, collect_evidence
from .github import GitHub
from .graph import build_graph
from .incident import Incident, IncidentStore
from .lifecycle import Lifecycle
from .notifier import SlackNotifier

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

store = IncidentStore(settings.db_path)
notifier = SlackNotifier(settings.slack_bot_token, settings.slack_channel_id, settings.groq_model)
gh = GitHub(settings.github_token, settings.gitops_repo, settings.gitops_base) if settings.github_token else None
graph = build_graph(settings, notifier, gh, store.save)
lifecycle = Lifecycle(store, notifier, gh)

# One lock per alert group (a "resolved" waits for the "firing" still being processed), and one
# global lock around new incidents, so bursts stay under the LLM's tokens-per-minute limit.
_group_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_pipeline_lock = asyncio.Lock()


async def run_pipeline(inc: Incident, evidence: dict | None = None, evidence_s: float = 0.0) -> None:
    try:
        async with _pipeline_lock:
            await asyncio.to_thread(graph.invoke, {"incident": inc, "evidence": evidence or {}, "evidence_s": evidence_s})
    except Exception:  # e.g. Slack is down: the lifecycle loop posts the message later
        log.exception("pipeline failed incident=%s", inc.id)
        demolog.step("error", f"incident {inc.id}: pipeline failed, the agent retries the Slack message later")
        inc.dirty = True
        store.save(inc)
    await lifecycle.supersede_others(inc)


async def background() -> None:
    for inc in store.active():  # created just before a restart, never posted
        if inc.slack_ts is None:
            async with _group_locks[inc.group_key]:
                await run_pipeline(inc)
    await lifecycle.run()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("store: %d incident(s) loaded, %d active", len(store.by_id), len(store.active()))
    task = asyncio.create_task(background())
    handler = None
    if settings.slack_app_token and settings.slack_bot_token:
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

        from .slack_app import Decisions, create_bolt_app

        decisions = Decisions(store, lifecycle, gh, settings.approvers)
        handler = AsyncSocketModeHandler(create_bolt_app(settings.slack_bot_token, decisions), settings.slack_app_token)
        await handler.connect_async()
        log.info("slack: socket mode connected")
    else:
        log.warning("slack: socket mode disabled (no app token); buttons will not work")
    yield
    task.cancel()
    if handler:
        await handler.close_async()


app = FastAPI(title="kubesentinel-agent", lifespan=lifespan)


async def process(group: AlertGroup) -> None:
    try:
        async with _group_locks[group.group_key]:
            inc = store.firing(group.group_key)
            if group.status == "resolved":
                if inc is None:
                    log.info("resolved notification without a firing incident, ignored")
                    return
                inc.update_alerts(group)
                await lifecycle.alerts_cleared(inc)
                return
            if inc is not None:  # same incident: update its message, no new diagnosis or PR
                if inc.update_alerts(group):
                    log.info("incident=%s alerts changed: %d firing", inc.id, len(inc.firing))
                    await lifecycle.publish(inc)
                return
            # Is it a problem we already know, or a new one? Decided from cluster state.
            named = group.affected_services()
            t0 = time.monotonic()
            evidence = await asyncio.to_thread(
                collect_evidence, settings.target_namespace, named, settings.prometheus_url)
            evidence_s = time.monotonic() - t0
            service, cause = classify(evidence, named)
            inc = store.to_rejoin(group.group_key, service, cause)
            if inc is not None:
                inc.update_alerts(group)
                await lifecycle.refired(inc, cause)
                return
            inc = store.create(group, service, cause)
            log.info("new incident=%s service=%s cause=%s alerts=%d", inc.id, service, cause, len(inc.firing))
            names = ", ".join(sorted({a.labels.get("alertname", "?") for a in inc.firing}))
            demolog.step("alert", f"{names} on {service} (incident {inc.id}, cause {cause})")
            await run_pipeline(inc, evidence, evidence_s=evidence_s)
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
