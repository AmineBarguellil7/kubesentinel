import asyncio
from datetime import datetime, timedelta, timezone

from app import supersede
from app.alertmanager import AlertGroup
from app.incident import IncidentStore
from app.lifecycle import Health, Lifecycle, assess

from .conftest import FakeNotifier, make_group

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
PR = {"number": 7, "url": "u", "branch": "fix/x", "head_sha": "h"}


class World:
    """One incident (payments/oom, PR #7), a clock and a fake cluster."""

    def __init__(self, gh=None, store=None, **fields):
        self.t = T0
        self.store = store or IncidentStore()
        self.n = FakeNotifier()
        self.health = Health("20Mi", True, T0 - timedelta(hours=1), "1/1")
        self.lc = Lifecycle(self.store, self.n, gh, read=lambda inc: self.health, now=lambda: self.t)
        self.inc = self.new(pr=PR, status="awaiting_approval", **fields)

    def new(self, service="payments", cause="oom", **fields):
        inc = self.store.create(AlertGroup.model_validate(make_group()), service, cause)
        inc.slack_ts, inc.proposal = "1.1", {"name": "payments", "field": "resources.limits.memory", "new_value": "128Mi"}
        for k, v in fields.items():
            setattr(inc, k, v)
        self.store.save(inc)
        return inc

    def merge(self):
        self.inc.status, self.inc.merged_at = "merged", self.t

    def after(self, **delta):
        self.t += timedelta(**delta)
        asyncio.run(self.lc.tick())

    def clear(self):
        asyncio.run(self.lc.alerts_cleared(self.inc))

    @property
    def said(self):
        return "\n".join(self.n.replies)


def test_alerts_clearing_before_the_deploy_is_not_resolved():
    """What went wrong for 4e59db5: cleared at +96s, deployed at +135s."""
    w = World()
    w.merge()
    w.t += timedelta(seconds=96)
    w.clear()
    w.after(seconds=10)
    assert w.inc.state == "open" and "Resolved" not in w.said

    w.health = Health("128Mi", True, w.t, "1/1")  # the new pod just became ready
    w.after(seconds=10)
    assert "Rollout healthy" in w.said and "Resolved" not in w.said
    w.after(minutes=2)
    assert w.inc.state == "open"
    w.after(minutes=1)
    assert w.inc.state == "resolved" and w.said.count("Resolved:") == 1
    w.after(minutes=5)
    assert w.said.count("Resolved:") == 1


def test_healthy_but_alerts_still_firing_is_not_resolved():
    w = World()
    w.merge()
    w.health = Health("128Mi", True, T0, "1/1")
    w.after(seconds=10)
    w.after(minutes=10)
    assert w.inc.stable_at and w.inc.state == "open" and "Resolved" not in w.said
    w.clear()
    assert w.inc.state == "open"
    w.after(seconds=10)
    assert w.inc.state == "resolved"


def test_a_restart_starts_the_stability_wait_again():
    w = World()
    w.merge()
    w.clear()
    w.health = Health("128Mi", True, T0, "1/1")
    w.after(seconds=10)
    w.after(minutes=2)
    w.health = Health("128Mi", True, w.t + timedelta(seconds=30), "1/1")  # restarted between two polls
    w.after(minutes=2)
    assert w.inc.state == "open"
    w.health = Health("128Mi", False, w.t, "0/1")
    w.after(minutes=2)
    assert w.inc.state == "open" and w.inc.healthy_at is None
    w.health = Health("128Mi", True, w.t, "1/1")
    w.after(seconds=10)
    w.after(minutes=3)
    assert w.inc.state == "resolved" and w.said.count("Rollout healthy") == 1


def test_an_old_healthy_pod_still_has_to_stay_healthy_after_the_fix():
    """Bad image tag: the rollback goes back to the old pod, ready for hours already."""
    w = World()
    w.merge()
    w.clear()
    w.health = Health("128Mi", True, T0 - timedelta(days=1), "1/1")
    w.after(seconds=10)
    assert w.inc.state == "open"
    w.after(minutes=3)
    assert w.inc.state == "resolved"


def test_never_healthy_is_reported_once_and_never_resolved():
    w = World()
    w.merge()
    w.clear()
    w.after(minutes=31)
    w.after(minutes=10)
    assert w.said.count("Not resolved 30 minutes after the merge") == 1 and w.inc.state == "open"


def test_cleared_without_a_fix_then_closed_after_30_minutes():
    w = World()
    w.clear()
    assert w.inc.state == "quiet" and "Resolved" not in w.said
    assert "Alerts cleared without a fix; pod may still be unhealthy" in w.said
    w.after(minutes=29)
    assert w.inc.state == "quiet"
    w.after(minutes=2)
    assert w.inc.state == "closed" and "PR #7 was not merged" in w.said
    assert w.n.updates[-1] == ("closed", "awaiting_approval")


def test_refire_joins_and_keeps_the_pr():
    w = World()
    w.clear()
    asyncio.run(w.lc.refired(w.inc, "oom"))
    assert w.inc.state == "open" and w.inc.cleared_at is None and w.inc.refires == 1
    assert w.inc.pr == PR and w.store.firing(w.inc.group_key) is w.inc and len(w.store.by_id) == 1

    w.merge()
    w.clear()
    asyncio.run(w.lc.refired(w.inc, "oom"))
    w.health = Health("128Mi", True, T0, "1/1")
    w.after(seconds=10)
    w.after(minutes=5)
    assert "A fix was already merged" in w.said and w.inc.state == "open"  # alerts are firing


