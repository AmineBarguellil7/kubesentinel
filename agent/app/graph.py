"""LangGraph pipeline for a firing alert group: gather_evidence -> diagnose -> notify."""

from __future__ import annotations

import json
import logging
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from .alertmanager import AlertGroup
from .config import Settings
from .diagnose import diagnose
from .evidence import collect_evidence, format_evidence
from .notifier import SlackNotifier

log = logging.getLogger(__name__)


class State(TypedDict, total=False):
    group: AlertGroup
    evidence: dict[str, Any]
    evidence_text: str
    diagnosis: dict | None
    diagnosis_error: str | None
    slack_ts: str


def build_graph(settings: Settings, notifier: SlackNotifier):
    def gather_evidence(state: State) -> State:
        group = state["group"]
        ev = collect_evidence(settings.target_namespace, group.affected_services(), settings.prometheus_url)
        text = format_evidence(ev)
        log.info("evidence: alert=%s services=%s chars=%d errors=%d",
                 group.alertname, ev["focus_services"], len(text), len(ev["errors"]))
        return {"evidence": ev, "evidence_text": text}

    def diagnose_node(state: State) -> State:
        group = state["group"]
        try:
            result = diagnose(group, state["evidence_text"],
                              api_key=settings.groq_api_key, model=settings.groq_model)
        except Exception as exc:  # LLM down, rate limited, bad output: still notify
            reason = f"{type(exc).__name__}: {str(exc)[:150]}"
            log.warning("diagnose failed alert=%s: %s", group.alertname, reason)
            return {"diagnosis": None, "diagnosis_error": reason}
        d = result.model_dump()
        log.info("diagnosis alert=%s: %s", group.alertname, json.dumps(d))
        return {"diagnosis": d, "diagnosis_error": None}

    def notify(state: State) -> State:
        ts = notifier.post_firing(state["group"], state.get("diagnosis"), state["evidence_text"],
                                  state.get("diagnosis_error"), settings.groq_model)
        return {"slack_ts": ts}

    g = StateGraph(State)
    g.add_node("gather_evidence", gather_evidence)
    g.add_node("diagnose", diagnose_node)
    g.add_node("notify", notify)
    g.add_edge(START, "gather_evidence")
    g.add_edge("gather_evidence", "diagnose")
    g.add_edge("diagnose", "notify")
    g.add_edge("notify", END)
    return g.compile()
