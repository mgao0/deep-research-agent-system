# Deep Research Multi-Agent System

A multi-agent deep research system using LangGraph, Postgres, and GKE.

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

## Key Design Decisions

- **LangGraph** over CrewAI: checkpointing enables resume after failure
- **Separate graph per sub-agent**: dynamic count, true parallelism, isolated failures
- **Postgres**: JSONB support, joins across agent_runs/agent_results, same instance as LangGraph checkpointer
- **Stateless sub-agents**: external LLM API removes need for specialization
- **Leader standby**: K8s lease election, ~15-30s failover vs ~90s cold start
- **Atomic transactions**: status update + result insert always succeed or fail together

## Failure Handling

| Failure | Detection | Response |
|---|---|---|
| Sub-agent timeout | Leader polls timeout_at | Retry with same thread_id (checkpoint resume) |
| Repeated timeout | attempt count ≥ MAX_RETRIES | Decompose task into smaller sub-topics |
| Rate limit | Sub-agent self-reports | Retry with exponential backoff |
| Service down | Sub-agent self-reports | Circuit breaker — pause spawning |
| Leader crash | K8s liveness probe + lease expiry | Standby acquires lease, reconciles result store, resumes |
| K8s killed pod | timeout_at polling | Leader backfills failure_reason from K8s Job status |
