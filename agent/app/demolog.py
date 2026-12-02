"""Human-readable step log for demos: one line per pipeline step, with an emoji and timings.

Off unless DEMO_LOG=true. It is an extra stream next to the normal structured logs, written by its
own logger (kubesentinel.demo) with its own format, and marked with " DEMO " so that
`make agent-demo-logs` can keep only these lines. Never pass secrets in: on top of that, anything
that looks like a token is redacted before it is printed.
"""

from __future__ import annotations

import logging
import os
import re
import sys

STEPS = {
    "alert": "🔔", "evidence": "🔍", "diagnose": "🧠", "propose_fix": "🛠️", "review": "✅",
    "pr": "📬", "slack": "💬", "approve": "👍", "reject": "👎", "merge": "🔀", "watch": "⏳",
    "sync": "🔄", "rollout": "🚀", "stable": "🧘", "alerts": "🔕", "resolved": "🎉",
    "refire": "🔁", "quiet": "🔕", "closed": "⚪", "superseded": "⏩", "error": "⚠️",
}
WIDTH = 15  # "[propose_fix]" + 2 spaces
MARK = "DEMO"
_TOKEN_RE = re.compile(r"\b(xox[a-z]-[\w-]+|xapp-[\w-]+|gsk_\w+|ghp_\w+|gho_\w+|github_pat_\w+)")

log = logging.getLogger("kubesentinel.demo")
log.propagate = False  # stays out of the structured stream


class _StdoutHandler(logging.StreamHandler):
    """Writes to whatever sys.stdout is at the time of the write."""

    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, _value):
        pass


def enabled_from_env() -> bool:
    return os.environ.get("DEMO_LOG", "").strip().lower() in ("1", "true", "yes", "on")


def configure(enabled: bool) -> None:
    log.handlers.clear()
    if not enabled:
        log.disabled = True
        return
    log.disabled = False
    handler = _StdoutHandler()
    handler.setFormatter(logging.Formatter(f"%(asctime)s {MARK} %(message)s", datefmt="%H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def redact(text: str) -> str:
    return _TOKEN_RE.sub("[redacted]", text)


def line(step: str, message: str) -> str:
    return f"{STEPS.get(step, '•')} {('[' + step + ']').ljust(WIDTH)}{redact(message)}"


def step(step: str, message: str) -> None:
    """Never raises: a demo line must not break the pipeline."""
    try:
        if not log.disabled:
            log.info("%s", line(step, message))
    except Exception:
        pass


def secs(seconds: float) -> str:
    return f"{max(seconds, 0):.1f}s"


def short(text: str, limit: int = 110) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def evidence_summary(ev: dict, service: str) -> str:
    """'payments: 4 restarts, last OOMKilled (exit 137), limit 20Mi', from collect_evidence()."""
    parts: list[str] = []
    dep = next((d for d in ev.get("deployments", []) if d["name"] == service), None)
    pods = [p for p in ev.get("pods", []) if p["app"] == service]
    if dep is not None:
        parts.append(f"{dep['replicas_ready']}/{dep['replicas_desired']} ready")
    containers = [c for p in pods for c in p["containers"]]
    restarts = sum(c["restarts"] for c in containers)
    if restarts:
        parts.append(f"{restarts} restart{'s' if restarts != 1 else ''}")
    waiting = sorted({c["waiting"] for c in containers if c.get("waiting")})
    if waiting:
        parts.append("waiting " + ", ".join(waiting))
    last = max((c.get("last_termination") or {} for c in containers),
               key=lambda t: t.get("finished_epoch", 0), default={})
    if last.get("reason"):
        parts.append(f"last {last['reason']} (exit {last.get('exit_code')})")
    if dep is not None and dep["containers"]:
        c = dep["containers"][0]
        if c["limits"].get("memory"):
            parts.append(f"limit {c['limits']['memory']}")
        tag = c["image"].rpartition(":")[2] if ":" in c["image"].rpartition("/")[2] else ""
        if tag:
            parts.append(f"image :{tag}")
    if not dep and not pods:
        parts.append("no deployment or pods found")
    if ev.get("errors"):
        parts.append(f"{len(ev['errors'])} collection error(s)")
    return f"{service}: " + ", ".join(parts)


configure(enabled_from_env())
