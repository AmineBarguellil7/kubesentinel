# KubeSentinel end-to-end test results

Real results from the end-to-end tests run on the kind cluster `kind-kubesentinel`. Every time and number below comes from the agent logs, Argo CD status, Kubernetes events, Prometheus queries or git history.
"—" means the value doesn't apply or wasn't measured.

All times are UTC. Slack posts are confirmed from the agent logs, where Slack returned a message `ts` or accepted an update. The bot only has `chat:write`, so it can't read the channel back.

## Summary

| # | Date | Scenario | Agent | Incident | PR | Approved | Merged | Argo CD sync | Result |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 2026-11-27 | payments scaled to 0, run 1 | v1 | — (3 alert messages) | — | — | — | 16:04:15 (break) | Diagnosis failed: Groq 404 on `llama-3.3-70b-versatile`. Raw-evidence fallback posted. |
| 2 | 2026-11-27 | payments scaled to 0, run 2 | v1 | — (3 alert messages) | — | — | — | 16:12:10 (break) | 3 diagnoses posted, 2 of 3 named the right service |
| 3 | 2026-11-28 → 30 | payments memory limit 20Mi (OOMKilled) | v2 | `0a0529e`, then `4e59db5` | #1 | 2026-11-30 14:46:08 | 14:46:11 (`e8eb605`) | 14:48:26–27 | Fix worked, but "Resolved" was posted before the fix was deployed |
| 4 | 2026-11-30 | Argo CD retry with a bad commit, then a fix | v2 fixes | — | — | — | — | 15:51:31 | Fix commit applied with no manual action |
| 5 | 2026-11-30 | Agent restart while awaiting approval | v2 fixes | `42f8070b` | #2 | — | — | — | Incident reloaded from SQLite, PR reconciled |
| 6 | 2026-11-30 | Bad image tag on payments (`:v9-broken`) | v2 fixes | `42f8070b` | #2 (new) | 15:56:59.7 | 15:57:04.2 (`1e91a16`) | 15:59:51–52 | Honest "Resolved" at 16:04:07.7, one incident |

---

## 1. v1: payments scaled to 0, run 1 (2026-11-27)

**Setup:**
- Commit `161ae1c` set `replicas: 0` on payments, and Argo CD deployed it at 16:04:14–15.
- `make load` started at about 16:04:18; it sends 2 checkouts/s to `api`.

**Alerts received by the agent:**
- 16:06:36 `DemoServiceDown` (payments)
- 16:07:06 `DemoHighErrorRate` ×2 (api, orders)

v1 used one alert group per alertname and service.

**Diagnosis:**
- None. Groq returned `404 model_not_found` for `llama-3.3-70b-versatile`.
- The fallback worked: 3 "AI diagnosis unavailable" messages with the raw evidence were posted at 16:06:41, 16:07:07 and 16:07:08.
- The DemoServiceDown message was posted 5.2s after its alert arrived.

**Restore and resolution:**
- Commit `0cb8b1f` restored `replicas: 1`, and Argo CD deployed it at 16:07:44–45. The load job was deleted at 16:07:43.
- "Resolved" thread replies were posted at 16:08:37 for `DemoServiceDown` and at 16:11:07 (×2) for `DemoHighErrorRate`.

**Load numbers:** none recorded. The load job was deleted early.

**Problems and fixes:**

| Problem | Fix |
|---|---|
| `llama-3.3-70b-versatile` isn't available on the Groq account. | `GROQ_MODEL=openai/gpt-oss-120b` in the deployment (`3831be7`). It later became the code default in v2. |
| A dry run in the pod after recovery (6.3s) blamed a "transient readiness probe failure" with medium confidence. | No code change in v1. It shows the diagnosis depends on fresh evidence. |

## 2. v1: payments scaled to 0, run 2 (2026-11-27)

**Setup:**
- Commit `afd79c1` set `replicas: 0`, and Argo CD deployed it at 16:12:10.
- `make load` was started.

**Alerts, diagnoses and Slack posts:**

