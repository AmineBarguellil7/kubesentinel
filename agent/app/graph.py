"""LangGraph pipeline for a new incident: gather_evidence -> diagnose -> propose_fix -> notify."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from . import demolog
from .config import Settings
from .diagnose import Diagnosis, diagnose, make_structured_llm
from .evidence import collect_evidence, format_evidence
from .fix import propose_fix
from .github import GitHub
from .incident import Incident, utcnow
from .notifier import SlackNotifier
from .review import FixProposal

log = logging.getLogger(__name__)


class State(TypedDict, total=False):
    incident: Incident
    evidence: dict[str, Any]
    evidence_s: float


def build_graph(settings: Settings, notifier: SlackNotifier, gh: GitHub | None,
                save: Callable[[Incident], None] = lambda _inc: None):
    def llm(schema):
        return lambda: make_structured_llm(schema, api_key=settings.groq_api_key, model=settings.groq_model)

    def gather_evidence(state: State) -> State:
        inc = state["incident"]
        t0 = time.monotonic()
        ev = state.get("evidence") or collect_evidence(settings.target_namespace, inc.affected_services(), settings.prometheus_url)
        took = state.get("evidence_s") or (time.monotonic() - t0)
        inc.evidence_text = format_evidence(ev)
        log.info("evidence: incident=%s services=%s chars=%d errors=%d",
                 inc.id, ev["focus_services"], len(inc.evidence_text), len(ev["errors"]))
        demolog.step("evidence", f"{demolog.evidence_summary(ev, inc.service)}  ({demolog.secs(took)})")
        return {"evidence": ev}

    def diagnose_node(state: State) -> State:
        inc = state["incident"]
        t0 = time.monotonic()
        try:
            result = diagnose(inc.firing, state["evidence"], inc.evidence_text, llm_factory=llm(Diagnosis))
            inc.diagnosis = result.model_dump()
            log.info("diagnosis incident=%s: %s", inc.id, json.dumps(inc.diagnosis))
            demolog.step("diagnose", f"Groq ({settings.groq_model.rpartition('/')[2]}): {result.suspected_service}: "
                         f"{demolog.short(result.root_cause)}  (confidence {result.confidence}, "
                         f"{demolog.secs(time.monotonic() - t0)})")
        except Exception as exc:  # LLM down, rate limited, bad output: still notify
            inc.diagnosis_error = f"{type(exc).__name__}: {str(exc)[:150]}"
            log.warning("diagnose failed incident=%s: %s", inc.id, inc.diagnosis_error)
            demolog.step("error", f"AI diagnosis unavailable ({type(exc).__name__}, "
                         f"{demolog.secs(time.monotonic() - t0)}): posting the raw evidence instead")
        return {}

    def propose_fix_node(state: State) -> State:
        inc = state["incident"]
        if not inc.diagnosis:
            inc.fix_note = "No fix proposed without a diagnosis."
        elif gh is None:
            inc.fix_note = "No fix proposed: GITHUB_TOKEN is not set."
        else:
            propose_fix(inc, gh, llm(FixProposal))
        if not inc.pr:
            demolog.step("propose_fix", f"no PR: {demolog.short(inc.fix_note)}")
        save(inc)  # the PR exists now: remember it before anything else can fail
        return {}

    def notify(state: State) -> State:
        inc = state["incident"]
        notifier.post_incident(inc)
        save(inc)
        after = demolog.secs((utcnow() - inc.received_at).total_seconds())
        demolog.step("slack", f"incident posted to Slack {after} after the alert, " + (
            f"waiting for approval of PR #{inc.pr['number']}" if inc.pr else "no fix to approve"))
        return {}

    g = StateGraph(State)
    g.add_node("gather_evidence", gather_evidence)
    g.add_node("diagnose", diagnose_node)
    g.add_node("propose_fix", propose_fix_node)
    g.add_node("notify", notify)
    g.add_edge(START, "gather_evidence")
    g.add_edge("gather_evidence", "diagnose")
    g.add_edge("diagnose", "propose_fix")
    g.add_edge("propose_fix", "notify")
    g.add_edge("notify", END)
    return g.compile()
