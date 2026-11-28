"""KubeSentinel agent v1: Alertmanager webhook -> evidence -> AI diagnosis -> Slack. Read-only."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import ValidationError

from .alertmanager import AlertGroup
from .config import load_settings
from .graph import build_graph
from .notifier import SlackNotifier

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("kubesentinel")


class _NoHealthz(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_NoHealthz())

settings = load_settings()
for name in ("groq_api_key", "slack_bot_token", "slack_channel_id"):
    if not getattr(settings, name):
        log.warning("%s is not set", name.upper())

notifier = SlackNotifier(settings.slack_bot_token, settings.slack_channel_id)
graph = build_graph(settings, notifier)

# One lock per alert group (a "resolved" waits for the "firing" still being diagnosed), and one
# global lock around diagnoses, so bursts of alerts stay under the LLM's tokens-per-minute limit.
_group_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_diagnose_lock = asyncio.Lock()

app = FastAPI(title="kubesentinel-agent")


async def process(group: AlertGroup) -> None:
    try:
        async with _group_locks[group.group_key]:
            if group.status == "resolved":
                await asyncio.to_thread(notifier.post_resolved, group)
            elif group.group_key in notifier.threads:
                await asyncio.to_thread(notifier.post_update, group)
            else:
                async with _diagnose_lock:
                    await asyncio.to_thread(graph.invoke, {"group": group})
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
    log.info("received alert=%s status=%s alerts=%d", group.alertname, group.status, len(group.alerts))
    background.add_task(process, group)
    return {"status": "accepted"}
