"""What happens to an incident after its first Slack message.

One loop looks at the persisted incidents every TICK_S, so it carries on after a restart:
  - fix merged: "Resolved" only once the new value is live, the rollout is healthy, nothing
    restarted for STABLE_FOR, and the incident's alerts have cleared;
  - alerts cleared without a fix: "quiet" (said so in Slack), then "closed" after REJOIN_WINDOW;
  - Slack messages that could not be updated are retried.
Everything here only reads from the cluster and from GitHub.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from . import demolog, yamledit
from .fix import MARKER_RE
from .github import FIX_PREFIX, GitHub, GitHubError
from .incident import REJOIN_WINDOW, Incident, IncidentStore, fmt_duration, parse_ts, utcnow
from .notifier import SlackNotifier
from .slack_blocks import build_healthy_reply, build_resolved_reply, build_simple_reply, escape

log = logging.getLogger(__name__)

TICK_S = 10
RECONCILE_S = 300
STABLE_FOR = timedelta(minutes=3)
WARN_AFTER = timedelta(minutes=30)
IN_PROGRESS = ("merging", "rejecting")

CLEARED_WITHOUT_FIX = ":warning: Alerts cleared without a fix; pod may still be unhealthy."


@dataclass
class Health:
    value: str  # live value of the changed field
    healthy: bool  # rollout complete and every pod ready
    since: datetime | None  # last time a pod became ready or a container started
    replicas: str


def assess(dep: dict, pods: list[dict], container: str | None, field: str) -> Health:
    """dep and pods as the Kubernetes API returns them (camelCase dicts)."""
    st, want = dep.get("status", {}), dep["spec"].get("replicas", 1)
    rolled_out = (
        st.get("observedGeneration", 0) >= dep["metadata"]["generation"]
        and st.get("updatedReplicas", 0) == want
        and st.get("availableReplicas", 0) == want
        and st.get("replicas", 0) == want  # the old ReplicaSet's pods are gone
    )
    ready, times = bool(pods), []
    for p in pods:
        cond = next((c for c in p["status"].get("conditions") or [] if c["type"] == "Ready"), {})
        if p["metadata"].get("deletionTimestamp") or cond.get("status") != "True":
            ready = False
        times.append(parse_ts(cond.get("lastTransitionTime") or ""))
        for cs in p["status"].get("containerStatuses") or []:
            times.append(parse_ts(((cs.get("state") or {}).get("running") or {}).get("startedAt") or ""))
    return Health(
        value=str(yamledit.get_value(dep, container, field)),
        healthy=rolled_out and ready,
        since=max((t for t in times if t), default=None),
        replicas=f"{st.get('availableReplicas', 0)}/{want}",
    )


def read_health(inc: Incident) -> Health:
    from kubernetes import client

    from .evidence import K8S_TIMEOUT_S, _k8s_clients

    p = inc.proposal or {}
    core, apps = _k8s_clients()
    to_dict = client.ApiClient().sanitize_for_serialization
    dep = to_dict(apps.read_namespaced_deployment(p["name"], inc.namespace, _request_timeout=K8S_TIMEOUT_S))
    sel = ",".join(f"{k}={v}" for k, v in dep["spec"]["selector"]["matchLabels"].items())
    pods = core.list_namespaced_pod(inc.namespace, label_selector=sel, _request_timeout=K8S_TIMEOUT_S).items
    return assess(dep, [to_dict(x) for x in pods], p.get("container") or None, p["field"])


def _after(start: datetime | None, end: datetime | None) -> str:
    return fmt_duration((end - start).total_seconds()) if start and end else "n/a"


class Lifecycle:
    def __init__(self, store: IncidentStore, notifier: SlackNotifier, gh: GitHub | None,
                 read: Callable[[Incident], Health] = read_health, now: Callable[[], datetime] = utcnow):
        self.store, self.notifier, self.gh, self.read, self.now = store, notifier, gh, read, now
        # A click that was being processed when the agent stopped: GitHub knows how it ended.
        self._interrupted = {i.id for i in store.active() if i.status in IN_PROGRESS}

    async def publish(self, inc: Incident, reply: tuple[str, list[dict]] | None = None) -> None:
        """Save, re-render the incident's message, optionally reply in its thread. Never raises."""
        if not inc.slack_ts and not inc.active:  # nothing to update (e.g. an orphan PR's record)
            self.store.save(inc)
            return
        inc.dirty = True
        self.store.save(inc)
        try:
            await asyncio.to_thread(self.notifier.update_incident, inc)
            inc.dirty = False
            if reply:
                await asyncio.to_thread(self.notifier.reply, inc, *reply)
        except Exception as exc:
            log.warning("slack failed incident=%s: %s", inc.id, exc)
        self.store.save(inc)

    # --- alerts -----------------------------------------------------------------------------
    async def alerts_cleared(self, inc: Incident) -> None:
        inc.cleared_at = self.now()
        if inc.status in ("merged", *IN_PROGRESS):
            log.info("incident=%s alerts cleared, fix %s: not resolved until verified", inc.id, inc.status)
            demolog.step("alerts", f"incident {inc.id}: alerts cleared (fix {inc.status}, still verifying the rollout)")
            await self.publish(inc)
        else:
            await self._quiet(inc)

    async def _quiet(self, inc: Incident) -> None:
        inc.state = "quiet"
        log.info("incident=%s alerts cleared without a fix", inc.id)
        demolog.step("quiet", f"incident {inc.id}: alerts cleared without a fix; pod may still be unhealthy")
        await self.publish(inc, build_simple_reply(CLEARED_WITHOUT_FIX))

    async def refired(self, inc: Incident, cause: str) -> None:
        inc.reopen(cause)
        text = f":repeat: Alerts are firing again (same problem: `{escape(inc.service)}`, {escape(inc.cause)})."
        if inc.status == "merged":
            text += " A fix was already merged, so it may not be enough: a human should look."
        log.info("incident=%s alerts firing again (refires=%d)", inc.id, inc.refires)
        demolog.step("refire", f"incident {inc.id}: alerts firing again, same problem ({inc.service}, {inc.cause})")
        await self.publish(inc, build_simple_reply(text))

    async def supersede_others(self, new: Incident) -> None:
        """new takes over older incidents of the same service, or that show the same PR."""
        pr = (new.pr or {}).get("number")
        for old in self.store.active():
            same_pr = pr is not None and (old.pr or {}).get("number") == pr
            if old is new or old.status in IN_PROGRESS or not (same_pr or old.service == new.service):
                continue
            old.state, old.superseded_by = "superseded", new.id
            log.info("incident=%s superseded by %s", old.id, new.id)
            demolog.step("superseded", f"incident {old.id} superseded by {new.id}")
            await self.publish(old, build_simple_reply(f":fast_forward: Superseded by incident `{new.id}`."))

    # --- periodic ---------------------------------------------------------------------------
    async def tick(self) -> None:
        for inc in list(self.store.by_id.values()):
            try:
                if inc.dirty:
                    await self.publish(inc)
                if not inc.active or inc.status in IN_PROGRESS:
                    continue
                if inc.status == "merged":
                    await self._verify(inc)
                elif inc.state == "open" and inc.cleared_at:  # e.g. the merge failed meanwhile
                    await self._quiet(inc)
                elif inc.state == "quiet" and self.now() - inc.cleared_at > REJOIN_WINDOW:
                    inc.state = "closed"
                    pr = (f" PR #{inc.pr['number']} was not merged; if it is still open, handle it in GitHub."
                          if inc.pr and inc.status != "rejected" else "")
                    log.info("incident=%s closed without a fix", inc.id)
                    demolog.step("closed", f"incident {inc.id} closed: alerts clear for 30 minutes, without a fix")
                    await self.publish(inc, build_simple_reply(
                        f":white_circle: Closed: the alerts stayed clear for 30 minutes, without a fix.{pr}"))
            except Exception:
                log.exception("tick failed incident=%s", inc.id)

    async def _verify(self, inc: Incident) -> None:
        h = await asyncio.to_thread(self.read, inc)
        now = self.now()
        if not inc.active:  # superseded while reading
            return
        before = (inc.synced_at, inc.healthy_at, inc.stable_at)
        if inc.synced_at is None and h.value == str((inc.proposal or {}).get("new_value")):
            inc.synced_at = now
            log.info("verify incident=%s: live value is %s (deployed)", inc.id, h.value)
            demolog.step("sync", f"Argo CD deployed it: {(inc.proposal or {}).get('name')} {(inc.proposal or {}).get('field')}"
                         f" = {h.value}  ({_after(inc.merged_at, now)} after merge)")
        if inc.synced_at is None or not h.healthy:
            inc.healthy_at = inc.stable_at = None
        else:
            if inc.healthy_at is None:
                inc.healthy_at = now
                log.info("verify incident=%s: rollout healthy, %s ready", inc.id, h.replicas)
                demolog.step("rollout", f"{(inc.proposal or {}).get('name')} rollout healthy, {h.replicas} pods Ready "
                             f"({h.value})  ({_after(inc.merged_at, now)} after merge)")
                if not inc.healthy_notified:
                    inc.healthy_notified = True
                    await self.publish(inc, build_healthy_reply(inc, h.value, h.replicas))
                    if inc.healthy_at is None:  # alerts fired again meanwhile: start over
                        return
            stable_since = max(inc.healthy_at, h.since or inc.healthy_at)
            if now - stable_since < STABLE_FOR:
                inc.stable_at = None
            elif inc.stable_at is None:
                inc.stable_at = now
                log.info("verify incident=%s: no restarts for %s", inc.id, STABLE_FOR)
                demolog.step("stable", f"no restarts for {fmt_duration(STABLE_FOR.total_seconds())}"
                             + ("" if inc.cleared_at else ", waiting for the alerts to clear"))
        # Alerts may have come back (or cleared) during the awaits above: check them last.
        if inc.active and inc.stable_at and inc.cleared_at:
            inc.state, inc.resolved_at = "resolved", now
            log.info("incident=%s resolved", inc.id)
            demolog.step("resolved", f"incident {inc.id} resolved, time to recovery "
                         f"{_after(inc.started_at, inc.healthy_at)} (first alert → healthy), "
                         f"merge → resolved {_after(inc.merged_at, now)}")
            await self.publish(inc, build_resolved_reply(inc))
            return
        if inc.active and not inc.warned and inc.merged_at and now - inc.merged_at > WARN_AFTER:
            inc.warned = True
            missing = [m for m, todo in (
                ("the new value is not deployed", inc.synced_at is None),
                ("the rollout is not healthy and stable", inc.stable_at is None),
                ("alerts are still firing", inc.cleared_at is None)) if todo]
            await self.publish(inc, build_simple_reply(
                f":warning: Not resolved 30 minutes after the merge: {', '.join(missing)}. Still watching."))
        elif before != (inc.synced_at, inc.healthy_at, inc.stable_at):
            self.store.save(inc)

    async def reconcile(self) -> None:
        """Align incidents with their PR on GitHub, and report open PRs no incident knows."""
        if self.gh is None:
            return
        for inc in self.store.active():
            status = inc.status
            if not inc.pr or not (status in ("awaiting_approval", "failed") or inc.id in self._interrupted):
                continue
            try:
                pr = await asyncio.to_thread(self.gh.get_pr, inc.pr["number"])
            except GitHubError as exc:
                log.warning("reconcile incident=%s: %s", inc.id, exc)
                continue
            if inc.status != status or not inc.active:  # a click came in meanwhile
                continue
            if pr.get("merged"):
                # Credit the Slack user only if they clicked Approve; otherwise it was merged in GitHub.
                approved = status in ("merging", "failed") and (inc.decision or {}).get("action") == "Approve"
                inc.status, inc.state = "merged", "open"
                inc.merged_at = parse_ts(pr.get("merged_at") or "") or self.now()
                inc.decision = {**(inc.decision if approved else {}), "merge_sha": pr.get("merge_commit_sha") or ""}
                demolog.step("merge", f"PR #{inc.pr['number']} found merged on GitHub "
                             f"(sha {(pr.get('merge_commit_sha') or '')[:7]}), verifying the rollout")
            elif pr["state"] == "closed":
                inc.status = "rejected"
                inc.decision = inc.decision if status == "rejecting" else {}
            elif inc.id in self._interrupted:  # still open: the click never reached GitHub
                inc.status, inc.decision = "awaiting_approval", None
            self._interrupted.discard(inc.id)
            if inc.status != status:
                log.info("reconcile: incident=%s PR #%s: %s -> %s", inc.id, inc.pr["number"], status, inc.status)
                await self.publish(inc)

        prs = await asyncio.to_thread(self.gh.open_prs)
        known = {(i.pr or {}).get("number") for i in self.store.by_id.values()}
        for pr in prs:
            m = MARKER_RE.search(pr.get("body") or "")
            if not m or pr["number"] in known or not pr["head"]["ref"].startswith(FIX_PREFIX):
                continue
            # Anyone who can open a PR can write the marker, so no buttons for it: a human handles
            # it in GitHub (or a new incident reuses it after comparing its content).
            inc_id, target = m.groups()
            if inc_id in self.store.by_id:
                # Created just before a crash, or by the pipeline that is running right now.
                log.info("reconcile: open PR #%s names known incident=%s, left alone", pr["number"], inc_id)
                continue
            now = self.now()
            service = target.partition(":")[0].rpartition("/")[2].removesuffix(".yaml")
            self.store.add(Incident(
                id=inc_id, group_key="", namespace="", started_at=now, service=service, state="closed",
                pr={"number": pr["number"], "url": pr["html_url"], "branch": pr["head"]["ref"],
                    "head_sha": pr["head"]["sha"]}))
            log.info("reconcile: open PR #%s belongs to unknown incident=%s", pr["number"], inc_id)
            text, blocks = build_simple_reply(
                f":information_source: PR <{pr['html_url']}|#{pr['number']}> (incident `{inc_id}`) is open, but the "
                "agent has no record of that incident. Review it in GitHub.")
            await asyncio.to_thread(self.notifier.post_notice, text, blocks)

    async def run(self) -> None:
        next_reconcile = 0.0
        loop = asyncio.get_running_loop()
        while True:
            if loop.time() >= next_reconcile:
                try:
                    await self.reconcile()
                    log.info("reconcile: done, %d active incident(s)", len(self.store.active()))
                    next_reconcile = loop.time() + RECONCILE_S
                except Exception as exc:  # no network yet: retry soon
                    log.warning("reconcile failed, will retry: %s", exc)
                    next_reconcile = loop.time() + 30
            await self.tick()
            await asyncio.sleep(TICK_S)
