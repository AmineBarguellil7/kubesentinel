"""Incidents: one per Alertmanager alert group, i.e. per namespace for the demo route.

All alerts that fire together end up in one incident: one Slack message, one diagnosis, at most
one fix PR. State lives in memory (MVP): a restart forgets open incidents.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .alertmanager import SEVERITY_ORDER, Alert, AlertGroup, services_from_alerts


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


# Status of the fix workflow. Resolution of the alerts is tracked separately (resolved_at).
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
    resolved_at: datetime | None = None
    decision_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @staticmethod
    def make_id(group_key: str, started_at: datetime) -> str:
        return hashlib.sha1(f"{group_key}|{started_at.isoformat()}".encode()).hexdigest()[:7]

    def update_alerts(self, group: AlertGroup) -> bool:
        """Merge the alerts of a notification. Returns True if anything changed."""
        changed = False
        for a in group.alerts:
            key = a.fingerprint or str(sorted(a.labels.items()))
            old = self.alerts.get(key)
            if old is None or old.status != a.status:
                changed = True
            self.alerts[key] = a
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
    def __init__(self) -> None:
        self.open: dict[str, Incident] = {}  # group key -> incident still firing
        self.by_id: dict[str, Incident] = {}  # every incident, for button clicks after resolution

    def get_or_create(self, group: AlertGroup) -> tuple[Incident, bool]:
        inc = self.open.get(group.group_key)
        if inc is not None:
            return inc, False
        starts = [t for a in group.alerts if (t := parse_ts(a.starts_at))]
        started = min(starts) if starts else utcnow()
        inc = Incident(
            id=Incident.make_id(group.group_key, started),
            group_key=group.group_key,
            namespace=group.common_labels.get("namespace") or group.group_labels.get("namespace", ""),
            started_at=started,
        )
        self.open[group.group_key] = inc
        self.by_id[inc.id] = inc
        return inc, True

    def close(self, group_key: str) -> Incident | None:
        return self.open.pop(group_key, None)
