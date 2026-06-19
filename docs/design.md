# Deep Research Multi-Agent System — Design Document

This document covers the key design decisions for a production-grade multi-agent deep research system. The focus is the **infrastructure and DevOps layer**: high availability, failure detection, leader election, K8s orchestration, observability, and operational correctness. Agent intelligence is intentionally minimal — the goal is to demonstrate how a system like this is built and operated, not how well it reasons.

---

## 1. Framework Selection

### LangGraph vs CrewAI

| | LangGraph | CrewAI |
|---|---|---|
| **State** | Stateful with checkpointing — leader can resume from last checkpoint after a crash | Has state but it is not checkpointed or resumable across process restarts |
| **Graph model** | Explicit DAG with typed nodes and edges | Role-based agent definition — easier ramp-up |
| **Monitoring** | Optional LangSmith integration (not enabled in demo) | Built-in crew event hooks |
| **Dynamic agents** | Multiple graphs, one per sub-agent — count determined at runtime | Single graph — node count must be declared upfront |

**Decision: LangGraph.**

Detecting whether a task is stuck mid-execution is a core requirement. LangGraph's checkpointing makes leader failover possible without losing in-progress work. The ability to run a separate graph per sub-agent — with count determined at runtime — is essential for dynamic parallelism.

**Tradeoff:** The stateful graph model is heavier than a simple task queue. It adds a Postgres dependency for the checkpointer and a steeper learning curve. The benefit is that the leader resumes exactly where it left off after a crash, rather than restarting the entire pipeline.

---

## 2. Database for the Result Store

**When a shared result store is NOT needed:**
- Sub-agents finish fast enough to keep a short-lived connection with the leader.
- Results fit in graph state.
- No need to query results across runs.
- Restarting the entire task on leader crash is acceptable.

None of these apply to deep research: tasks run for minutes, results are large, cross-run queries matter, and restart-from-scratch wastes significant token budget.

### NoSQL vs SQL

**NoSQL** — A simple `taskId → result` mapping works for a basic key-value lookup but falls short when multiple keys are needed (`task_id`, `parent_task_id`, `thread_id`) and cross-entity joins are required. NoSQL supports multiple keys via global secondary indexes but cannot join across entities.

**Postgres** — Supports relational joins across `agent_runs` and `agent_results`; supports JSONB for flexible result payloads without sacrificing query capability; and LangGraph already uses Postgres for its checkpointer, so the same connection pool and schema tooling can be reused.

**Decision: Postgres.**

**Tradeoff:** Postgres adds a managed service (Cloud SQL) with operational overhead — backups, patching, connection pooling config. The benefit: a single database handles both the LangGraph checkpoint store and the result store, which simplifies the data layer and avoids synchronisation between two stores.

**JSONB vs JSON:** JSONB stores data in decomposed binary format — faster reads and index-capable (e.g., query all results where a specific payload field matches). The tradeoff is a slight write overhead from parsing on insert, which is acceptable given write volume is low (one row per sub-agent completion).

---

## 3. Cloud Deployment

**Why cloud deployment:**
- Closer to real production conditions.
- Pod count is not capped by laptop hardware.
- Database replication and backup are handled by the cloud provider.

**Why not:**
- Slower development iteration.
- Adds network dependency.
- More complex initial setup.

**Decision: cloud deployment** — this is an infrastructure track interview.

### GKE vs EKS

| | GKE | EKS |
|---|---|---|
| **Ecosystem** | Cloud SQL, Artifact Registry, GMP | Bedrock, DynamoDB, Aurora/RDS |
| **Networking** | Simpler VPC setup | More manual networking |
| **Cost** | Predictable; more developer credits | I/O charged separately; connection pooling has extra charges |
| **Setup** | Slightly easier for Kubernetes-first workloads | Mature but more opinionated |

**Decision: GCP GKE.**

**Tradeoff:** AWS has a stronger ML ecosystem (Bedrock, SageMaker) that would matter if the system used locally-hosted models. Since this demo calls the Anthropic external API, GKE's simpler setup and pricing model wins.

---

## 4. Orchestration

**Goal:** high availability, minimise completed task re-runs due to service interruptions, leave traces for debuggability.

### Pipeline

