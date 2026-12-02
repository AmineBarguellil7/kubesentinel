"""Incidents: one per Alertmanager alert group, i.e. per namespace for the demo route.

All alerts that fire together end up in one incident: one Slack message, one diagnosis, at most
one fix PR. Alerts that come back within REJOIN_WINDOW for the same service and cause join the
existing incident. Incidents are persisted in SQLite, so a restart forgets nothing.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from typing import Any

from .alertmanager import SEVERITY_ORDER, Alert, AlertGroup, services_from_alerts


REJOIN_WINDOW = timedelta(minutes=30)
# Causes that say little: they match any other cause of the same service.
GENERIC_CAUSES = {"not_ready", "errors", "unknown"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> datetime | None:
    if not value or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s" if h else (f"{m}m {s}s" if m else f"{s}s")


# Lifecycle of the incident (state):
#   open        alerts firing, or a fix was merged and is being verified
#   quiet       alerts cleared without a merged fix; alerts that come back join this incident
#   resolved    fix merged, rollout healthy and stable, alerts cleared
#   closed      stayed quiet for REJOIN_WINDOW without a fix (or an orphan PR found at startup)
#   superseded  another incident took over (superseded_by)
# Only open and quiet incidents show buttons or accept clicks.
ACTIVE_STATES = ("open", "quiet")

# Status of the fix workflow, independent of the state:
#   open              diagnosed, no PR (no fix proposed, rejected by the reviewer, or error)
#   awaiting_approval PR open, buttons shown
#   merging/rejecting a click is being processed (buttons already gone)
#   merged/rejected   final
#   failed            merge/close failed; see decision["error"]
@dataclass
class Incident:
    id: str
    group_key: str
    namespace: str
    started_at: datetime
    service: str = "unknown"
    cause: str = "unknown"
    state: str = "open"
    superseded_by: str | None = None
    refires: int = 0
    healthy_notified: bool = False  # "rollout healthy" was posted
    warned: bool = False  # "still not healthy" was posted
    dirty: bool = False  # the Slack message could not be updated yet
    received_at: datetime = field(default_factory=utcnow)
    alerts: dict[str, Alert] = field(default_factory=dict)
    status: str = "open"
    evidence_text: str = ""
    diagnosis: dict | None = None
    diagnosis_error: str | None = None
    proposal: dict | None = None
    fix_note: str | None = None
    pr: dict | None = None
    diff: str = ""
    decision: dict[str, Any] | None = None
    slack_ts: str | None = None
    slack_channel: str | None = None
    merged_at: datetime | None = None
    synced_at: datetime | None = None
    healthy_at: datetime | None = None
    stable_at: datetime | None = None
    cleared_at: datetime | None = None  # alerts cleared (Alertmanager "resolved" received)
    resolved_at: datetime | None = None
    decision_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    def same_problem(self, service: str, cause: str) -> bool:
        return self.service == service and (
            self.cause == cause or self.cause in GENERIC_CAUSES or cause in GENERIC_CAUSES
        )

    def reopen(self, cause: str) -> None:
        """Alerts of the same problem came back."""
        self.state, self.cleared_at, self.resolved_at = "open", None, None
        self.healthy_at = self.stable_at = None
        self.refires += 1
        if self.cause in GENERIC_CAUSES:
            self.cause = cause

    def to_json(self) -> str:
        out: dict[str, Any] = {}
        for f in fields(self):
            v = getattr(self, f.name)
            if f.name == "decision_lock":
                continue
            if f.name == "alerts":
                v = {k: a.model_dump(by_alias=True) for k, a in v.items()}
            out[f.name] = v.isoformat() if isinstance(v, datetime) else v
        return json.dumps(out)

    @classmethod
    def from_json(cls, text: str) -> "Incident":
        data = json.loads(text)
        known = {f.name for f in fields(cls)} - {"decision_lock"}
        data = {k: v for k, v in data.items() if k in known}
        for k, v in data.items():
            if k.endswith("_at") and v:
                data[k] = datetime.fromisoformat(v)
        data["alerts"] = {k: Alert.model_validate(a) for k, a in data.get("alerts", {}).items()}
        return cls(**data)

    def update_alerts(self, group: AlertGroup) -> bool:
        """Merge the alerts of a notification. Returns True if anything changed."""
        changed = False
        seen: set[str] = set()
        for a in group.alerts:
            key = a.fingerprint or str(sorted(a.labels.items()))
            old = self.alerts.get(key)
            if old is None or old.status != a.status:
                changed = True
            self.alerts[key] = a
            seen.add(key)
        # Every notification carries the whole group: an alert that is missing has cleared.
        if not group.truncated_alerts:
            for key, a in self.alerts.items():
                if a.status == "firing" and (key not in seen or group.status == "resolved"):
                    a.status = "resolved"
                    changed = True
        return changed

    @property
    def firing(self) -> list[Alert]:
        return sorted(
            (a for a in self.alerts.values() if a.status == "firing"),
            key=lambda a: (SEVERITY_ORDER.get(a.labels.get("severity", ""), 9), a.starts_at),
        )

    @property
    def resolved_alerts(self) -> list[Alert]:
        return [a for a in self.alerts.values() if a.status == "resolved"]

    @property
    def severity(self) -> str:
        sev = [a.labels.get("severity", "none") for a in self.alerts.values()]
        return min(sev, key=lambda s: SEVERITY_ORDER.get(s, 9)) if sev else "none"

    @property
    def primary_alertname(self) -> str:
        alerts = self.firing or list(self.alerts.values())
        return alerts[0].labels.get("alertname", "alert") if alerts else "alert"

    def affected_services(self) -> list[str]:
        return services_from_alerts(self.firing or list(self.alerts.values()))


class IncidentStore:
    """Incidents in SQLite, with a copy in memory (by_id). save() after every change."""

    def __init__(self, path: str = ":memory:") -> None:
        self._lock = threading.Lock()  # save() is also called from the pipeline's thread
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, service TEXT, cause TEXT, "
            "pr_number INTEGER, slack_ts TEXT, state TEXT, status TEXT, data TEXT NOT NULL)"
        )
        self._db.commit()
        self.by_id: dict[str, Incident] = {}
        for (data,) in self._db.execute("SELECT data FROM incidents").fetchall():
            inc = Incident.from_json(data)
            self.by_id[inc.id] = inc

    def save(self, inc: Incident) -> None:
        row = (inc.id, inc.service, inc.cause, (inc.pr or {}).get("number"), inc.slack_ts,
               inc.state, inc.status, inc.to_json())
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO incidents VALUES (?,?,?,?,?,?,?,?)", row)

    def add(self, inc: Incident) -> Incident:
        if inc.id in self.by_id:
            raise ValueError(f"duplicate incident id {inc.id}")
        self.save(inc)
        self.by_id[inc.id] = inc
        return inc

    def create(self, group: AlertGroup, service: str = "unknown", cause: str = "unknown") -> Incident:
        inc_id = uuid.uuid4().hex[:8]
        while inc_id in self.by_id:
            inc_id = uuid.uuid4().hex[:8]
        starts = [t for a in group.firing if (t := parse_ts(a.starts_at))]
        inc = Incident(
            id=inc_id,
            group_key=group.group_key,
            namespace=group.common_labels.get("namespace") or group.group_labels.get("namespace", ""),
            started_at=min(starts) if starts else utcnow(),
            service=service,
            cause=cause,
        )
        inc.update_alerts(group)
        return self.add(inc)

    def active(self) -> list[Incident]:
        return [i for i in self.by_id.values() if i.active]

    def firing(self, group_key: str) -> Incident | None:
        """The incident of this group whose alerts have not cleared yet."""
        return next((i for i in self.active() if i.group_key == group_key and i.cleared_at is None), None)

    def to_rejoin(self, group_key: str, service: str, cause: str, now: datetime | None = None) -> Incident | None:
        """The latest incident of the same problem that cleared less than REJOIN_WINDOW ago."""
        now = now or utcnow()
        found = [
            i for i in self.by_id.values()
            if i.group_key == group_key and i.cleared_at and i.state != "superseded"
            and i.same_problem(service, cause)
            and now - i.cleared_at <= REJOIN_WINDOW
        ]
        return max(found, key=lambda i: i.cleared_at, default=None)
