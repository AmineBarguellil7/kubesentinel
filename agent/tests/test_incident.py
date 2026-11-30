from app.alertmanager import AlertGroup
from app.incident import IncidentStore

from .conftest import make_group


def test_alerts_of_one_group_form_one_incident():
    store = IncidentStore()
    first = AlertGroup.model_validate(make_group())
    inc, created = store.get_or_create(first)
    assert created and inc.update_alerts(first)

    # 5 minutes later Alertmanager sends the same group with one more alert.
    later = AlertGroup.model_validate(make_group(alerts=[
        ("DemoPodCrashLooping", "payments", "warning", "fp1", "2026-11-28T10:00:00Z"),
        ("KubePodCrashLooping", "payments", "warning", "fp2", "2026-11-28T10:03:00Z"),
    ]))
    same, created = store.get_or_create(later)
    assert same is inc and not created
    assert inc.update_alerts(later)
    assert [a.labels["alertname"] for a in inc.firing] == ["DemoPodCrashLooping", "KubePodCrashLooping"]
    assert not inc.update_alerts(later)  # repeat: nothing changed
    assert inc.affected_services() == ["payments"]
    assert inc.primary_alertname == "DemoPodCrashLooping"


def test_severity_and_order_put_critical_first():
    store = IncidentStore()
    g = AlertGroup.model_validate(make_group(alerts=[
        ("DemoHighErrorRate", "api", "critical", "a", "2026-11-28T10:01:00Z"),
        ("DemoPodCrashLooping", "payments", "warning", "b", "2026-11-28T10:00:00Z"),
    ]))
    inc, _ = store.get_or_create(g)
    inc.update_alerts(g)
    assert inc.severity == "critical" and inc.primary_alertname == "DemoHighErrorRate"
    assert inc.started_at.isoformat() == "2026-11-28T10:00:00+00:00"


def test_resolved_closes_and_next_firing_is_a_new_incident():
    store = IncidentStore()
    g = AlertGroup.model_validate(make_group())
    inc, _ = store.get_or_create(g)
    assert store.close(g.group_key) is inc
    assert inc.id in store.by_id  # still reachable for late button clicks
    g2 = AlertGroup.model_validate(make_group(alerts=[("DemoServiceDown", "payments", "critical", "z", "2026-11-28T11:00:00Z")]))
    inc2, created = store.get_or_create(g2)
    assert created and inc2.id != inc.id
