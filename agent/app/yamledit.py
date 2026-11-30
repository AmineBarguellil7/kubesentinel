"""Find and change one field of a Deployment, in Git YAML (ruamel round-trip) or a live object.

Field paths (container-relative except "replicas"), the same for the YAML and for the live
Deployment as returned by the API client's sanitize_for_serialization (camelCase keys):
  replicas
  image
  resources.(requests|limits).(cpu|memory)
  env.<NAME>                                 the "value" of that env var
  (readinessProbe|livenessProbe|startupProbe).httpGet.(path|port)
"""

from __future__ import annotations

import difflib
import io
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, SingleQuotedScalarString


class FieldError(ValueError):
    pass


def _yaml() -> YAML:
    y = YAML()  # round-trip: keeps comments, key order, flow style and quotes
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)  # the repo's style: "- name:" indented under the key
    y.width = 4096
    return y


def find_doc(docs: list, kind: str, name: str):
    for d in docs:
        if isinstance(d, dict) and d.get("kind") == kind and (d.get("metadata") or {}).get("name") == name:
            return d
    raise FieldError(f"no {kind}/{name} in the file")


def _container(doc, container: str | None):
    try:
        containers = doc["spec"]["template"]["spec"]["containers"]
    except (KeyError, TypeError):
        raise FieldError("no containers in the pod template") from None
    if not container:
        if len(containers) == 1:
            return containers[0]
        raise FieldError("container must be named (the pod has several)")
    for c in containers:
        if c.get("name") == container:
            return c
    raise FieldError(f"no container {container!r}")


def locate(doc, container: str | None, field: str) -> tuple[Any, Any]:
    """Return (parent, key) such that parent[key] is the field. The field must already exist."""
    if field == "replicas":
        spec = doc.get("spec") or {}
        if "replicas" not in spec:
            raise FieldError("spec.replicas is not set in the manifest")
        return spec, "replicas"
    c = _container(doc, container)
    parts = field.split(".")
    if field == "image":
        return c, "image"
    if parts[0] == "resources" and len(parts) == 3:
        section = (c.get("resources") or {}).get(parts[1])
        if not section or parts[2] not in section:
            raise FieldError(f"{field} is not set in the manifest")
        return section, parts[2]
    if parts[0] == "env" and len(parts) == 2:
        for e in c.get("env") or []:
            if e.get("name") == parts[1]:
                if "value" not in e:
                    raise FieldError(f"env {parts[1]} has no literal value")
                return e, "value"
        raise FieldError(f"no env var {parts[1]}")
    if len(parts) == 3 and parts[1] == "httpGet":
        http_get = (c.get(parts[0]) or {}).get("httpGet")
        if not http_get or parts[2] not in http_get:
            raise FieldError(f"{field} is not set in the manifest")
        return http_get, parts[2]
    raise FieldError(f"unsupported field {field!r}")


def get_value(doc, container: str | None, field: str) -> Any:
    parent, key = locate(doc, container, field)
    return parent[key]


def _typed(old: Any, new: str, field: str) -> Any:
    if field == "replicas" or (field.endswith(".port") and new.isdigit()):
        return int(new)
    if isinstance(old, DoubleQuotedScalarString):
        return DoubleQuotedScalarString(new)
    if isinstance(old, SingleQuotedScalarString):
        return SingleQuotedScalarString(new)
    return new


def load_docs(text: str) -> list:
    return [d for d in _yaml().load_all(text)]


def dump_docs(docs: list) -> str:
    buf = io.StringIO()
    _yaml().dump_all(docs, buf)
    return buf.getvalue()


def edit(text: str, kind: str, name: str, container: str | None, field: str, new_value: str) -> str:
    docs = load_docs(text)
    doc = find_doc(docs, kind, name)
    parent, key = locate(doc, container, field)
    parent[key] = _typed(parent[key], new_value, field)
    return dump_docs(docs)


def unified_diff(old: str, new: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}", n=2)
    )


def changed_lines(diff: str) -> int:
    return sum(
        1 for line in diff.splitlines()
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    )
