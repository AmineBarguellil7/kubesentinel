"""Read-only evidence collection (Kubernetes API + Prometheus) and compact formatting.

Collection returns a plain dict; formatting turns it into a short text block for the LLM and
for the Slack fallback. Only names of environment variables are collected, never their values.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .alertmanager import DEMO_SERVICES

log = logging.getLogger(__name__)

LOG_TAIL_LINES = 50
MAX_LOG_LINE_CHARS = 240
MAX_LOG_CHARS_TOTAL = 6000
MAX_EVENTS = 15
MAX_EVENT_MESSAGE_CHARS = 200
K8S_TIMEOUT_S = 5
PROM_TIMEOUT_S = 5

# Who calls whom. When a service has no pods at all, its callers' logs show the failure instead.
CALLERS = {"payments": ["orders"], "orders": ["api"], "api": []}

UNTRUSTED_OPEN = "<untrusted_data>"
UNTRUSTED_CLOSE = "</untrusted_data>"
_TAG_RE = re.compile(r"<\s*/?\s*untrusted_data\s*>", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

SVC_REGEX = "|".join(DEMO_SERVICES)
PROM_QUERIES = {
    "up": 'max by (service) (up{{namespace="{ns}", service=~"' + SVC_REGEX + '"}})',
    "req_rate": 'sum by (service) (rate(http_requests_total{{namespace="{ns}"}}[2m]))',
    "err_rate": 'sum by (service) (rate(http_requests_total{{namespace="{ns}", status=~"5.."}}[2m]))',
}


# --------------------------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------------------------
def _k8s_clients():
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()  # local development only
    return client.CoreV1Api(), client.AppsV1Api()


def _ts(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%H:%M:%SZ")
    return str(value) if value else ""


def _pod_app(pod) -> str:
    return (pod.metadata.labels or {}).get("app", "")


def _summarize_pod(pod) -> dict:
    statuses = pod.status.container_statuses or []
    specs = {c.name: c.image for c in pod.spec.containers}
    containers = []
    for cs in statuses:
        entry: dict[str, Any] = {"name": cs.name, "ready": cs.ready, "restarts": cs.restart_count,
                                 "image": specs.get(cs.name, "")}
        if cs.state and cs.state.waiting:
            entry["waiting"] = cs.state.waiting.reason
        if cs.state and cs.state.terminated:
            entry["terminated"] = cs.state.terminated.reason
        last = cs.last_state.terminated if cs.last_state else None
        if last:
            entry["last_termination"] = {
                "reason": last.reason,
                "exit_code": last.exit_code,
                "finished_at": _ts(last.finished_at),
                "finished_epoch": last.finished_at.timestamp() if last.finished_at else 0,
            }
        containers.append(entry)
    return {
        "name": pod.metadata.name,
        "app": _pod_app(pod),
        "phase": pod.status.phase,
        "node": pod.spec.node_name,
        "containers": containers,
    }


def _probe(p) -> str | None:
    if not p:
        return None
    if p.http_get:
        target = f"http {p.http_get.path} port={p.http_get.port}"
    elif p.tcp_socket:
        target = f"tcp port={p.tcp_socket.port}"
    elif p._exec:
        target = "exec"
    else:
        target = "other"
    return (
        f"{target} delay={p.initial_delay_seconds or 0}s period={p.period_seconds or 10}s "
        f"timeout={p.timeout_seconds or 1}s failures={p.failure_threshold or 3}"
    )


def _summarize_deployment(dep) -> dict:
    containers = []
    for c in dep.spec.template.spec.containers:
        res = c.resources
        containers.append(
            {
                "name": c.name,
                "image": c.image,
                "requests": dict(res.requests or {}) if res else {},
                "limits": dict(res.limits or {}) if res else {},
                "env_names": [e.name for e in (c.env or [])],
                "readiness": _probe(c.readiness_probe),
                "liveness": _probe(c.liveness_probe),
            }
        )
    st = dep.status
    return {
        "name": dep.metadata.name,
        "replicas_desired": dep.spec.replicas,
        "replicas_ready": st.ready_replicas or 0,
        "replicas_available": st.available_replicas or 0,
        "containers": containers,
    }


def _summarize_event(ev) -> dict:
    when = ev.last_timestamp or ev.event_time or ev.first_timestamp or ev.metadata.creation_timestamp
    obj = ev.involved_object
    return {
        "_sort": when.timestamp() if isinstance(when, datetime) else 0,
        "time": _ts(when),
        "type": ev.type,
        "reason": ev.reason,
        "object": f"{(obj.kind or '').lower()}/{obj.name}",
        "count": ev.count or 1,
        "message": (ev.message or "").strip(),
    }


def _pod_logs(core, namespace: str, pod: dict) -> dict:
    out: dict[str, dict[str, list[str]]] = {}
    for c in pod["containers"]:
        key = f"{pod['name']}/{c['name']}"
        out[key] = {}
        kinds = [("current", False)] + ([("previous", True)] if c["restarts"] > 0 else [])
        for kind, previous in kinds:
            try:
                text = core.read_namespaced_pod_log(
                    pod["name"],
                    namespace,
                    container=c["name"],
                    tail_lines=LOG_TAIL_LINES,
                    previous=previous,
                    _request_timeout=K8S_TIMEOUT_S,
                )
                out[key][kind] = text.splitlines()
            except Exception as exc:  # no previous container, pod gone, ...
                out[key][kind] = [f"(logs unavailable: {type(exc).__name__})"]
    return out


def query_prometheus(prometheus_url: str, namespace: str) -> dict[str, dict[str, float]]:
    results: dict[str, dict[str, float]] = {}
    with httpx.Client(timeout=PROM_TIMEOUT_S) as http:
        for name, template in PROM_QUERIES.items():
            resp = http.get(
                f"{prometheus_url}/api/v1/query", params={"query": template.format(ns=namespace)}
            )
            resp.raise_for_status()
            series = resp.json()["data"]["result"]
            results[name] = {
                s["metric"].get("service", "?"): float(s["value"][1]) for s in series
            }
    return results


def collect_evidence(namespace: str, services: list[str], prometheus_url: str) -> dict:
    ev: dict[str, Any] = {
        "namespace": namespace,
        "focus_services": services,
        "pods": [],
        "deployments": [],
        "events": [],
        "logs": {},
        "prometheus": {},
        "errors": [],
    }
    try:
        core, apps = _k8s_clients()
        pods = core.list_namespaced_pod(namespace, _request_timeout=K8S_TIMEOUT_S).items
        ev["pods"] = [_summarize_pod(p) for p in pods]
        deps = apps.list_namespaced_deployment(namespace, _request_timeout=K8S_TIMEOUT_S).items
        ev["deployments"] = [_summarize_deployment(d) for d in deps]
        events = [
            _summarize_event(e)
            for e in core.list_namespaced_event(namespace, _request_timeout=K8S_TIMEOUT_S).items
        ]
        events.sort(key=lambda e: e["_sort"], reverse=True)
        ev["events"] = events[:MAX_EVENTS]

        # Logs: the affected services' pods; if a service has no pods, its callers' pods.
        # Without a named service, only pods that restarted or are not ready.
        log_apps = set(services)
        for svc in services:
            if not any(p["app"] == svc for p in ev["pods"]):
                log_apps.update(CALLERS.get(svc, []))
        for pod in ev["pods"]:
            unhealthy = any(c["restarts"] > 0 or not c["ready"] for c in pod["containers"])
            if pod["app"] in log_apps or (not services and unhealthy):
                ev["logs"].update(_pod_logs(core, namespace, pod))
    except Exception as exc:
        log.warning("kubernetes evidence collection failed: %s", exc)
        ev["errors"].append(f"kubernetes: {type(exc).__name__}: {str(exc)[:200]}")

    try:
        ev["prometheus"] = query_prometheus(prometheus_url, namespace)
    except Exception as exc:
        log.warning("prometheus query failed: %s", exc)
        ev["errors"].append(f"prometheus: {type(exc).__name__}: {str(exc)[:200]}")
    return ev


# --------------------------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------------------------
def _clean(text: str, limit: int) -> str:
    text = _CTRL_RE.sub("", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fmt_rate(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.2f}/s"


def _format_logs(logs: dict[str, dict[str, list[str]]]) -> list[str]:
    """Most recent lines win: when over budget, the oldest lines of each stream are dropped."""
    streams = [(key, kind, lines) for key, kinds in logs.items() for kind, lines in kinds.items()]
    if not streams:
        return ["(no logs collected)"]
    per_stream = MAX_LOG_CHARS_TOTAL // len(streams)
    out: list[str] = []
    for key, kind, lines in streams:
        kept: list[str] = []
        used = 0
        for line in reversed(lines):
            line = _clean(line, MAX_LOG_LINE_CHARS)
            if not line:
                continue
            if used + len(line) > per_stream:
                break
            kept.append(line)
            used += len(line) + 1
        kept.reverse()
        dropped = len([l for l in lines if l.strip()]) - len(kept)
        header = f"--- {key} ({kind}, last {len(kept)} lines"
        header += f", {dropped} older dropped)" if dropped > 0 else ")"
        out.append(header)
        out.extend(kept or ["(empty)"])
    return out


def format_evidence(ev: dict) -> str:
    lines: list[str] = [f"namespace: {ev['namespace']}"]
    if ev.get("focus_services"):
        lines.append(f"services named by the alert: {', '.join(ev['focus_services'])}")

    prom = ev.get("prometheus") or {}
    lines.append("\n## prometheus (2m rates)")
    if prom:
        for svc in DEMO_SERVICES:
            up = prom.get("up", {}).get(svc)
            req = prom.get("req_rate", {}).get(svc)
            # No 5xx series for a service that has traffic means zero errors, not unknown.
            err = prom.get("err_rate", {}).get(svc, 0.0 if req is not None else None)
            share = f"{err / req:.0%}" if req and err is not None else "n/a"
            up_s = "NO TARGET" if up is None else ("up" if up >= 1 else "DOWN")
            lines.append(
                f"- {svc}: scrape={up_s} requests={_fmt_rate(req)} 5xx={_fmt_rate(err)} 5xx_share={share}"
            )
    else:
        lines.append("- (no data)")

    lines.append("\n## deployments")
    for d in ev.get("deployments", []):
        lines.append(
            f"- {d['name']}: replicas desired={d['replicas_desired']} ready={d['replicas_ready']} "
            f"available={d['replicas_available']}"
        )
        for c in d["containers"]:
            lines.append(
                f"  {c['name']}: image={c['image']} requests={c['requests']} limits={c['limits']} "
                f"env=[{', '.join(c['env_names'])}]"
            )
            lines.append(f"    readiness: {c['readiness']} | liveness: {c['liveness']}")
    if not ev.get("deployments"):
        lines.append("- (none)")

    lines.append("\n## pods")
    for p in ev.get("pods", []):
        parts = []
        for c in p["containers"]:
            s = f"{c['name']} ready={c['ready']} restarts={c['restarts']}"
            if c.get("image"):
                s += f" image={c['image']}"
            if c.get("waiting"):
                s += f" waiting={c['waiting']}"
            if lt := c.get("last_termination"):
                s += f" last_terminated={lt['reason']}(exit {lt['exit_code']}) at {lt['finished_at']}"
            parts.append(s)
        lines.append(f"- {p['name']} phase={p['phase']}: " + "; ".join(parts))
    if not ev.get("pods"):
        lines.append("- (none)")
    for svc in ev.get("focus_services", []):
        if not any(p["app"] == svc for p in ev.get("pods", [])):
            lines.append(f"- NOTE: service {svc} has no pods")

    lines.append(f"\n## recent events (newest first, max {MAX_EVENTS})")
    for e in ev.get("events", []):
        count = f" x{e['count']}" if e["count"] > 1 else ""
        lines.append(
            f"- {e['time']} {e['type']} {e['reason']} {e['object']}{count}: "
            f"{_clean(e['message'], MAX_EVENT_MESSAGE_CHARS)}"
        )
    if not ev.get("events"):
        lines.append("- (none)")

    lines.append("\n## logs")
    lines.extend(_format_logs(ev.get("logs", {})))

    if ev.get("errors"):
        lines.append("\n## collection errors")
        lines.extend(f"- {e}" for e in ev["errors"])
    return "\n".join(lines)


def wrap_untrusted(text: str) -> str:
    """Delimit cluster data for the LLM; any delimiter inside the data is neutralised."""
    return f"{UNTRUSTED_OPEN}\n{_TAG_RE.sub('[removed tag]', text)}\n{UNTRUSTED_CLOSE}"


# --------------------------------------------------------------------------------------------
# Call chain health (deterministic, from the collected evidence)
# --------------------------------------------------------------------------------------------
# Request path, caller first: api -> orders -> payments, and orders -> redis.
CALL_CHAIN = ("api", "orders", "payments", "redis")
CALL_CHAIN_TEXT = "api -> orders -> payments, and orders -> redis"
BAD_WAITING = {
    "CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
    "CreateContainerError", "InvalidImageName", "RunContainerError",
}


def chain_health(ev: dict) -> list[dict]:
    """For each service in call-chain order: broken or ok, with the reasons.

    "Broken" means the service itself is unhealthy (no pods, not ready, crashing, scrape down),
    not merely returning errors because something it calls is broken.
    """
    deps = {d["name"]: d for d in ev.get("deployments", [])}
    up = (ev.get("prometheus") or {}).get("up", {})
    have_prom = bool(ev.get("prometheus"))
    out = []
    for svc in CALL_CHAIN:
        reasons: list[str] = []
        dep = deps.get(svc)
        pods = [p for p in ev.get("pods", []) if p["app"] == svc]
        if dep is None:
            out.append({"service": svc, "status": "unknown", "reasons": ["no deployment found"]})
            continue
        desired = dep["replicas_desired"] or 0
        if desired == 0:
            reasons.append("scaled to 0 replicas")
        elif dep["replicas_ready"] < desired:
            reasons.append(f"ready replicas {dep['replicas_ready']}/{desired}")
        if desired and not pods:
            reasons.append("no pods")
        for p in pods:
            for c in p["containers"]:
                if c.get("waiting") in BAD_WAITING:
                    lt = c.get("last_termination") or {}
                    extra = f", last terminated {lt['reason']}" if lt.get("reason") else ""
                    reasons.append(f"pod {p['name']} {c['waiting']}{extra}")
                elif not c["ready"] and p["phase"] == "Running":
                    reasons.append(f"pod {p['name']} not ready")
        if have_prom and svc in DEMO_SERVICES and desired:
            if svc not in up:
                reasons.append("no scrape target")
            elif up[svc] < 1:
                reasons.append("scrape failing")
        out.append({"service": svc, "status": "broken" if reasons else "ok", "reasons": reasons})
    return out


def first_broken(health: list[dict]) -> str | None:
    return next((h["service"] for h in health if h["status"] == "broken"), None)


def format_chain_health(health: list[dict]) -> str:
    return "\n".join(
        f"- {h['service']}: {h['status'].upper()}" + (f" ({'; '.join(h['reasons'])})" if h["reasons"] else "")
        for h in health
    )


# --------------------------------------------------------------------------------------------
# Service and cause of an incident (deterministic: decides whether alerts join an old incident)
# --------------------------------------------------------------------------------------------
RECENT_TERMINATION_S = 30 * 60
IMAGE_WAITING = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
CONFIG_WAITING = {"CreateContainerConfigError", "CreateContainerError", "RunContainerError"}


def _crash_reasons(ev: dict, svc: str, now: float) -> set[str]:
    """Why the service's containers stopped in the last 30 minutes (OOMKilled, Error)."""
    reasons = set()
    for p in ev.get("pods", []):
        for c in p["containers"] if p["app"] == svc else []:
            lt = c.get("last_termination") or {}
            recent = now - lt.get("finished_epoch", 0) <= RECENT_TERMINATION_S
            if recent or c.get("waiting") == "CrashLoopBackOff":
                reasons.add(lt.get("reason"))
            reasons.add(c.get("terminated"))
    return reasons & {"OOMKilled", "Error"}


def classify(ev: dict, alert_services: list[str], now: float | None = None) -> tuple[str, str]:
    """(service, cause). Between two crashes a pod can look healthy for a while, so recent
    terminations count too."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    health = chain_health(ev)
    svc = first_broken(health)
    if svc is None:
        svc = next((s for s in CALL_CHAIN if _crash_reasons(ev, s, now)), None)
    if svc is None:  # nothing broken: the deepest service named by the alerts
        named = [s for s in CALL_CHAIN if s in alert_services]
        return (named[-1], "errors") if named else ("unknown", "unknown")

    dep = next((d for d in ev.get("deployments", []) if d["name"] == svc), None)
    waiting = {c.get("waiting") for p in ev.get("pods", []) if p["app"] == svc for c in p["containers"]}
    crashes = _crash_reasons(ev, svc, now)
    if dep and not dep["replicas_desired"]:
        return svc, "scaled_to_zero"
    if waiting & IMAGE_WAITING:
        return svc, "image_pull"
    if waiting & CONFIG_WAITING:
        return svc, "config_error"
    if "OOMKilled" in crashes:
        return svc, "oom"
    if crashes or "CrashLoopBackOff" in waiting:
        return svc, "crash"
    return svc, "not_ready"
