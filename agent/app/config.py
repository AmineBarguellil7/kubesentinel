"""Settings, read once from environment variables. Nothing is read from files."""

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    groq_api_key: str = field(repr=False)
    groq_model: str
    slack_bot_token: str = field(repr=False)
    slack_channel_id: str = field(repr=False)
    prometheus_url: str
    target_namespace: str


def load_settings() -> Settings:
    return Settings(
        groq_api_key=os.environ.get("GROQ_API_KEY", ""),
        groq_model=os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN", ""),
        slack_channel_id=os.environ.get("SLACK_CHANNEL_ID", ""),
        prometheus_url=os.environ.get(
            "PROMETHEUS_URL", "http://monitoring-kube-prometheus-prometheus.monitoring:9090"
        ).rstrip("/"),
        target_namespace=os.environ.get("TARGET_NAMESPACE", "demo"),
    )
