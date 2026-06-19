# Deep Research Multi-Agent System

A multi-agent deep research system using LangGraph, Postgres, and GKE.

## Documentation

| Document | Description |
|---|---|
| [Design Document](docs/design.md) | Framework selection, DB design, orchestration, data models, operability, security |
| [Presentation Slides](deep_research_slides.pptx) | Visual deck covering architecture, trade-offs, and key design decisions |
| [Demo Video](https://drive.google.com/file/d/1fIOoWyvjgDABp8aba28AjahmRVt-VdAi/view?usp=drive_link) | End-to-end walkthrough of the running system |

> **Scope** — This project is deliberately focused on the **infrastructure and DevOps layer**: high availability, failure detection, leader election, K8s orchestration, observability, and operational correctness. The agent intelligence (prompt quality, research depth, result accuracy) is intentionally kept minimal — the goal is to demonstrate how a production-grade agentic system is *operated*, not how it *reasons*.

## Architecture

```
Leader (LangGraph graph)
  ├── decompose_query  → breaks query into sub-topics via LLM
  ├── spawn_sub_agents → creates one K8s Job per sub-topic
  ├── wait_for_results → polls result store, handles timeouts/retries
  └── synthesize       → combines all results into final report

Sub-agent (LangGraph graph, one per sub-topic)
  ├── web_search       → searches with Anthropic web search tool
  ├── llm_reasoning    → analyzes sources
  ├── summarize        → produces structured summary + confidence rating
  └── write_result     → atomically writes to agent_results + marks completed
```

## Data Models

### agent_runs
Tracks every agent invocation. One row per execution — retries create new rows.

### agent_results
Final output from completed sub-agents. Immutable after insert.

See `db/schema.sql` for full schema.

## APIs

- `POST /research` — submit a query, returns `run_id` immediately
- `GET /status/{run_id}` — poll for progress and final report
- `POST /cancel/{run_id}` — cancel a running job; marks it `cancelled` and deletes sub-agent K8s Jobs
- `GET /admin/status` — pod role (active/standby) and circuit breaker state
- `GET /admin/runs` — recent leader runs with per-run sub-agent counts
- `GET /timeline/{run_id}` — per-sub-agent timing, retry grouping, token stats
- `GET /metrics` — Prometheus metrics (scraped by Google Managed Prometheus)
- `GET /health`, `GET /ready` — K8s liveness/readiness probes

## GKE Deployment

```bash
kubectl create namespace research
kubectl apply -f k8s/secrets.yaml
kubectl apply -f k8s/leader-deployment.yaml
kubectl get pods -n research
kubectl logs -l app=leader-agent -n research
```

Sub-agent Jobs are created dynamically by the leader — no separate deployment needed.

## Developer Tools

**research.py** — CLI for interacting with the system:

```bash
python tools/research.py submit "your query"
python tools/research.py status <run_id>
python tools/research.py logs <run_id>
python tools/research.py cancel <run_id>
python tools/research.py circuit
```

**timeline.py** — renders a chronological table for a run showing spawn offsets, durations, confidence ratings, retry grouping, and token usage:

```bash
python tools/timeline.py <run_id>
```

**deploy.sh** — builds and pushes Docker images to Artifact Registry and performs a rolling restart:

```bash
./deploy.sh            # build and deploy both leader and sub-agent
./deploy.sh leader     # target individual component
```

Set `LEADER_URL` to override the default leader address:

```bash
export LEADER_URL=http://<external-ip>:8080
```

## Key Design Decisions

- **LangGraph** over CrewAI: checkpointing enables resume after failure; detecting stuck tasks mid-execution is core to this design
- **Separate graph per sub-agent**: sub-agent count is dynamic and not known upfront — a single graph would require pre-declaring all nodes; separate graphs give true parallelism and isolated failures
- **Postgres**: JSONB support, joins across agent_runs/agent_results, same instance as LangGraph checkpointer
- **Stateless sub-agents**: external LLM API removes need for specialization; enables instant scale-up without warm-up time
- **Leader standby**: K8s lease election, ~30–45s failover vs cold start; sub-agents keep running unaffected during transition
- **Atomic transactions**: status update + result insert always succeed or fail together
- **K8s Jobs for sub-agents**: isolated, hard deadline via `activeDeadlineSeconds` (derived from `SUB_AGENT_TIMEOUT_SECONDS` at spawn time — no drift between the two)

## Failure Handling

| Failure | Detection | Response |
|---|---|---|
| K8s pod dead | Leader polls K8s API every 5 s | Immediate retry — no waiting for timeout_at |
| Sub-agent timeout | Leader polls `timeout_at` in DB | Retry with same `thread_id` (checkpoint resume) |
| Repeated timeout | `attempt count ≥ MAX_RETRIES` | Decompose task into smaller sub-topics |
| Rate limit | Sub-agent self-reports | Retry with exponential backoff |
| Service down | Sub-agent self-reports | Circuit breaker — pause spawning new agents |
| Leader crash | K8s liveness probe + lease expiry | Standby acquires lease, reconciles result store, resumes |
| User cancellation | `POST /cancel/{run_id}` | Marks run `cancelled`, deletes sub-agent Jobs; wait loop exits without retrying |

## Observability

Six Prometheus metrics emitted at `GET /metrics` and forwarded to Google Managed Prometheus via the `PodMonitoring` resource in `k8s/monitoring.yaml`. All metrics are gauges over the scrape window (default 30 s); use `sum_over_time()` in Cloud Monitoring to aggregate longer-range totals. Only the active leader pod emits metrics — the standby returns an empty response to avoid double-counting from the shared DB.

| Metric | Labels | Description |
|---|---|---|
| `research_leader_runs` | `status=started\|completed\|failed` | Leader runs per scrape window |
| `research_sub_agent_runs` | `status=started\|completed\|failed` | Sub-agent runs per scrape window |
| `research_circuit_breaker_open` | — | 1 if circuit breaker is open, 0 if closed |
| `research_service_down_recent` | — | `service_down` failures in the circuit breaker window |
| `research_tokens_consumed` | — | LLM tokens consumed per scrape window |
| `research_sub_agent_retries` | — | Sub-agent retry attempts per scrape window |

## Security

Two prompt injection surfaces are mitigated:

1. **Direct injection** — user-supplied queries flow into LLM prompts across leader (decompose, synthesize) and sub-agent (reasoning, summarize) nodes.
2. **Indirect injection** — web search results are fetched from arbitrary external pages; a crafted page could embed instructions to redirect the LLM.

All LLM calls include a system prompt declaring trust boundaries. Untrusted content is delimited with XML tags:
- `<user_input>` — user-supplied query text
- `<search_result>` — web-fetched content

Applied at all five LLM call sites: `leader/nodes.py` (decompose, decompose_task, synthesize), `sub_agent/nodes.py` (reasoning, summarize), and `shared/search.py`.

## Notes

- `max_tokens` is set conservatively (3 000 for synthesis) to limit token spend during the demo; long reports may be truncated.
- `rate_limit` and `llm_timeout` retry logic is designed and the failure reasons are stored, but full exponential backoff and step-aware decomposition are not implemented in the demo.
- Gap analysis (spawning a second round of sub-agents to fill coverage gaps) is not implemented but the schema supports it via `result_type` and `confidence` fields.
