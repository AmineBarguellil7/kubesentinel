import pytest

from app.review import FixProposal, review
from app.yamledit import changed_lines


def prop(**kw) -> FixProposal:
    base = dict(action="fix", reason="r", file="apps/demo/payments.yaml", kind="Deployment", name="payments",
                container="payments", field="resources.limits.memory", old_value="128Mi", new_value="256Mi")
    base.update(kw)
    return FixProposal(**base)


@pytest.mark.parametrize("kw", [
    {},
    {"field": "resources.requests.cpu", "old_value": "50m", "new_value": "100m"},
    {"field": "resources.limits.cpu", "old_value": "200m", "new_value": "1"},
    {"field": "replicas", "container": "", "old_value": "1", "new_value": "2"},
    {"field": "image", "old_value": "kubesentinel-demo-payments:dev", "new_value": "kubesentinel-demo-payments:v1.2.3"},
    {"field": "env.PORT", "old_value": "3002", "new_value": "3003"},
    {"field": "readinessProbe.httpGet.path", "old_value": "/health", "new_value": "/healthz"},
    {"field": "livenessProbe.httpGet.port", "old_value": "http", "new_value": "3002"},
])
def test_allowed_changes(payments_yaml, kw):
    r = review(prop(**kw), payments_yaml)
    assert r.accepted, r.reasons
    assert changed_lines(r.diff) == 2  # one line out, one line in
    assert r.new_text != payments_yaml


@pytest.mark.parametrize("kw, why", [
    ({"action": "no_fix"}, "no fix"),
    ({"file": "apps/monitoring-app.yaml"}, "not a YAML file under apps/demo/"),
    ({"file": "apps/demo/../monitoring-app.yaml"}, "not a YAML file under apps/demo/"),
    ({"file": "apps/demo/kustomization.yaml"}, "not a YAML file under apps/demo/"),
    ({"file": "bootstrap/root-app.yaml"}, "not a YAML file under apps/demo/"),
    ({"kind": "Service"}, "only Deployment"),
    ({"field": "securityContext.runAsUser", "old_value": "1000", "new_value": "0"}, "not allowed"),
    ({"field": "command", "old_value": "", "new_value": "sh"}, "not allowed"),
    ({"field": "resources.limits.ephemeral-storage"}, "not allowed"),
    ({"old_value": "64Mi"}, "does not match Git"),
    ({"new_value": "128Mi"}, "same"),
    ({"new_value": "lots"}, "memory must look like"),
    ({"new_value": "64Gi"}, "between 16Mi and 2Gi"),
    ({"new_value": "32Mi"}, "would exceed limits.memory"),
    ({"field": "replicas", "container": "", "old_value": "1", "new_value": "0"}, "1 to 5"),
    ({"field": "replicas", "container": "", "old_value": "1", "new_value": "50"}, "1 to 5"),
    ({"field": "image", "old_value": "kubesentinel-demo-payments:dev", "new_value": "evil.io/miner:latest"}, "only the image tag"),
    ({"field": "image", "old_value": "kubesentinel-demo-payments:dev", "new_value": "kubesentinel-demo-payments@sha256:abc"}, "digests"),
    ({"field": "env.PORT", "old_value": "3002", "new_value": "1\n2"}, "one line"),
    ({"field": "env.SECRET", "old_value": "x", "new_value": "y"}, "no env var"),
    ({"field": "readinessProbe.httpGet.path", "old_value": "/health", "new_value": "/h; rm -rf"}, "probe path"),
    ({"name": "orders"}, "no Deployment/orders"),
    ({"container": "sidecar"}, "no container"),
])
def test_rejected_changes(payments_yaml, kw, why):
    r = review(prop(**kw), payments_yaml)
    assert not r.accepted
    assert any(why in reason for reason in r.reasons), r.reasons


def test_missing_file_is_rejected():
    r = review(prop(), None)
    assert not r.accepted and any("does not exist" in x for x in r.reasons)
