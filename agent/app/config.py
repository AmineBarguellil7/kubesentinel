"""Settings, read once from environment variables. Nothing is read from files."""

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    groq_api_key: str = field(repr=False)
    groq_model: str
    slack_bot_token: str = field(repr=False)
    slack_app_token: str = field(repr=False)
    slack_channel_id: str = field(repr=False)
    github_token: str = field(repr=False)
    gitops_repo: str
    gitops_base: str
    prometheus_url: str
    target_namespace: str
    # Slack user IDs allowed to click Approve/Reject. Empty = anyone in the channel.
    approvers: frozenset[str]
    db_path: str


def load_settings() -> Settings:
    return Settings(
        groq_api_key=os.environ.get("GROQ_API_KEY", ""),
        groq_model=os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN", ""),
        slack_app_token=os.environ.get("SLACK_APP_TOKEN", ""),
        slack_channel_id=os.environ.get("SLACK_CHANNEL_ID", ""),
        github_token=os.environ.get("GITHUB_TOKEN", ""),
        gitops_repo=os.environ.get("GITOPS_REPO", "AmineBarguellil7/kubesentinel-gitops"),
        gitops_base=os.environ.get("GITOPS_BASE", "main"),
        prometheus_url=os.environ.get(
            "PROMETHEUS_URL", "http://monitoring-kube-prometheus-prometheus.monitoring:9090"
        ).rstrip("/"),
        target_namespace=os.environ.get("TARGET_NAMESPACE", "demo"),
        approvers=frozenset(u for u in os.environ.get("SLACK_APPROVERS", "").replace(",", " ").split() if u),
        db_path=os.environ.get("DB_PATH", "/data/incidents.db"),
    )
