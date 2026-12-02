from datetime import timedelta

from app.alertmanager import AlertGroup
from app.incident import IncidentStore, utcnow

from .conftest import make_group

OOM = ("DemoPodUnhealthy", "payments", "warning", "fp1", "2026-11-28T10:00:00Z")
DOWN = ("DemoServiceDown", "payments", "critical", "fp2", "2026-11-28T10:03:00Z")


def group(*alerts, **kw) -> AlertGroup:
    return AlertGroup.model_validate(make_group(alerts=list(alerts) or None, **kw))


def test_alerts_of_one_group_form_one_incident():
    store = IncidentStore()
    inc = store.create(group(OOM), "payments", "oom")
    later = group(OOM, DOWN)  # 5 minutes later: the same group with one more alert
    assert store.firing(later.group_key) is inc
    assert inc.update_alerts(later)
    assert [a.labels["alertname"] for a in inc.firing] == ["DemoServiceDown", "DemoPodUnhealthy"]
    assert not inc.update_alerts(later)  # repeat: nothing changed
    assert inc.severity == "critical" and inc.primary_alertname == "DemoServiceDown"
    assert inc.affected_services() == ["payments"]
    assert inc.started_at.isoformat() == "2026-11-28T10:00:00+00:00"


def test_alert_missing_from_the_group_has_cleared():
    inc = IncidentStore().create(group(OOM, DOWN))
    assert inc.update_alerts(group(OOM))
    assert [a.labels["alertname"] for a in inc.firing] == ["DemoPodUnhealthy"]
    assert inc.update_alerts(group(OOM, status="resolved")) and inc.firing == []


def test_ids_are_unique_even_for_identical_alerts():
    store = IncidentStore()
    ids = {store.create(group(OOM)).id for _ in range(50)}  # same group, same startsAt
    assert len(ids) == len(store.by_id) == 50


def test_refire_within_30_minutes_joins_only_for_the_same_service_and_cause():
    store = IncidentStore()
    g = group(OOM)
    inc = store.create(g, "payments", "oom")
    now = utcnow()
    inc.cleared_at, inc.state = now, "quiet"
    soon, late = now + timedelta(minutes=29), now + timedelta(minutes=31)

    assert store.firing(g.group_key) is None
    assert store.to_rejoin(g.group_key, "payments", "oom", soon) is inc
    assert store.to_rejoin(g.group_key, "payments", "not_ready", soon) is inc  # generic cause
    assert store.to_rejoin(g.group_key, "payments", "image_pull", soon) is None
    assert store.to_rejoin(g.group_key, "orders", "oom", soon) is None
    assert store.to_rejoin(g.group_key, "payments", "oom", late) is None

    inc.state = "resolved"  # also after a real resolution
    assert store.to_rejoin(g.group_key, "payments", "oom", soon) is inc
    inc.state = "superseded"
    assert store.to_rejoin(g.group_key, "payments", "oom", soon) is None


def test_incidents_survive_a_restart(tmp_path):
    db = str(tmp_path / "incidents.db")
    store = IncidentStore(db)
    inc = store.create(group(OOM), "payments", "oom")
    inc.pr = {"number": 7, "url": "u", "branch": "fix/x", "head_sha": "h"}
    inc.slack_ts, inc.slack_channel, inc.status = "123.45", "C1", "merged"
    inc.proposal, inc.merged_at = {"field": "image"}, utcnow()
    store.save(inc)

    reopened = IncidentStore(db)
    again = reopened.by_id[inc.id]
    assert again.to_json() == inc.to_json() and again.merged_at == inc.merged_at
    assert reopened.firing(inc.group_key) is again and again.firing[0].labels["service"] == "payments"
    row = reopened._db.execute("SELECT id, service, cause, pr_number, slack_ts, status FROM incidents").fetchone()
    assert row == (inc.id, "payments", "oom", 7, "123.45", "merged")