```
A topic
  → Leader LLM call: decompose into specific sub-topics of roughly equal complexity
  → Each sub-agent: generate specific search queries
  → Search queries: find concrete sources
  → Sources: LLM extracts structured findings
  → Findings: leader synthesises into a concrete report
Concrete output
```

### Kubernetes

K8s is well-suited for stateless sub-agents:
- Isolated execution — failures don't cascade.
- Automatically maintains the declared live replica count.
- Easy horizontal scale-up.
- Supports rolling updates.

**K8s Jobs vs Deployments for sub-agents:**

Sub-agents use K8s **Jobs** (`backoffLimit: 0`, `restartPolicy: Never`), not Deployments.

| | Jobs | Deployments |
|---|---|---|
| **Lifecycle** | Run once, exit — K8s does not restart | Always-running replica set |
| **Hard deadline** | `activeDeadlineSeconds` — K8s kills the pod if it exceeds the deadline | No built-in wall-clock timeout |
| **Failure isolation** | One Job per task — a crash affects only that task | Pod restarts can interleave state |
| **Resource use** | Pods terminate when done — no idle overhead | Pods always consume resources |

Jobs are the right abstraction here: each sub-agent has a single bounded task, must not be auto-restarted (the leader decides retry logic), and needs a hard wall-clock deadline.

**Critical configurations:**
- Replicas in different nodes/zones.
- Liveness probe on the leader pod so K8s auto-restarts stuck pods.
- Lease configuration for leader election between leader replicas.
- `activeDeadlineSeconds` on sub-agent Jobs, set at spawn time from `SUB_AGENT_TIMEOUT_SECONDS` — no drift between the DB timeout and the K8s hard kill.
- Resource requests and limits per container.

### Assembly

| Component | Count | Lifetime |
|---|---|---|
| Leader | 1 active + 1 standby | Long-running |
| Sub-agent | 3 typical, up to `MAX_SUB_AGENTS_PER_RUN` | Short-lived, bounded by `activeDeadlineSeconds` |

---

## 5. Leader Agent

The leader manages the overall workflow:

- **Distributes tasks:** Whenever there is a task, the leader spins up a stateless sub-agent K8s Job and assigns it.
- **Why stateless sub-agents?** Sub-agents call an external LLM API and carry no local model state — there is nothing to preserve between tasks. **Tradeoff:** Stateful sub-agents could run locally-loaded specialised models, but would require 30–90 s warm-up time per pod and pre-declared replica counts, defeating the goal of dynamic on-demand parallelism.
- **Concurrency cap:** `MAX_PARALLEL_SUB_AGENTS` limits how many sub-agent Jobs run simultaneously to avoid cluster resource exhaustion. `MAX_SUB_AGENTS_PER_RUN` is a per-run ceiling that prevents runaway retry loops from spawning unboundedly.
- **Tracks task state** in the `agent_runs` table.
- **Routes work on failure:** The leader detects failures and spawns fresh sub-agents.
  - Waiting for task timeout (5 min) is too slow for detecting dead pods. The leader makes a K8s API call every 5 seconds to check sub-agent pod status — if a pod is found dead, retry logic triggers immediately without waiting for `timeout_at`. **Tradeoff:** polling the K8s API every 5 s adds minor API load; the benefit is dramatically faster failure recovery versus a 5-minute timeout.
  - If a sub-agent pod is alive but its task is stuck, the leader waits for `timeout_at` to expire before scheduling a retry.
- **Retry logic:** Marks the failed run in the result store and spawns a fresh sub-agent with the same `thread_id` so it resumes from its last LangGraph checkpoint. After `MAX_RETRIES`, the task is decomposed into smaller sub-topics and retried with new sub-agents. **Tradeoff:** reusing `thread_id` for checkpoint resume saves re-doing completed steps (web search, reasoning) but requires the checkpointer store to be durable — another reason Postgres is the right backing store.
- **Polls results** from the result store until all sub-agents reach a terminal state.
- **Synthesises** the final report from all collected results.
- **Cancellation:** `POST /cancel/{run_id}` atomically marks the leader row and all running sub-agent rows as `cancelled` in a single DB call, then deletes the corresponding K8s Jobs. The leader's `wait_for_results` loop detects the cancelled status and exits without retrying. The `synthesize` node checks status at entry and skips the LLM call if cancelled. A final guard in `_run_research_graph` prevents `complete_run_with_result` from writing a stale completion after graph execution returns.