| Alert | Received | Diagnosis done | Slack posted | Suspected service | Confidence |
|---|---|---|---|---|---|
| DemoServiceDown (payments) | 16:14:06.4 | 16:14:12.4 | 16:14:13.0 | payments ✅ | high |
| DemoHighErrorRate (orders) | 16:14:36.4 | 16:14:39.4 | 16:14:39.8 | payments ✅ | high |
| DemoHighErrorRate (api) | 16:15:06.4 | 16:15:08.5 | 16:15:09.1 | **orders** ❌ | high |

**Evidence quoted in the diagnoses:**
- payments had desired=0, ready=0 and no target in Prometheus.
- The `ScalingReplicaSet` event at 16:12:10 showed the scale-down.
- The orders logs had `payments unreachable (ECONNREFUSED)`.
- **orders 5xx share was 84% and api 5xx share was 85%** (Prometheus 2m rates).

**Restore and resolution:**
- Commit `6818d22` restored the replica, and Argo CD deployed it at 16:15:30–31. The load job was deleted.
- "Resolved" replies were posted at 16:16:07 (`DemoServiceDown`), 16:18:37 and 16:19:07 (`DemoHighErrorRate`).
- From restore deployed to the last "Resolved": 3m 36s.

**Agent resources:** `kubectl top` showed 108Mi and 8m CPU under load, and 108Mi and 3m CPU after recovery.

**Problems and fixes:**

| Problem | Fix |
|---|---|
| The api alert blamed `orders`, the nearest dependency, instead of `payments`. | **v2:** the call chain is in the prompt, and code works out the first broken service. The LLM is asked again if it disagrees, and the code's answer wins with low confidence. A test covers payments at 0 with 5xx on api and orders. |
| 3 Slack messages for one problem. | **v2:** Alertmanager groups demo alerts by `namespace` only (`group_wait` 30s, `group_interval` 5m), giving one incident and one message. |
| The evidence counted old restarts as signal ("orders has 7 restarts"). | Not fixed specifically. |
| Thread mapping was in memory, so it was lost on restart. | Fixed later with SQLite (test 5). |

## 3. v2 scenario 1: payments memory limit 20Mi, OOMKilled (2026-11-28 to 2026-11-30)

