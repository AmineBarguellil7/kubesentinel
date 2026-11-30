"""Deterministic reviewer for fix proposals. Plain code; the LLM has no say here.

Allowed: replicas, the tag of a container image, cpu/memory requests and limits, literal env var
values, httpGet probe paths and ports, of a Deployment in a file under apps/demo/. The old value
must be exactly what is in Git, and the diff must stay a few lines. Everything else is rejected.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from . import yamledit

ALLOWED_DIR = "apps/demo/"
MAX_CHANGED_LINES = 4  # one value = 1 removed + 1 added line
ALLOWED_FIELD_RE = re.compile(
    r"^(replicas|image|resources\.(requests|limits)\.(cpu|memory)|env\.[A-Za-z_][A-Za-z0-9_]*"
    r"|(readinessProbe|livenessProbe|startupProbe)\.httpGet\.(path|port))$"
)
MEMORY_RE = re.compile(r"^([1-9][0-9]*)(Mi|Gi)$")
CPU_RE = re.compile(r"^(?:([1-9][0-9]*)m|([0-9]+(?:\.[0-9]+)?))$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9/_.\-]{0,100}$")
PORT_NAME_RE = re.compile(r"^[a-z]([a-z0-9-]{0,13}[a-z0-9])?$")


class FixProposal(BaseModel):
    action: Literal["fix", "no_fix"]
    reason: str = Field(description="One line: why this change fixes the root cause, or why no fix is proposed.")
    file: str = Field(default="", description="Path in the GitOps repo, e.g. apps/demo/payments.yaml")
    kind: str = Field(default="Deployment")
    name: str = Field(default="", description="metadata.name of the resource")
    container: str = Field(default="", description="Container name (empty for replicas)")
    field: str = Field(default="", description="One of the allowed field paths")
    old_value: str = Field(default="", description="The value exactly as it is in the manifest now")
    new_value: str = Field(default="")


@dataclass
class Review:
    accepted: bool
    reasons: list[str] = field(default_factory=list)
    new_text: str = ""
    diff: str = ""


def mem_mi(v: str) -> int | None:
    m = MEMORY_RE.match(v)
    return None if not m else int(m.group(1)) * (1024 if m.group(2) == "Gi" else 1)


def cpu_m(v: str) -> float | None:
    m = CPU_RE.match(v)
    if not m:
        return None
    return float(m.group(1)) if m.group(1) else float(m.group(2)) * 1000


def safe_path(path: str) -> str | None:
    norm = posixpath.normpath(path)
    if path != norm or ".." in path.split("/") or not norm.startswith(ALLOWED_DIR):
        return None
    if not norm.endswith((".yaml", ".yml")) or posixpath.basename(norm).startswith("kustomization"):
        return None
    return norm


def _split_image(image: str) -> tuple[str, str]:
    if "@" in image:
        raise ValueError("digest")
    slash = image.rfind("/")
    colon = image.rfind(":")
    return (image[:colon], image[colon + 1:]) if colon > slash else (image, "")


def _check_value(field: str, old: str, new: str) -> list[str]:
    if field == "replicas":
        return [] if new.isdigit() and 1 <= int(new) <= 5 else ["replicas must be an integer from 1 to 5"]
    if field == "image":
        try:
            old_repo, _ = _split_image(old)
            new_repo, new_tag = _split_image(new)
        except ValueError:
            return ["image digests are not allowed"]
        if new_repo != old_repo:
            return ["only the image tag may change, not the repository"]
        return [] if TAG_RE.match(new_tag) else ["invalid image tag"]
    if field.endswith(".memory"):
        mi = mem_mi(new)
        return [] if mi is not None and 16 <= mi <= 2048 else ["memory must look like 128Mi or 1Gi, between 16Mi and 2Gi"]
    if field.endswith(".cpu"):
        m = cpu_m(new)
        return [] if m is not None and 10 <= m <= 2000 else ["cpu must look like 200m or 1, between 10m and 2 cores"]
    if field.startswith("env."):
        ok = len(new) <= 256 and not any(ord(ch) < 32 for ch in new)
        return [] if ok else ["env value must be one line of at most 256 characters"]
    if field.endswith(".path"):
        return [] if PATH_RE.match(new) else ["probe path must look like /health"]
    if field.endswith(".port"):
        ok = (new.isdigit() and 1 <= int(new) <= 65535) or PORT_NAME_RE.match(new)
        return [] if ok else ["probe port must be 1-65535 or a port name"]
    return [f"field {field!r} is not allowed"]


def _requests_within_limits(doc, container: str | None) -> list[str]:
    c = yamledit._container(doc, container)
    res = c.get("resources") or {}
    req, lim = res.get("requests") or {}, res.get("limits") or {}
    problems = []
    for key, conv in (("memory", mem_mi), ("cpu", cpu_m)):
        r, l = req.get(key), lim.get(key)
        if r is not None and l is not None:
            rv, lv = conv(str(r)), conv(str(l))
            if rv is not None and lv is not None and rv > lv:
                problems.append(f"requests.{key} ({r}) would exceed limits.{key} ({l})")
    return problems


def review(p: FixProposal, current_text: str | None) -> Review:
    """current_text: the file as it is now on the base branch (None if it does not exist)."""
    if p.action != "fix":
        return Review(False, ["no fix proposed"])
    reasons: list[str] = []
    if safe_path(p.file) is None:
        reasons.append(f"file {p.file!r} is not a YAML file under {ALLOWED_DIR}")
    if p.kind != "Deployment":
        reasons.append(f"kind {p.kind!r} is not allowed (only Deployment)")
    if not ALLOWED_FIELD_RE.match(p.field):
        reasons.append(f"field {p.field!r} is not allowed")
    if p.old_value == p.new_value:
        reasons.append("old and new value are the same")
    if current_text is None:
        reasons.append(f"{p.file} does not exist in Git")
    if reasons:
        return Review(False, reasons)

    try:
        docs = yamledit.load_docs(current_text)
        doc = yamledit.find_doc(docs, p.kind, p.name)
        current = yamledit.get_value(doc, p.container or None, p.field)
    except yamledit.FieldError as exc:
        return Review(False, [str(exc)])
    except Exception as exc:  # unparsable YAML
        return Review(False, [f"cannot read {p.file}: {type(exc).__name__}"])

    if str(current) != p.old_value:
        return Review(False, [f"old value {p.old_value!r} does not match Git ({current!s})"])
    reasons += _check_value(p.field, p.old_value, p.new_value)
    if reasons:
        return Review(False, reasons)

    new_text = yamledit.edit(current_text, p.kind, p.name, p.container or None, p.field, p.new_value)
    new_doc = yamledit.find_doc(yamledit.load_docs(new_text), p.kind, p.name)
    if p.field.startswith("resources."):
        reasons += _requests_within_limits(new_doc, p.container or None)
    diff = yamledit.unified_diff(current_text, new_text, p.file)
    n = yamledit.changed_lines(diff)
    if n == 0:
        reasons.append("the edit changes nothing")
    elif n > MAX_CHANGED_LINES:
        reasons.append(f"diff too large ({n} changed lines, max {MAX_CHANGED_LINES})")
    if reasons:
        return Review(False, reasons, diff=diff)
    return Review(True, [], new_text=new_text, diff=diff)