### Leader Failover

Two leader pods are always alive. K8s lease-based leader election determines which one is active.

**Failover sequence:**
1. Pod 1 holds the lease — current leader. Pod 2 is standby.
2. Pod 1 gets stuck; lease expires after not being renewed.
3. Pod 2 acquires the lease and becomes the active leader.
4. Pod 2 resumes from the last LangGraph checkpoint via `thread_id`, restoring leader state (`query`, `sub_topics`, `spawned_run_ids`).
5. Pod 2 reconciles with the result store to collect results written by sub-agents while leadership was transferring.
6. Pod 2 continues the `wait_for_results` loop with an accurate picture of what is done and what is still running.

Sub-agents continue running unaffected through failover. Results already written to the store are preserved.

| | |
|---|---|
| **Cost** | One idle standby pod at all times (~$15–25/month for a small GKE node) |
| **Benefit** | ~30–45 s failover vs cold-start restart (~2–3 min); sub-agents keep running unaffected; no wasted token spend from mid-task abandonment |

**Tradeoff:** Active/standby doubles leader pod count. An alternative is single-pod with K8s auto-restart, but K8s restarts take 2–3 min and lose the in-flight task unless checkpointing is perfect. The standby pays a fixed resource cost for a much faster and more reliable failover.

---

## 6. Sub-agent

Each sub-agent handles a single assigned task:

1. On startup: writes `running` status to `agent_runs`.
2. Calls LLM API to run the task (web search → reasoning → summarize).
3. Parses and writes the result to `agent_results`; updates status to `completed` or `failed` — atomically in a single transaction.
4. Exits cleanly. If the process gets stuck, K8s terminates it after `activeDeadlineSeconds`.

---

## 7. Task Failure Analysis

The leader needs to know the failure reason to decide whether to retry or decompose a task. Failure data also enables offline analysis: which domains are most complex, which tasks consume the most tokens.

Failure fields are stored in `agent_runs` (not a separate table) so the leader can query failure history for a task without a join. **Tradeoff:** denormalising failure data into `agent_runs` simplifies the leader's retry query but means failure history grows with the run table. In production, a separate failure history table with its own retention policy may be cleaner.

| `failure_reason` | Set By | Leader Action | Implemented |
|---|---|---|---|
| `rate_limit` | Sub-agent | Retry with exponential backoff | No |
| `llm_timeout` | Sub-agent | Retry or decompose based on `failed_at_step` and retry count | No |
| `service_down` | Sub-agent | Circuit breaker — stop spawning new sub-agents when failures exceed threshold in rolling window | Yes |
| `sub_agent_timeout` | Leader | Retry using same `thread_id` for checkpoint resume; decompose after max retries | Yes |
| `unknown` | Leader | Retry once then decompose | No |

> **Note:** User cancellation sets `status='cancelled'` without populating `failure_reason` — a cancelled run is intentional, not a failure, and must not trigger retry logic.

---

## 8. Gap Analysis *(not implemented in demo)*

If sub-agent results have incomplete coverage or low confidence, the leader can spawn a second round of sub-agents to fill the gaps. The schema supports this via `result_type` and `confidence` fields in `agent_results`. A `research_round` field could track which wave each sub-agent belongs to (1 = first pass, 2 = gap fill). A `max_research_rounds` config prevents infinite loops. The system stops when gap analysis finds no significant gaps or the round limit is reached.

**Tradeoff:** Gap analysis increases result quality but multiplies token spend and completion time. A confidence threshold config (`gap_confidence_threshold`) lets operators tune the cost/quality balance per use case.

---

## 9. Data Models

### Table 1: `agent_runs`

Tracks every agent invocation — leader and sub-agents. One row per execution. Each retry creates a new row with a new `run_id`.

