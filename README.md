# KubeSentinel

Self-healing Kubernetes: an AI agent diagnoses Prometheus alerts and ships fixes as GitOps pull requests approved in Slack.

The cluster runs only what is in the [kubesentinel-gitops](https://github.com/AmineBarguellil7/kubesentinel-gitops) repo. When a demo service breaks, the agent collects evidence, asks an LLM for the root cause, proposes a one-line change to that repo as a pull request, and posts it to Slack. A human clicks **Approve and merge**, Argo CD deploys the fix, and the agent says "Resolved" only once the rollout is healthy.

## Demo

**Video:** _coming soon_ <!-- TODO: add the video link -->

| Slack incident message | Fix pull request | Argo CD |
|---|---|---|
| _screenshot placeholder_ <!-- docs/images/slack-incident.png --> | _screenshot placeholder_ <!-- docs/images/fix-pr.png --> | _screenshot placeholder_ <!-- docs/images/argocd.png --> |

## Architecture

```mermaid
flowchart LR
    gitops[("kubesentinel-gitops<br/>(GitHub)")] -->|sync| argo[Argo CD]
    argo -->|deploys| shop["Demo shop<br/>api → orders → payments, redis"]
    shop -->|metrics| prom[Prometheus]
    prom -->|alerts| am[Alertmanager]
    am -->|webhook| agent["KubeSentinel agent<br/>LangGraph + Groq<br/>read-only tools"]
    agent -. "get/list/watch<br/>pods, logs, events" .-> shop
    agent -. PromQL .-> prom
    agent -->|fix branch + PR| pr[Fix pull request]
    agent -->|incident message| slack[Slack]
    slack -->|Approve and merge| agent
    pr -->|squash-merge to main| gitops
```

Everything runs on a local [kind](https://kind.sigs.k8s.io/) cluster (1 control plane, 2 workers). Terraform creates the cluster and installs Argo CD; from then on, Argo CD deploys everything else from the GitOps repo.

## How it works

1. **Alert.** Prometheus evaluates three demo rules (`DemoServiceDown`, `DemoHighErrorRate`, `DemoPodUnhealthy`). Alertmanager groups `namespace="demo"` alerts by namespace and sends them to the agent's webhook.
2. **Evidence.** The agent opens one incident per problem and gathers evidence with read-only tools: pod status and last termination reason, recent logs, events, deployments and Prometheus queries.
3. **Diagnosis.** A LangGraph pipeline sends the evidence and the service call chain to Groq (`openai/gpt-oss-120b`, temperature 0, structured output). Code works out the first broken service in the chain; if the model blames another service, it is asked again, and the code's answer wins with low confidence.
4. **Fix proposal.** The LLM proposes one change to a manifest. A plain-code reviewer checks it against an allow-list. If it passes, the agent commits it to a `fix/<alert>-<incident>` branch and opens a pull request.
5. **Approval.** The Slack message shows the diagnosis, the diff and two buttons. An allowed approver clicks **Approve and merge** (squash-merge) or **Reject** (close the PR). Slack runs over Socket Mode, so there is no public endpoint.
6. **Deploy and verify.** Argo CD syncs the merged commit. The agent checks that the new value is live, that the rollout is healthy with no restarts for 3 minutes, and that the alerts have cleared. Only then does it post "Resolved".

## Results

End-to-end tests on the kind cluster, 2026-11-27 to 2026-11-30. Every number comes from agent logs, Argo CD, Kubernetes events, Prometheus or git history. Full timelines, problems found and the fixes made: [docs/test-results.md](docs/test-results.md).

| Scenario | Alert | Agent diagnosis | Fix | Time to diagnosis | Time to recovery |
|---|---|---|---|---|---|
| payments scaled to 0, run 1 (v1) | `DemoServiceDown`, `DemoHighErrorRate` ×2 | None: Groq returned 404 for the model. The raw-evidence fallback was posted. | Manual revert in Git (no fix PRs in v1) | — (fallback posted 5.2s after the alert) | — (not measured) |
| payments scaled to 0, run 2 (v1) | `DemoServiceDown`, `DemoHighErrorRate` ×2 | payments, high, for 2 of 3 alerts. The api alert blamed `orders` (fixed in v2 by the call-chain check). | Manual revert in Git | 6.0s, 3.0s, 2.1s | 3m 36s from restore deployed to the last "Resolved" |
| payments memory limit 20Mi, OOMKilled (v2) | `DemoPodCrashLooping` | payments, high: OOMKilled, limit 20Mi too low | PR #1: memory limit 20Mi → 128Mi, approved in Slack | 4.5s (Slack message at 7.7s) | about 6m 42s, alert first firing → new pod Ready (2m 22s after merge) |
| Bad image tag `:v9-broken` on payments (v2 + fixes) | `DemoPodUnhealthy` | payments, high: non-existent image tag, ImagePullBackOff | PR #2: image `:v9-broken` → `:dev`, approved in Slack | 6.6s (Slack message at 14.4s) | 6m 37s, first alert → rollout healthy (2m 52s after merge) |

The recovery times include the time a human took to click Approve (2m 42s in the bad-image test). In the bad-image test the old payments pod stayed Ready throughout, so the time measures the failed rollout, not an outage.

Resilience checks:

| Check | Result |
|---|---|
| Argo CD retry with an invalid commit, then a fix commit | Fix deployed 39s after the push, with no manual refresh or terminate |
| Agent pod deleted while an incident awaited approval | Incident reloaded from SQLite and reconciled with GitHub in about 2s; the later approval click worked |
| One incident per problem (bad-image test) | One incident, one message, one PR, 0 re-fires |
| Agent unit tests | 104 passed |
| `promtool test rules` on the demo alerts | Passed |

The OOMKilled test found real bugs: a "Resolved" posted before the fix was deployed, 8 incident messages for one problem after a restart, and an Argo CD sync stuck on an invalid revision. All three were fixed and retested in the bad-image and resilience tests. Details are in [docs/test-results.md](docs/test-results.md).

## Design decisions

- **Fixes only through GitOps pull requests.** The agent never touches the cluster or `main`. It writes only to `fix/*` branches of the GitOps repo, and `main` changes only when a human approves the merge. Every fix is reviewed, versioned and revertible.
- **Read-only cluster access.** The agent's ServiceAccount has a Role in `demo` with `get/list/watch` on pods, pods/log, events, deployments and replicasets. No Secrets, no write verbs, no ClusterRole. Only environment variable names are collected, never values.
- **Deterministic reviewer with an allow-list.** The LLM proposes; plain code decides. Allowed: `replicas` (1–5), the image tag, CPU/memory requests and limits, literal env values and httpGet probe paths/ports, in a Deployment under `apps/demo/`. The old value must match `main` and the diff must be at most 4 lines. A reused PR must contain exactly the reviewed change.
- **Approvals restricted to approvers.** `SLACK_APPROVERS` lists the Slack user IDs allowed to click. Each button works once. Buttons disappear when the incident closes, and a click on an unknown or closed incident changes nothing.
- **One incident per problem.** Alertmanager groups demo alerts by namespace. An alert that fires again within 30 minutes for the same service and cause rejoins the open incident. One incident means one Slack message, one diagnosis and at most one PR. Incidents are stored in SQLite, so a restart doesn't create duplicates.
- **Honest "Resolved".** Alerts can clear while a pod is still crash-looping (CrashLoopBackOff backoff). "Resolved" therefore requires a merged fix that is live, a healthy rollout with no restarts for 3 minutes, and cleared alerts. If alerts clear without a fix, the agent says so.
- **Liveness vs readiness.** `orders` has `/livez` (process alive) for liveness and `/health` (Redis and payments reachable) for readiness. A failing dependency takes the pod out of the Service instead of restarting it in a loop, so the alerts point at the real cause.
- **Graceful degradation.** If Groq is down, rate-limited or returns bad output, the incident is still posted with the raw evidence ("AI diagnosis unavailable"). Run 1 above is a real example.
- **Small LLM budget.** About 3K tokens per incident, which fits Groq's free tier.
- **MVP trade-offs (fits a 12 GB RAM laptop).**
  - Loki and Alloy (logs) were removed; the agent reads pod logs from the Kubernetes API instead.
  - Chaos Mesh was removed; scenarios are plain Git commits that break a manifest, which also tests the GitOps path.
  - Grafana is off (one-line switch); the dashboard JSON stays in the GitOps repo.
  - Prometheus keeps 2 days of metrics on `emptyDir`, and every pod has small requests and limits.
  - SQLite on a 64Mi volume instead of a database server; one agent replica.
  - Images are built locally and loaded into kind instead of being pulled from a registry.

## Tech stack

- **Cluster:** kind, Terraform (`tehcyx/kind` provider), Argo CD (Helm chart, app of apps)
- **Demo shop:** Node.js services `api`, `orders`, `payments`, plus Redis; Docker
- **Observability:** kube-prometheus-stack (Prometheus, Alertmanager, kube-state-metrics, node-exporter), metrics-server, promtool tests
- **Agent:** Python 3.12, FastAPI, LangGraph, LangChain Groq (`openai/gpt-oss-120b`), Kubernetes Python client, Slack Bolt (Socket Mode), GitHub REST API, ruamel.yaml, SQLite, pytest
- **CI:** GitHub Actions (service smoke tests, image builds, docker compose checkout test)

## Repository layout

```
agent/          KubeSentinel agent (FastAPI + LangGraph) and its tests
services/       demo-api, demo-orders, demo-payments (Node.js)
infra/terraform kind cluster + Argo CD + root app
chaos/load/     in-cluster load generator (make load)
docs/           test results
```

Kubernetes manifests live in [kubesentinel-gitops](https://github.com/AmineBarguellil7/kubesentinel-gitops), not here.

## Quick start

Prerequisites: Docker, Terraform ≥ 1.5, kubectl, make, and network access to GitHub.

```bash
make cluster-up      # kind cluster + Argo CD + root app (Argo CD then deploys the GitOps repo)
make images          # build the demo and agent images and load them into kind
make agent-secrets   # create the agent's Secret from ~/.secrets and restart the agent
make gitops-status   # Argo CD applications: expect Synced / Healthy
make agent-logs      # follow the agent
make agent-demo-logs # only the one-line-per-step demo stream (DEMO_LOG=true in the Deployment)
```

Break something by committing to the GitOps repo (for example a non-existent image tag in `apps/demo/payments.yaml`), and run `make load` to send traffic. `make help` lists every target; `make cluster-down` deletes the cluster.

### Secrets

`make agent-secrets` reads one file per secret from `~/.secrets/` (override with `SECRETS_DIR=...`):

| File | What it is | Where to create it |
|---|---|---|
| `groq_api_key` | Groq API key | [console.groq.com/keys](https://console.groq.com/keys) |
| `slack_bot_token` | Bot token (`xoxb-…`), scope `chat:write` | Your Slack app at [api.slack.com/apps](https://api.slack.com/apps) → OAuth & Permissions. Install the app and invite the bot to the channel. |
| `slack_app_token` | App-level token (`xapp-…`), scope `connections:write` | Same app → Basic Information → App-Level Tokens. Enable Socket Mode and Interactivity. |
| `slack_channel_id` | ID of the incident channel (`C…`) | Slack → channel details, at the bottom |
| `github_token` | Fine-grained personal access token: **only** the GitOps repo, Contents and Pull requests read/write | GitHub → Settings → Developer settings → Fine-grained tokens |

Non-secret settings (`GROQ_MODEL`, `SLACK_APPROVERS`, `GITOPS_REPO`, `PROMETHEUS_URL`, …) are env vars in `apps/agent/deployment.yaml` in the GitOps repo. Set `SLACK_APPROVERS` to your own Slack user ID.

### Agent tests

```bash
cd agent
pip install -r requirements-dev.txt
python -m pytest -q
```

## Security

- **No secrets in Git.** Neither repo contains a token or key. `.env`, Terraform state and the generated kubeconfig are git-ignored.
- **How secrets are loaded:** `make agent-secrets` builds the Kubernetes Secret `kubesentinel-agent` from the files in `~/.secrets/` and pipes it straight to `kubectl apply`. Values are passed through process substitution, so they never touch the disk or the process list. The agent reads them as env vars (`envFrom`), and the settings object hides them from its `repr`.
- **Least privilege:** read-only RBAC in one namespace; a GitHub token scoped to the GitOps repo; the agent writes only to `fix/*` branches; approvals limited to listed Slack users. The agent runs as a non-root user (UID 10001).
- **Untrusted input:** logs and other cluster data are wrapped as untrusted text in the prompt, and nothing the LLM produces runs without passing the reviewer and a human approval.

## Limitations and next steps

- **GitHub App instead of a personal token:** short-lived installation tokens and a bot identity for commits and PRs.
- **Persistent bot identity:** PRs and merges currently appear under the token owner's account.
- **Kyverno:** policies in the cluster (resource limits, allowed image tags, no `latest`) as a second guard beside the reviewer.
- **CI eval job:** replay recorded incidents against the diagnosis prompt in CI and score the answers; also run the agent unit tests in CI (today they run locally).
- **Sealed Secrets** (or External Secrets) so the agent's Secret can live in Git, encrypted, instead of being created by hand.
- Other known gaps: "Resolved" waits up to Alertmanager's 5m `group_interval` after alerts clear; one agent replica; one demo namespace; old Slack messages from the first test couldn't be marked superseded.

## License

See [LICENSE.txt](LICENSE.txt).
