"""Webhook -> incident routing, with the cluster, the LLM pipeline and Slack faked."""

import asyncio
from collections import defaultdict

import pytest

from app import main
from app.alertmanager import AlertGroup
from app.incident import IncidentStore
from app.lifecycle import Lifecycle

from .conftest import FakeNotifier, make_group


@pytest.fixture
def agent(monkeypatch):
    store, notifier = IncidentStore(), FakeNotifier()
    problem = {"is": ("payments", "oom")}
    runs = []

    async def run_pipeline(inc, evidence=None, evidence_s=0.0):
        runs.append(inc.id)
        inc.slack_ts, inc.status, inc.pr = "1.1", "awaiting_approval", {"number": 7}
        await main.lifecycle.supersede_others(inc)

    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "lifecycle", Lifecycle(store, notifier, None))
    monkeypatch.setattr(main, "_group_locks", defaultdict(asyncio.Lock))
    monkeypatch.setattr(main, "collect_evidence", lambda *a: {})
    monkeypatch.setattr(main, "classify", lambda *a: problem["is"])
    monkeypatch.setattr(main, "run_pipeline", run_pipeline)

    def send(*statuses):
        async def go():
            for s in statuses:
                await main.process(AlertGroup.model_validate(make_group(status=s)))
        asyncio.run(go())

    return store, notifier, problem, runs, send


def test_flapping_alert_is_one_incident_one_pipeline_and_never_resolved(agent):
    store, notifier, _, runs, send = agent
    send(*["firing", "resolved"] * 8)  # 2026-11-30: this made 8 incident messages
    assert len(store.by_id) == len(runs) == 1
    inc = store.by_id[runs[0]]
    assert inc.refires == 7 and inc.state == "quiet"
    assert "Resolved" not in "".join(notifier.replies)


def test_a_different_cause_is_a_new_incident_and_supersedes_the_old_one(agent):
    store, _, problem, runs, send = agent
    send("firing", "resolved")
    problem["is"] = ("payments", "image_pull")
    send("firing", "firing")
    assert len(runs) == 2
    old, new = (store.by_id[i] for i in runs)
    assert old.state == "superseded" and old.superseded_by == new.id and new.state == "open"


def test_resolved_without_an_incident_is_ignored(agent):
    store, notifier, _, runs, send = agent
    send("resolved")
    assert not store.by_id and not runs and not notifier.replies
