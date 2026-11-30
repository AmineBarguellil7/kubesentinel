import pytest

from app import yamledit


def test_round_trip_without_change_is_byte_identical(payments_yaml):
    assert yamledit.dump_docs(yamledit.load_docs(payments_yaml)) == payments_yaml


def test_edit_memory_limit_changes_exactly_one_line(payments_yaml):
    new = yamledit.edit(payments_yaml, "Deployment", "payments", "payments", "resources.limits.memory", "256Mi")
    diff = yamledit.unified_diff(payments_yaml, new, "apps/demo/payments.yaml")
    assert yamledit.changed_lines(diff) == 2
    assert "-              memory: 128Mi" in diff and "+              memory: 256Mi" in diff
    # comments, flow lists and the second document are untouched
    assert "# Skip the legacy REDIS_PORT" in new and 'drop: ["ALL"]' in new and "kind: Service" in new


def test_quoted_env_value_stays_quoted(payments_yaml):
    new = yamledit.edit(payments_yaml, "Deployment", "payments", "payments", "env.PORT", "3003")
    assert 'value: "3003"' in new


def test_replicas_and_probe_port_are_written_as_ints(payments_yaml):
    new = yamledit.edit(payments_yaml, "Deployment", "payments", None, "replicas", "2")
    assert "\n  replicas: 2\n" in new
    new = yamledit.edit(payments_yaml, "Deployment", "payments", "payments", "readinessProbe.httpGet.port", "3002")
    assert "port: 3002" in new


def test_live_object_uses_the_same_paths():
    live = {"spec": {"replicas": 1, "template": {"spec": {"containers": [
        {"name": "payments", "resources": {"limits": {"memory": "128Mi"}}}]}}}}
    assert yamledit.get_value(live, "payments", "resources.limits.memory") == "128Mi"
    assert yamledit.get_value(live, None, "replicas") == 1


@pytest.mark.parametrize("field", ["env.NOPE", "resources.limits.ephemeral-storage", "securityContext.runAsUser", "startupProbe.httpGet.path"])
def test_missing_or_unsupported_fields_raise(payments_yaml, field):
    doc = yamledit.find_doc(yamledit.load_docs(payments_yaml), "Deployment", "payments")
    with pytest.raises(yamledit.FieldError):
        yamledit.locate(doc, "payments", field)
