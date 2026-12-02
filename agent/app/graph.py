"""LangGraph pipeline for a new incident: gather_evidence -> diagnose -> propose_fix -> notify."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from .config import Settings
from .diagnose import Diagnosis, diagnose, make_structured_llm
from .evidence import collect_evidence, format_evidence
from .fix import propose_fix
from .github import GitHub
from .incident import Incident
from .notifier import SlackNotifier
from .review import FixProposal

log = logging.getLogger(__name__)


class State(TypedDict, total=False):
    incident: Incident
    evidence: dict[str, Any]


def build_graph(settings: Settings, notifier: SlackNotifier, gh: GitHub | None,
                save: Callable[[Incident], None] = lambda _inc: None):
    def llm(schema):
        return lambda: make_structured_llm(schema, api_key=settings.groq_api_key, model=settings.groq_model)

    def gather_evidence(state: State) -> State:
        inc = state["incident"]
        ev = state.get("evidence") or collect_evidence(settings.target_namespace, inc.affected_services(), settings.prometheus_url)
        inc.evidence_text = format_evidence(ev)
        log.info("evidence: incident=%s services=%s chars=%d errors=%d",
                 inc.id, ev["focus_services"], len(inc.evidence_text), len(ev["errors"]))
        return {"evidence": ev}

    def diagnose_node(state: State) -> State:
        inc = state["incident"]
        try:
            result = diagnose(inc.firing, state["evidence"], inc.evidence_text, llm_factory=llm(Diagnosis))
            inc.diagnosis = result.model_dump()
            log.info("diagnosis incident=%s: %s", inc.id, json.dumps(inc.diagnosis))
        except Exception as exc:  # LLM down, rate limited, bad output: still notify
            inc.diagnosis_error = f"{type(exc).__name__}: {str(exc)[:150]}"
            log.warning("diagnose failed incident=%s: %s", inc.id, inc.diagnosis_error)
        return {}

    def propose_fix_node(state: State) -> State:
        inc = state["incident"]
        if not inc.diagnosis:
            inc.fix_note = "No fix proposed without a diagnosis."
        elif gh is None:
            inc.fix_note = "No fix proposed: GITHUB_TOKEN is not set."
        else:
            propose_fix(inc, gh, llm(FixProposal))
        save(inc)  # the PR exists now: remember it before anything else can fail
        return {}

    def notify(state: State) -> State:
        notifier.post_incident(state["incident"])
        save(state["incident"])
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
