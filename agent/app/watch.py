"""After an approved merge: watch (read-only) until the fixed Deployment runs the new value."""

from __future__ import annotations

import asyncio
import logging

from . import yamledit
from .incident import Incident, utcnow
from .notifier import SlackNotifier
from .slack_blocks import build_recovered_reply, build_simple_reply

log = logging.getLogger(__name__)

POLL_S = 10
TIMEOUT_S = 30 * 60


def _read(namespace: str, name: str, container: str | None, field: str):
    from kubernetes import client

    from .evidence import _k8s_clients

    core, apps = _k8s_clients()
    dep = apps.read_namespaced_deployment(name, namespace, _request_timeout=5)
    d = client.ApiClient().sanitize_for_serialization(dep)
    value = yamledit.get_value(d, container, field)
    st, spec = d.get("status", {}), d["spec"]
    want = spec.get("replicas", 1)
    rolled_out = (
        st.get("observedGeneration", 0) >= d["metadata"]["generation"]
        and st.get("updatedReplicas", 0) == want
        and st.get("availableReplicas", 0) == want
        and st.get("replicas", 0) == want  # old ReplicaSet's pods are gone
    )
    sel = ",".join(f"{k}={v}" for k, v in spec["selector"]["matchLabels"].items())
    pods = core.list_namespaced_pod(namespace, label_selector=sel, _request_timeout=5).items
    all_ready = bool(pods) and all(
        p.metadata.deletion_timestamp is None and all(cs.ready for cs in (p.status.container_statuses or []))
        for p in pods
    )
    return str(value), rolled_out and all_ready, f"{st.get('availableReplicas', 0)}/{want}"


async def watch_recovery(inc: Incident, notifier: SlackNotifier, namespace: str) -> None:
    p = inc.proposal or {}
    name, container, field, new = p.get("name"), p.get("container") or None, p.get("field"), p.get("new_value")
    deadline = asyncio.get_running_loop().time() + TIMEOUT_S
    try:
        while asyncio.get_running_loop().time() < deadline:
            try:
                value, healthy, replicas = await asyncio.to_thread(_read, namespace, name, container, field)
            except Exception as exc:
                log.warning("watch incident=%s: %s", inc.id, exc)
                value, healthy, replicas = None, False, "?"
            if value == str(new) and inc.synced_at is None:
                inc.synced_at = utcnow()
                log.info("watch incident=%s: live %s=%s (deployed)", inc.id, field, value)
            if value == str(new) and healthy:
                inc.healthy_at = utcnow()
                text, blocks = build_recovered_reply(inc, f"{name} {field}", value, replicas)
                await asyncio.to_thread(notifier.reply, inc, text, blocks)
                return
            await asyncio.sleep(POLL_S)
        text, blocks = build_simple_reply(
            f":warning: `{name}` is still not healthy with {field}={new} 30 minutes after the merge."
        )
        await asyncio.to_thread(notifier.reply, inc, text, blocks)
    except Exception:
        log.exception("watch failed incident=%s", inc.id)