| Column | Type | Constraint | Set By | Description |
|---|---|---|---|---|
| `run_id` | UUID | PRIMARY KEY | Auto | Unique identity of this execution. New `run_id` per retry — retries are new rows, not updates. |
| `task_id` | UUID | NOT NULL | Leader | Stable business identity — generated once when a task is first created. Same across all retries of the same task. New `task_id` for decomposed sub-tasks since they are genuinely new tasks. Use to query full failure history across retries. |
| `thread_id` | TEXT | NOT NULL | Leader | LangGraph `thread_id`. Links to the checkpointer for full execution trace. Each sub-agent graph gets its own `thread_id`; retries reuse the same `thread_id` for checkpoint resume. |
| `parent_run_id` | UUID | FK → `agent_runs` | Leader | NULL for leader. Set to the leader's `run_id` when spawning sub-agents. Used to query all sub-agents for one leader run. |
| `agent_role` | TEXT | CHECK IN ('leader','sub_agent') | Leader | Role of this execution. All sub-agents are identical — no specialisation needed since an external LLM handles intelligence. |
| `task_description` | TEXT | NOT NULL | Leader | Research topic assigned to this sub-agent. Used by leader to decompose failing tasks via LLM call. |
| `timeout_at` | TIMESTAMPTZ | — | Leader | Hard deadline set at spawn. Leader polls `WHERE status='running' AND timeout_at < now()` to detect timed-out pods. |
| `started_at` | TIMESTAMPTZ | NOT NULL | Auto | Set automatically on insert. |
| `pod_name` | TEXT | — | Sub-agent | K8s pod name written on startup via `POD_NAME` env var (K8s downward API). Used to cross-reference K8s logs. NULL when running locally. |
| `status` | TEXT | CHECK IN ('running','completed','failed','cancelled') | Sub-agent / Leader | Sub-agent updates to `completed` on success or `failed` on self-caught error. Leader backfills `failed` for K8s-killed pods. `cancelled` is set atomically across the leader row and all running sub-agent rows when the user cancels via `POST /cancel/{run_id}`. |
| `completed_at` | TIMESTAMPTZ | — | Sub-agent / Leader | Set on completion. Leader backfills `now()` for K8s-killed pods. |
| `failure_reason` | TEXT | CHECK IN (see §7) | Sub-agent / Leader | Sub-agent sets for self-caught failures. Leader backfills for K8s-killed pods. Not set for `cancelled` runs. |
| `failed_at_step` | TEXT | — | Sub-agent / Leader | Step executing at failure: `web_search`, `llm_reasoning`, `summarize`, `write_result`. |
| `error_message` | TEXT | — | Sub-agent / Leader | Raw exception text for debugging. |

Both leader and sub-agent write to `agent_runs`. Postgres ensures concurrent writes are safe. Status updates and result inserts are wrapped in a single transaction — both succeed or both fail.

### Table 2: `agent_results`

Stores final output from successfully completed sub-agents. Written once on success. Read by the leader for synthesis. Immutable after insert — retries produce new rows under a new `run_id`.

| Column | Type | Constraint | Set By | Description |
|---|---|---|---|---|
| `result_id` | UUID | PRIMARY KEY | Auto | Generated on insert. |
| `run_id` | UUID | FK → `agent_runs` | Sub-agent | Links result back to the specific execution that produced it. |
| `thread_id` | TEXT | NOT NULL | Sub-agent | Denormalised — avoids join to `agent_runs` for thread-based queries. Cross-reference with LangGraph checkpointer. |
| `checkpoint_id` | TEXT | — | Sub-agent | LangGraph `checkpoint_id` at the moment of writing. Use to retrieve the exact graph state that produced this result. |
| `result_type` | TEXT | NOT NULL | Sub-agent | Type of output: `research`, `analysis`, `summary`, `gap_analysis`. |
| `payload` | JSONB | NOT NULL | Sub-agent | Structured result content. |
| `token_count` | INTEGER | — | Sub-agent | Total tokens consumed. Used for cost tracking: `SUM(token_count) GROUP BY parent_run_id`. |
| `model_used` | TEXT | — | Sub-agent | Model name e.g. `claude-sonnet-4-6`. Useful if different models are used for different task types. |
| `created_at` | TIMESTAMPTZ | NOT NULL | Auto | Set automatically on insert. |
| `confidence` | TEXT | CHECK IN ('high','medium','low') | Sub-agent | Sub-agent's self-assessed confidence based on source quality, consistency, and coverage. Leader uses this to determine if gap analysis is needed. |

---

## 10. Operability