### Setup (2026-11-28)
- `b5c4a44` set the payments memory limit to 20Mi.
- Kubernetes rejected it because the 64Mi request is above the 20Mi limit. Argo CD kept retrying that revision ("Retrying attempt #3 at 14:28:58", then #6 at 14:38:59), even after the next commit.
- `5ddf886` also set the **request** to 20Mi. The stuck sync was ended by patching the Application's `operationState` to `Terminating`, outside Git. Argo CD then deployed `5ddf886` at 14:36:57.
- The 20Mi pod `payments-75c5b89949-wggtz` started at about 14:37:00 and used 18Mi under load at 14:37:19.
- **Load:** `make load` (2 checkouts/s, 5m) started at about 14:37. The first OOMKill restart was at 14:40:08, and `make load DURATION=15m` was restarted at 14:40:20.

### Incident `0a0529e` (2026-11-28)

| Time | Event |
|---|---|
| 14:42:18.9 | Alert `DemoPodCrashLooping` received (1 alert); incident `0a0529e` created |
| 14:42:26.3 | Diagnosis: **payments**, confidence **high**. "OOMKilled because its memory limit (20Mi) is too low". Evidence: `OOMKilled (exit 137)` at 14:41:11, 2 restarts, limit = request = 20Mi. |
| 14:42:27.9 | Groq rate limit: the client retried after 17s |
| 14:42:46.3 | Fix proposal: `resources.limits.memory` 20Mi → 128Mi. The reviewer accepted it. |
| 14:42:51.1 | **PR #1 opened**, branch `fix/demopodcrashlooping-0a0529e`, +1/-1 in `apps/demo/payments.yaml` |
| 14:42:51.7 | Slack message posted with the diff and buttons, 32.8s after the alert |

The approval wasn't clicked that day. The payments pod kept crash-looping, and its restart count reached 38 by Nov 30.

### Agent restart (2026-11-30 11:35)
- The agent container restarted at 11:35:14 (restart count 1). Its first Socket Mode connection failed with a DNS error.
- The in-memory incident `0a0529e` was lost.
- From 11:45 to 14:42 the old alert opened **8 incident messages** under 7 IDs (`2c8cd20` was used twice):
  - `e13702e`, `2c8cd20`, `2c8cd20`, `57ce475`, `678884f`, `fa02f8a`, `01b2c76`, `4e59db5`.
  - Each of the first 7 got an "Resolved" reply while the pod was still crashing.

### Incident `4e59db5` and approval (2026-11-30)

| Time | Event | After merge |
|---|---|---|
| 14:41:51 | Alert first seen firing (Prometheus, 15s samples) | |
| 14:42:36 | Alert last seen firing | |
| 14:42:47.8 | Agent received the alert; incident `4e59db5` created | |
| 14:42:52.3 | Diagnosis: **payments**, **high**. Evidence: "restarts=38 with last termination OOMKilled(exit 137) at 14:41:06Z", limit = request = 20Mi. | |
| 14:42:54.5 | Fix proposal: limit 20Mi → 128Mi. **PR #1 was reused**, not newly opened. | |
| 14:42:55.5 | Slack message posted, 7.7s after the alert | |
| 14:46:08.1 | **Approval** by `U0CMB55AYRK` reached the agent | |
| 14:46:11 | **PR #1 squash-merged** as `e8eb605` (commit time); branch deleted | 0s |
| 14:46:13.6 | Slack "Merged" reply | 2.6s |
| 14:47:47.8 | Alertmanager "resolved" webhook received; **"Resolved" reply posted at 14:47:48.5** | 1m 36s |
| 14:48:26–27 | **Argo CD sync** of `e8eb605` | 2m 15s |
| 14:48:27 | New pod `payments-755b5f69d8-kzblr` created | 2m 16s |
| 14:48:33 | New pod Ready | **2m 22s** |
| 14:48:44.2 | "Recovered" reply posted | 2m 33s |

- **Time to recovery:** about **6m 42s**, from alert first seen firing (14:41:51) to the new pod Ready (14:48:33).
- At 15:00 the new pod had **0 restarts after 11.5 min** with the 128Mi limit, and no demo alerts were active.

**Load test after the fix** (`make load`, 5m, 2 checkouts/s):
- It ran from 14:51:39 to 14:56:42.
- **597 checkouts sent.** The last log lines show HTTP 201 in about 0.107s.
- The 5xx rate query returned 0 for orders and no series for api or payments.
- Peak payments memory (`max_over_time(container_memory_working_set_bytes[10m])`) was **31.55 MiB**, above the old 20Mi limit.

### Problems found and how they were fixed

| Problem | Fix |
|---|---|
| **A limit below the request makes the Deployment invalid**, so the scenario needed a request change too. | Scenario adjusted (`5ddf886`). The request was restored to 64Mi through GitOps in `cd831a3`. |
| **Argo CD kept retrying the invalid revision** and didn't pick up the next commit; it needed a manual terminate. | `retry.refresh: true` on the `demo` Application, with limit 5 and backoff 10s ×2 up to 2m (`959febc`). A limit already existed; `refresh` makes each retry use the latest commit. Verified in test 4. |
| **False "Resolved"**: it was posted 39s before Argo CD began the sync. `DemoPodCrashLooping` (more than 2 restarts in 10m) cleared during CrashLoopBackOff backoff while the pod still crashed. | Alert replaced by **`DemoPodUnhealthy`** (`6e8ddce`), which fires on any of: a bad waiting reason in 10m, last terminated OOMKilled with a restart in 30m, more than 2 restarts in 30m, or not ready for 5m. It has `promtool` tests. Replaying the Nov 30 data (11:36–15:30, expression only, without `for: 1m`) gave 3 firing stretches instead of the old 10. The agent now says "Resolved" only after the fix is deployed, the rollout is healthy, there are no restarts for 3 min, **and** the alerts are cleared. Otherwise it says "Alerts cleared without a fix; pod may still be unhealthy". |
| **8 incident messages for one problem; duplicate ID `2c8cd20`.** | An alert re-firing within 30 min for the same service and cause rejoins the incident. IDs are 8 random hex characters, checked for uniqueness. |
| **State lost on restart; PR #1 reused for a new incident.** | Incidents stored in SQLite on a 64Mi local-path PVC (`1870834`), with a startup reconcile against open KubeSentinel PRs. Verified in test 5. |
| **PR reuse trusted a text marker**, so the merged content could differ from the diff shown in Slack. | A PR is reused only if it's a `fix/*` branch in the same repo that changes only the proposed file, with exactly the reviewed content. The merge refuses a PR that isn't open. |
| **Stale buttons**: 7 old messages still had working buttons. | Buttons are removed when an incident closes or is superseded. Clicks on unknown or inactive incidents are refused ("Nothing was changed"). This is unit-tested, not tried live. **The cleanup of the 8 old messages failed:** every `chat.update` returned `message_not_found`. `chat.getPermalink` still found the 7 from Nov 30 but not `0a0529e`. The messages were probably deleted, but that isn't confirmed. |

## 4. Argo CD retry recovery (2026-11-30)

| Time | Event |
|---|---|
| 15:50:26 | Pushed `c3a1978`, deliberately invalid (limit 32Mi below the 64Mi request); refresh requested |
| 15:50:50 | Argo CD on retry 2 of the invalid commit |
| 15:50:53 | Pushed fix `9984f50` (limit back to 128Mi) |
| 15:51:31–32 | Argo CD history: `9984f50` deployed (started 15:50:27, deployed 15:51:31). Seen Succeeded at 15:51:32, **39s after the fix push**, with no refresh or terminate after the fix. |

The payments pod didn't change and had 0 restarts throughout.

## 5. Agent restart with a pending approval (2026-11-30)

- About 15:54:38: the agent pod was deleted on purpose while `42f8070b` was `awaiting_approval`.
- 15:54:38.3: the log shows `store: 1 incident(s) loaded, 1 active`.
- 15:54:40.2: `GET /pulls/2` returned 200, and Socket Mode reconnected at 15:54:40.3.
- 15:54:40.8: `reconcile: done, 1 active incident(s)`.
- **The later approval click (test 6) worked on the restored incident.**

## 6. v2 scenario 2: bad image tag on payments (2026-11-30)

**Before the test:** no demo alerts were active, all 3 demo rules were inactive, and the payments memory request was 64Mi. No load was running during this test.

| Time | Event | After merge |
|---|---|---|
| 15:51:47 | Pushed `d3af1ff`: payments image `:dev` → `:v9-broken` | |
| 15:51:48–49 | **Argo CD sync**; new pod `payments-5884575984-2k47g` stuck in ErrImagePull, then ImagePullBackOff. The old pod `payments-c4596677d-s8jn9` stayed 1/1 Ready. | |
| 15:52:20 | `DemoPodUnhealthy` pending | |
| 15:53:18 | `DemoPodUnhealthy` firing (`startsAt` 15:53:18.846) | |
| 15:54:02.6 | Webhook received (1 alert) | |
| 15:54:06.7 | **One incident `42f8070b`**: `payments` / `image_pull` | |
| 15:54:09.2 | Diagnosis: **payments**, confidence **high**. "references a non-existent image tag (kubesentinel-demo-payments:v9-broken), causing the pod to stay in ImagePullBackOff". Evidence notes `payments-c4596677d-s8jn9` running `:dev`. | |
| 15:54:11.5 | Fix proposal: `image` `kubesentinel-demo-payments:v9-broken` → `kubesentinel-demo-payments:dev` | |
| 15:54:16.4 | **New PR #2** opened, `fix/demopodunhealthy-42f8070b`, 1 file, +1/-1 | |
| 15:54:17.0 | Slack message posted (ts `1796054057.232829`), 14.4s after the webhook | |
| 15:56:59.7 | **Approval** by `U0CMB55AYRK` | |
| 15:57:00.2 | Slack message updated: `merging` | |
| 15:57:04.2 | **PR #2 squash-merged** as `1e91a16` (commit timestamp 15:57:02) | 0 |
| 15:57:05.1 | Slack "Merged" reply | |
| 15:57:05.8 | Fix branch deleted (HTTP 204) | |
| 15:59:51–52 | **Argo CD sync** of `1e91a16`; stuck pod deleted and ReplicaSet `payments-5884575984` scaled to 0. No manual refresh. | 2m 48s |
| 15:59:56.0 | Agent: live value `:dev` deployed, rollout healthy (1/1); "Rollout healthy" reply | 2m 52s |
| about 16:00:45 | Alert stopped firing in Prometheus (last firing sample 16:00:40, 10s step) | about 3m 40s |
| 16:02:57.5 | Agent: no restarts for 3 min | 5m 53s |
| 16:04:02.6 | Alertmanager "resolved" webhook received (delayed by `group_interval` 5m) | 6m 58s |
| **16:04:07.7** | **Incident resolved**; "Resolved" reply posted at 16:04:08.5 | **7m 03s** |

**Results:**
- **One incident only:** SQLite held one row, `42f8070b`, with 0 re-fires. The final state was `resolved` and the status `merged`.
- **New PR:** PR #2 was opened by this incident.
- **Honest "Resolved":** it came after both conditions. The stability window ended at 16:02:57 and the alerts were reported cleared at 16:04:02.
- **Final state:**
  - Argo CD `demo` Synced and Healthy at `1e91a16`.
  - Payments 1/1 Ready on `:dev` with 0 restarts.
  - Resources: requests 50m CPU and 64Mi, limits 200m CPU and 128Mi.
- **Slack:** the incident message rendered with **no buttons** after resolution (checked by rendering the stored incident with the deployed code). Slack accepted every update.

**Time to recovery:**
- The agent reports "First alert → healthy" as **6m 37s** (15:53:18 → 15:59:56).
- That measures the failed rollout. The old payments pod stayed Ready and never restarted in any check, so no outage was observed.
- No load ran during this test, so no request success or error numbers exist for it.

**Note:** Kubernetes rolled back to the existing ReplicaSet `c4596677d`. No new payments pod was created; `payments-c4596677d-s8jn9` (started 15:47:49) kept running.

**Problems found:**

| Problem | Status |
|---|---|
| "Resolved" waits about 3m 20s after the alert actually clears, because of Alertmanager's `group_interval`. | Not changed. It delays the message only, not the fix. |
| The old Slack messages couldn't be marked superseded (`message_not_found`). | Open. Needs a manual check in Slack. |

---

## Other checks

| Check | Result |
|---|---|
| Agent unit tests (Python 3.12 container) | v1: 14 passed (2026-11-27). v2: 74 passed (2026-11-28). After the v2 fixes: **104 passed** (rerun 2026-11-30). |
| `promtool test rules` (`kubesentinel-gitops/tests/run.sh`, promtool v3.16.0) | 3 rules found, `demo-alerts.test.yaml` SUCCESS |
| Agent RBAC | Read-only in `demo`: get/list/watch on pods, pods/log, events, deployments and replicasets. `kubectl auth can-i` confirmed no Secrets and no write verbs. |
| Agent memory | 108Mi under load (v1, 2026-11-27); 84Mi idle (v2, 2026-11-28) |

## Actions taken outside Git during testing
- 2026-11-28: ended a stuck Argo CD sync by patching the `demo` Application status.
- 2026-11-30: deleted the agent pod once to test restarts.
- Requested Argo CD refreshes (annotations) after test pushes, except after the fix commit in test 4.
- Ran read-only checks inside the agent pod: SQLite and Slack `chat.getPermalink`.
- Ran a one-off GitOps Job for the Slack cleanup, which failed, then removed it from Git.