def test_new_incident_supersedes_the_old_ones():
    w = World()
    w.inc.state, w.inc.cleared_at = "quiet", T0
    same_pr = w.new(service="orders", pr=PR)
    other = w.new(service="redis")
    busy = w.new(status="merging")
    new = w.new(cause="image_pull", pr=PR)
    asyncio.run(w.lc.supersede_others(new))
    assert w.inc.state == same_pr.state == "superseded" and w.inc.superseded_by == new.id
    assert other.state == busy.state == new.state == "open"
    assert ("superseded", "awaiting_approval") in w.n.updates


def test_failed_slack_update_is_retried():
    w = World()
    w.n.down = True
    w.inc.state, w.inc.superseded_by = "superseded", "x"
    asyncio.run(w.lc.publish(w.inc))
    assert w.inc.dirty and w.n.updates == []
    w.n.down = False
    w.after(seconds=10)
    assert not w.inc.dirty and w.n.updates == [("superseded", "awaiting_approval")]


class FakeGitHub:
    def __init__(self, pr=None, open_prs=()):
        self.pr, self.prs = pr, list(open_prs)

    def get_pr(self, number):
        return self.pr

    def open_prs(self):
        return self.prs


MERGED = {"state": "closed", "merged": True, "merged_at": "2026-11-30T09:59:00Z", "merge_commit_sha": "abc1234ff"}


def restarted(status, pr, decision=None, tmp_path=None):
    db = str(tmp_path / "i.db")
    first = World(store=IncidentStore(db))
    first.inc.status, first.inc.decision = status, decision
    first.store.save(first.inc)
    store, n = IncidentStore(db), FakeNotifier()
    lc = Lifecycle(store, n, FakeGitHub(pr), now=lambda: T0)
    asyncio.run(lc.reconcile())
    return store.by_id[first.inc.id]


def test_reconcile_finishes_a_click_interrupted_by_a_restart(tmp_path):
    click = {"action": "Approve", "user": "U1"}
    (tmp_path / "a").mkdir()
    inc = restarted("merging", MERGED, click, tmp_path / "a")
    assert inc.status == "merged" and inc.merged_at.minute == 59
    assert inc.decision == {**click, "merge_sha": "abc1234ff"}
    (tmp_path / "b").mkdir()
    inc = restarted("merging", {"state": "open", "merged": False}, click, tmp_path / "b")
    assert inc.status == "awaiting_approval" and inc.decision is None


def test_reconcile_sees_prs_merged_or_closed_in_github():
    w = World(FakeGitHub(MERGED))
    asyncio.run(w.lc.reconcile())
    assert w.inc.status == "merged" and w.inc.decision == {"merge_sha": "abc1234ff"}

    w = World(FakeGitHub({"state": "closed", "merged": False}))
    asyncio.run(w.lc.reconcile())
    assert w.inc.status == "rejected" and not w.inc.decision.get("user")


def test_reconcile_leaves_a_live_click_alone():
    w = World(FakeGitHub({"state": "open", "merged": False}))
    w.inc.status = "merging"  # clicked after startup: not "interrupted"
    asyncio.run(w.lc.reconcile())
    assert w.inc.status == "merging"


def test_reconcile_reports_unknown_open_prs_once_without_buttons():
    def pr(number, ref, body):
        return {"number": number, "html_url": f"https://x/{number}", "body": body, "head": {"ref": ref, "sha": "s"}}

    marker = "<!-- kubesentinel incident=aaaa1111 target=apps/demo/payments.yaml:Deployment/payments:payments:image -->"
    gh = FakeGitHub({"state": "open", "merged": False},
                    [pr(9, "fix/a", marker), pr(10, "feature/b", marker), pr(11, "fix/c", "by hand")])
    w = World(gh)
    asyncio.run(w.lc.reconcile())
    asyncio.run(w.lc.reconcile())
    assert len(w.n.notices) == 1 and "#9" in w.n.notices[0]
    orphan = w.store.by_id["aaaa1111"]
    assert orphan.state == "closed" and orphan.service == "payments" and not orphan.active


def k8s(restarted_at="2026-11-30T10:00:00Z", ready="True", **status):
    dep = {
        "metadata": {"generation": 3},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "payments", "image": "p:dev"}]}}},
        "status": {"observedGeneration": 3, "updatedReplicas": 1, "availableReplicas": 1, "replicas": 1, **status},
    }
    pod = {"metadata": {}, "status": {
        "conditions": [{"type": "Ready", "status": ready, "lastTransitionTime": "2026-11-30T09:00:00Z"}],
        "containerStatuses": [{"state": {"running": {"startedAt": restarted_at}}}]}}
    return dep, [pod]


def test_assess_reads_rollout_readiness_and_last_restart():
    h = assess(*k8s(), "payments", "image")
    assert h.value == "p:dev" and h.healthy and h.since == T0
    assert not assess(*k8s(replicas=2), "payments", "image").healthy  # bad-image pod still there
    assert not assess(*k8s(observedGeneration=2), "payments", "image").healthy
    assert not assess(*k8s(ready="False"), "payments", "image").healthy
    assert not assess(k8s()[0], [], "payments", "image").healthy


def test_supersede_command_replaces_messages_and_reports_failures(capsys):
    n = FakeNotifier()
    assert supersede.main(["--note", "done", "2c8cd20:1.1", "2c8cd20:2.2"], n) == 0
    assert [ts for ts, _ in n.replaced] == ["1.1", "2.2"]
    assert all(b["type"] != "actions" for _, blocks in n.replaced for b in blocks)
    n.down = True
    assert supersede.main(["--note", "done", "x:1.1"], n) == 1 and "FAILED" in capsys.readouterr().out