### Prometheus Metrics

`GET /metrics` on the active leader pod emits six metrics scraped by Google Managed Prometheus every 30 s. Only the active leader emits metrics — the standby returns an empty response to avoid double-counting from the shared DB.

**Windowed gauges vs counters:** All metrics are gauges over the scrape window (how many events occurred in the last 30 s) rather than monotonically-increasing counters. **Tradeoff:** windowed gauges reset on pod restart and cannot be summed naively over long periods — use `sum_over_time()` in Cloud Monitoring to aggregate. The benefit is that setting the window equal to the scrape interval (both 30 s) means each event appears in exactly one scrape, making per-scrape values directly interpretable without rate functions.

| Metric | Labels | Description |
|---|---|---|
| `research_leader_runs` | `status=started\|completed\|failed` | Leader runs initiated / completed / failed in the last scrape window |
| `research_sub_agent_runs` | `status=started\|completed\|failed` | Sub-agent runs per scrape window |
| `research_circuit_breaker_open` | — | 1 if circuit breaker is open, 0 if closed |
| `research_service_down_recent` | — | `service_down` failures in the circuit breaker window |
| `research_tokens_consumed` | — | LLM tokens consumed per scrape window |
| `research_sub_agent_retries` | — | Retry attempts per scrape window |

### Admin Endpoints

- `GET /admin/status` — current pod role (active/standby) and circuit breaker state in real time.
- `GET /admin/runs` — recent leader runs with per-run sub-agent status breakdown (completed/failed/running/cancelled).
- `POST /cancel/{run_id}` — cancel a running job; atomically marks leader and all sub-agent rows as `cancelled`, then deletes sub-agent K8s Jobs.

### Developer Tooling

**`tools/research.py`** — CLI commands:
- `submit` — send a query, returns `run_id`.
- `status` — progress bar and colour-coded per-agent list.
- `logs` — stream logs from the leader pod and individual sub-agent jobs via `kubectl`.
- `cancel` — graceful cancellation via `POST /cancel/{run_id}`; stops the leader and shuts down all running sub-agents.
- `circuit` — inspect circuit breaker state.

**`tools/timeline.py`** — given a `run_id`, renders a chronological table showing each sub-agent's spawn offset from leader start, duration, confidence rating, failure reason and step, retry grouping, and a summary footer with total token usage and min/mean/max agent duration.

**`deploy.sh`** — builds and pushes Docker images for the leader and sub-agent to Artifact Registry and performs a rolling restart of the leader deployment. Accepts an optional argument to target an individual component.

---

## 11. Security

Two prompt injection surfaces exist in this system:

1. **Direct injection** — user-supplied queries flow into LLM prompts across the leader (decompose, synthesize) and sub-agent (reasoning, summarize) pipeline. A malicious query could attempt to override agent instructions.

2. **Indirect injection** — web search results are fetched from arbitrary external pages. A crafted webpage could embed instructions designed to redirect the LLM.

**Mitigations:** All LLM calls include a system prompt declaring trust boundaries. Untrusted content is delimited with XML tags so the model treats it as data rather than instructions:
- `<user_input>` — user-supplied query text.
- `<search_result>` — web-fetched content.

Applied at all five LLM call sites: `leader/nodes.py` (decompose, decompose_task, synthesize), `sub_agent/nodes.py` (reasoning, summarize), and `shared/search.py`.

**Not implemented in demo:** input length limits on `task_description`, authentication on `POST /research`, rate limiting. These are standard production hardening steps.

---

## 12. Notes

- **`max_tokens` cap at 3 000** — long synthesis reports hit the token cap and were cut off mid-sentence. Left intentionally low to limit token spend during the demo.
- **`activeDeadlineSeconds` alignment** — the K8s Job deadline is set at spawn time from `SUB_AGENT_TIMEOUT_SECONDS`, not from a fixed value in the Job template. This ensures the DB `timeout_at` and the K8s hard kill use exactly the same timeout — no drift between the two.
- **`rate_limit` and `llm_timeout` retry** — exponential backoff and step-aware decomposition are designed but not fully implemented. `failure_reason` values are stored for future use.
- **Gap analysis** — not implemented in the demo. The schema (`result_type`, `confidence`) is ready to support it.
