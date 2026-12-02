"""Alertmanager webhook payload (version 4) and helpers on top of it."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The demo services with HTTP metrics, in call order (api -> orders -> payments).
DEMO_SERVICES = ("api", "orders", "payments")


class Alert(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    status: Literal["firing", "resolved"]
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: str = Field(default="", alias="startsAt")
    ends_at: str = Field(default="", alias="endsAt")
    fingerprint: str = ""


class AlertGroup(BaseModel):
    """One webhook call = one alert group (alerts sharing the route's group_by labels)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    version: str = "4"
    group_key: str = Field(alias="groupKey")
    status: Literal["firing", "resolved"]
    receiver: str = ""
    group_labels: dict[str, str] = Field(default_factory=dict, alias="groupLabels")
    common_labels: dict[str, str] = Field(default_factory=dict, alias="commonLabels")
    common_annotations: dict[str, str] = Field(default_factory=dict, alias="commonAnnotations")
    alerts: list[Alert] = Field(default_factory=list)
    truncated_alerts: int = Field(default=0, alias="truncatedAlerts")

    @property
    def alertname(self) -> str:
        return self.common_labels.get("alertname") or self.group_labels.get("alertname") or "unknown"

    @property
    def severity(self) -> str:
        return self.common_labels.get("severity", "none")

    @property
    def firing(self) -> list[Alert]:
        return [a for a in self.alerts if a.status == "firing"]

    @property
    def summary(self) -> str:
        if s := self.common_annotations.get("summary"):
            return s
        first = self.alerts[0].annotations.get("summary", "") if self.alerts else ""
        return first or self.alertname

    def affected_services(self) -> list[str]:
        return services_from_alerts(self.alerts)


SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def services_from_alerts(alerts: list[Alert]) -> list[str]:
    """Demo services named by the alerts (service label, else container, else pod prefix)."""
    found: list[str] = []
    for alert in alerts:
        labels = alert.labels
        candidates = [labels.get("service", ""), labels.get("container", "")]
        pod = labels.get("pod", "")
        candidates += [svc for svc in DEMO_SERVICES if pod.startswith(svc + "-")]
        for c in candidates:
            if c in DEMO_SERVICES and c not in found:
                found.append(c)
    return found
