# KubeSentinel

**A self-healing Kubernetes cluster with a human in the loop.**

When something breaks, an AI agent finds the cause, writes the fix as a pull request, and asks a human to approve it in Slack. After the approval, the fix is deployed automatically and the agent checks that everything is healthy again.

The agent can **read** the cluster but can **never change it directly**. Every fix goes through Git, a safety check and a human.

## Demo

https://github.com/user-attachments/assets/4a07c30c-301d-4ae1-ae0b-198f254fc890

This video shows one real incident (`204775db`): a bad memory setting crashes the `payments` service, the agent posts the cause and a fix to Slack, a human approves it, and the service is healthy again. The fix is [PR #3](https://github.com/AmineBarguellil7/kubesentinel-gitops/pull/3).

## How it works, step by step

1. **A bad change is pushed.** Someone sets the `payments` memory to `20Mi` in the [GitOps repo](https://github.com/AmineBarguellil7/kubesentinel-gitops).
2. **Argo CD deploys it.** The pod needs more memory than that, so Kubernetes kills it (`OOMKilled`, exit code 137) again and again.
3. **Prometheus notices** and fires the alert `DemoPodUnhealthy`. **Alertmanager** sends it to the agent.
4. **The agent collects facts (read-only):** pod status, restarts, the reason it died, events, logs, the deployment settings, and error rates from Prometheus.
5. **An LLM finds the cause.** The agent sends those facts to Groq (`openai/gpt-oss-120b`) and gets back: *"memory limit 20Mi too low, confidence high"*.
6. **The LLM proposes one fix** (`limits.memory 20Mi → 128Mi`), and a **plain-code safety check** decides if it's allowed.
7. **The agent opens a pull request** and **posts to Slack**: the cause, the evidence, the diff, and **Approve / Reject** buttons.
8. **A human approves.** The agent merges the PR, Argo CD deploys the fix, and the agent says **Resolved** only after the new pod has run 3 minutes without restarting.

```mermaid
flowchart LR
    human([Human pushes a change]) --> gitops[("GitOps repo<br/>(GitHub)")]
    gitops -->|sync| argo[Argo CD]
    argo -->|deploys| shop["Demo shop<br/>api → orders → payments"]
    shop -->|metrics| prom[Prometheus]
    prom -->|alert| am[Alertmanager]
    am -->|webhook| agent["AI agent<br/>LangGraph + Groq LLM"]
    agent -. "read-only" .-> shop
    agent -->|fix PR| pr[Pull request]
    agent -->|incident| slack[Slack]
    slack -->|Approve| agent
    pr -->|merge| gitops
```

Everything runs on a local [kind](https://kind.sigs.k8s.io/) cluster (1 control plane + 2 workers). Terraform creates it and installs Argo CD. From then on, Argo CD deploys everything from the GitOps repo.

## Inside the agent

The agent is one Python pod. Two pieces do the work:

- **FastAPI is the front door.** It receives the alert from Alertmanager on `/alert` and starts an incident.
- **LangGraph is the checklist.** It runs the steps in order and passes one shared "case file" from step to step:

```
evidence → diagnose → propose_fix → review → open PR → post to Slack
```

If a step fails, the graph takes another path. For example, if the fix is rejected, it skips the PR and only posts the diagnosis. If Groq is down, it posts the raw evidence.

**What the LLM gets and gives back.** The agent sends the alert, the facts it collected and the service chain (`api → orders → payments`). The LLM must answer in a fixed format: suspected service, confidence, severity, root cause, evidence and suggested fix. The Slack message is that answer, laid out with buttons.

**Two checks so the AI can't go wrong alone:**
- **Call-chain check.** The code also works out which service is broken itself (not just failing because of another one). If the LLM blames a different service, it is asked again, and the code's answer wins with low confidence.
- **Safety review (no AI).** A fix becomes a PR only if every rule passes: the file is a Deployment in `apps/demo/`, the field is on the allow-list (replicas 1–5, image tag, CPU/memory, env values, probe paths/ports), the old value matches `main`, and the change is at most 4 lines. Anything else gets a diagnosis in Slack but no PR, and a human fixes it.

## Tools

| Part | Tools | What they do here |
|---|---|---|
| Infrastructure | Terraform, kind, Kubernetes, Helm | Build the cluster and install the platform as code |
| GitOps | Argo CD | Keep the cluster identical to the GitOps repo |
| Demo shop | Node.js + Express, Redis, Docker | Three small services to break and heal |
| Monitoring | Prometheus, Alertmanager, kube-state-metrics, metrics-server | Detect the problem and call the agent |
| AI agent | Python, FastAPI, LangGraph, Groq (`openai/gpt-oss-120b`) | Collect facts, find the cause, propose a fix |
| Changes | GitHub API, ruamel.yaml | Edit the manifest cleanly, open and merge the PR |
| Approval | Slack (Bolt, Socket Mode, Block Kit) | Incident message with Approve / Reject buttons |
| Memory and tests | SQLite, pytest, promtool | Remember incidents after a restart; 116 agent tests; alert rule tests |
| CI | GitHub Actions, GHCR | Test the services and build the images on every push |

## Results

Real end-to-end runs on the kind cluster, 2026-11-27 to 2026-11-30, plus the recorded video run on 2026-12-02.

| Failure | Fix | Alert → Slack message |
|---|---|---|
| Memory limit `20Mi` (OOMKilled) | [PR #1](https://github.com/AmineBarguellil7/kubesentinel-gitops/pull/1): limit → `128Mi` | 7.7 s |
| Image tag that doesn't exist (ImagePullBackOff) | [PR #2](https://github.com/AmineBarguellil7/kubesentinel-gitops/pull/2): image → `:dev` | 14.4 s |
| Memory limit `20Mi` (OOMKilled), **the video** | [PR #3](https://github.com/AmineBarguellil7/kubesentinel-gitops/pull/3): limit → `128Mi` | 30.1 s |

**About the times:** "Alert → Slack" is the agent's own work, from receiving the alert to posting the diagnosis and a reviewed fix PR. The full recovery takes longer because it also includes the human reviewing and approving (on purpose), Argo CD syncing, and the 3-minute stability check. In the video run, approval → deployed took 1 min 11 s and approval → healthy took 1 min 51 s.

The first tests found real bugs, all fixed and retested: a "Resolved" posted before the fix was live, 8 Slack messages for one problem after a restart, and an Argo CD sync stuck on a broken commit.

## Design choices

- **AI proposes, code checks, a human decides.** The agent never pushes to `main` and never changes the cluster.
- **Read-only access.** The agent can only `get/list/watch` pods, logs, events, deployments and replicasets in the `demo` namespace. It can't read Secrets.
- **Only approved people can click.** `SLACK_APPROVERS` lists the allowed Slack users, and each button works once.
- **One incident per problem.** Repeated alerts join the open incident: one Slack message, at most one PR.
- **Honest "Resolved".** A crash-looping pod can look fine for a moment, so the agent waits 3 minutes with no restarts before saying it's fixed.
- **Small LLM budget.** About 3K tokens per incident, within Groq's free tier.

## Quick start

You need Docker, Terraform ≥ 1.5, kubectl and make.

```bash
make cluster-up       # create the kind cluster + Argo CD (Argo CD then deploys the GitOps repo)
make images           # build the demo and agent images and load them into kind
make agent-secrets    # create the agent's Secret from your key files and restart the agent
make gitops-status    # check everything is Synced / Healthy
make agent-demo-logs  # watch the agent, one line per step
```

To try it, commit a breaking change to `apps/demo/payments.yaml` in the GitOps repo (for example memory `20Mi`), then run `make load DURATION=10m` to send test traffic. `make help` lists every command; `make cluster-down` deletes everything.

<details>
<summary>Keys the agent needs (one file each in <code>~/.secrets/</code>, never in Git)</summary>

| File | What it is |
|---|---|
| `groq_api_key` | Groq API key ([console.groq.com/keys](https://console.groq.com/keys)) |
| `slack_bot_token` | Slack bot token, scope `chat:write` |
| `slack_app_token` | Slack app-level token, scope `connections:write` (Socket Mode on) |
| `slack_channel_id` | ID of the incident channel |
| `github_token` | Fine-grained GitHub token for the GitOps repo **only** (Contents + Pull requests) |

Other settings (`GROQ_MODEL`, `SLACK_APPROVERS`, …) are in `apps/agent/deployment.yaml` in the GitOps repo.

Run the agent tests: `cd agent && pip install -r requirements-dev.txt && python -m pytest -q`
</details>

## Security

- **No keys or tokens in Git.** They live in local files and a Kubernetes Secret. `make agent-secrets` sends them straight to the cluster without writing them to disk.
- **Least privilege.** Read-only cluster access, a GitHub token limited to the GitOps repo, and a non-root agent container.
- **Untrusted input.** Logs and events are sent to the LLM as data, never as instructions, and nothing it suggests runs without the safety review and a human.

## Repository layout

```
agent/            the AI agent (FastAPI + LangGraph) and its tests
services/         the demo services: api, orders, payments (Node.js)
infra/terraform/  kind cluster + Argo CD
chaos/load/       test traffic generator (make load)
docs/             test results
```

The Kubernetes manifests live in [kubesentinel-gitops](https://github.com/AmineBarguellil7/kubesentinel-gitops).

## Limits and next steps

- **Narrow on purpose.** The agent diagnoses any alert but only proposes fixes for a small set of safe settings. Code bugs or database problems get a diagnosis only.
- **Tested on two failure types** so far: memory limit and bad image tag. More scripted scenarios are planned.
- **A GitHub App with its own bot identity.** Today PRs appear under my account because the agent uses my fine-grained token.
- **Kyverno policies** as a second guard beside the safety review.
- **An approval reminder:** re-ping Slack or page the next person if nobody approves. Never auto-merge.

## License

See [LICENSE.txt](LICENSE.txt).
