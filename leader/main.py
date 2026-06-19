"""
Leader entry point.
- Runs leader election via K8s lease
- Active leader: runs LangGraph research workflow
- Standby leader: watches lease, takes over on failover
- Exposes /health and /ready endpoints for K8s liveness/readiness probes
"""

import os
import asyncio
import uuid

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from prometheus_client import CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
from prometheus_client.core import GaugeMetricFamily
from fastapi.responses import Response

import json

import uvicorn

from shared.db import (
    get_pool, close_pool, insert_run, now,
    get_admin_runs, get_run_timeline_data, get_prometheus_metrics,
    get_sub_agent_runs, get_interrupted_leader_runs,
    complete_run_with_result, fail_run, cancel_run,
)
from shared.models import (
    AgentRole, Confidence, ResultType, RunStatus,
    METRICS_SCRAPE_WINDOW_SECONDS,
)
from leader.graph import build_graph
from leader.nodes import initial_leader_state, LeaderState, circuit_is_open
from leader.failover import (
    watch_for_lease, renew_lease_loop, reconcile_after_failover, patch_pod_role,
    release_lease,
)


POD_NAME = os.environ.get("POD_NAME", f"leader-local-{uuid.uuid4().hex[:6]}")

# global state for health check
_is_ready = False
_is_active_leader = False


# ── FastAPI app ────────────────────────────────────────────────────────────────

_election_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _is_ready
    await get_pool()
    _is_ready = True
    yield
    # Cancel the election loop first so it cannot re-acquire the lease
    # after we release it (the background task would otherwise grab the
    # newly-cleared lease before the process exits).
    if _election_task is not None:
        _election_task.cancel()
        try:
            await _election_task
        except asyncio.CancelledError:
            pass
    if _is_active_leader:
        await patch_pod_role(POD_NAME, "standby")
        await release_lease(POD_NAME)
    await close_pool()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def liveness():
    """
    K8s liveness probe.
    Returns 200 while process is alive and not stuck.
    If this endpoint stops responding, K8s will restart the pod.
    """
    return {"status": "alive", "pod": POD_NAME}


@app.get("/ready")
async def readiness():
    """
    K8s readiness probe.
    Returns 200 only when DB is connected and pod is ready.
    K8s removes pod from service if this returns non-200.
    """
    if not _is_ready:
        raise HTTPException(status_code=503, detail="not ready")
    try:
        pool = await get_pool()
        await pool.fetchval("SELECT 1")
        return {"status": "ready", "pod": POD_NAME, "active": _is_active_leader}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


# ── Research API ───────────────────────────────────────────────────────────────

class ResearchRequest(BaseModel):
    query: str


class ResearchSubmitResponse(BaseModel):
    run_id: str
    query: str
    message: str


async def _run_research_graph(leader_run_id: str, thread_id: str, query: str) -> None:
    """Background task — runs or resumes the research graph and writes synthesis to DB."""
    from shared.models import FailureReason
    try:
        graph = await build_graph()
        config = {"configurable": {"thread_id": thread_id}}

        existing = await graph.aget_state(config)
        if existing and existing.values:
            print(f"[Leader] Resuming run {leader_run_id} from checkpoint (next={existing.next})")
            result = await graph.ainvoke(None, config=config)
        else:
            result = await graph.ainvoke(
                initial_leader_state(query, leader_run_id),
                config=config,
            )
        pool = await get_pool()
        current_status = await pool.fetchval(
            "SELECT status FROM agent_runs WHERE run_id = $1", leader_run_id
        )
        if current_status == RunStatus.CANCELLED:
            print(f"[Leader] Run {leader_run_id[:8]} cancelled — skipping completion")
            return
        final_report = result.get("final_report") or "No report generated"
        await complete_run_with_result(
            run_id=leader_run_id,
            thread_id=thread_id,
            payload={"report": final_report, "query": query},
            result_type=ResultType.SYNTHESIS,
            confidence=Confidence.HIGH,
        )
    except Exception as e:
        print(f"[Leader] Research graph failed: {e}")
        await fail_run(leader_run_id, FailureReason.UNKNOWN, error_message=str(e))


@app.post("/research", response_model=ResearchSubmitResponse)
async def run_research(request: ResearchRequest):
    """
    Submit a research query. Returns immediately with a run_id.
    Poll GET /status/{run_id} for progress and the final report.
    Only the active leader (lease holder) processes requests.
    """
    if not _is_active_leader:
        raise HTTPException(status_code=503, detail="not the active leader")

    leader_run_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())

    await insert_run(
        run_id=leader_run_id,
        task_id=str(uuid.uuid4()),
        thread_id=thread_id,
        agent_role=AgentRole.LEADER,
        task_description=request.query,
    )

    asyncio.create_task(_run_research_graph(leader_run_id, thread_id, request.query))

    return ResearchSubmitResponse(
        run_id=leader_run_id,
        query=request.query,
        message=f"Research started. Poll /status/{leader_run_id} for progress and results.",
    )


@app.get("/status/{leader_run_id}")
async def get_status(leader_run_id: str):
    """
    Get current status of a research run.
    Returns final_report once synthesis is complete.
    """
    pool = await get_pool()

    leader_row = await pool.fetchrow(
        "SELECT status FROM agent_runs WHERE run_id = $1",
        leader_run_id,
    )

    runs = await get_sub_agent_runs(leader_run_id)
    total = len(runs)
    completed = sum(1 for r in runs if r["status"] == RunStatus.COMPLETED)
    failed = sum(1 for r in runs if r["status"] == RunStatus.FAILED)
    running = sum(1 for r in runs if r["status"] == RunStatus.RUNNING)

    # fetch final report if synthesis is done
    final_report = None
    synthesis = await pool.fetchrow(
        "SELECT payload FROM agent_results WHERE run_id = $1 AND result_type = 'synthesis'",
        leader_run_id,
    )
    if synthesis:
        payload = json.loads(synthesis["payload"])
        final_report = payload.get("report")

    return {
        "leader_run_id": leader_run_id,
        "status":        leader_row["status"] if leader_row else "unknown",
        "total":         total,
        "completed":     completed,
        "failed":        failed,
        "running":       running,
        "final_report":  final_report,
        "sub_agents": [
            {
                "run_id":         r["run_id"],
                "task":           r["task_description"],
                "status":         r["status"],
                "failure_reason": r.get("failure_reason"),
            }
            for r in runs
        ],
    }


@app.post("/cancel/{leader_run_id}")
async def cancel_research(leader_run_id: str):
    """
    Cancel a running research job.
    Marks the leader run as cancelled so the wait loop exits without retrying,
    then deletes all live sub-agent K8s Jobs.
    """
    from leader.spawn import get_all_running_job_names
    cancelled = await cancel_run(leader_run_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="run not found or already terminal")
    deleted = await get_all_running_job_names(leader_run_id)
    return {"cancelled": leader_run_id, "jobs_deleted": deleted}


# ── Admin endpoints ───────────────────────────────────────────────────────────

@app.get("/admin/status")
async def admin_status():
    """
    Current system state: pod role, circuit breaker, active run count.
    Useful for a quick health check without needing kubectl.
    """
    return {
        "pod":  POD_NAME,
        "role": "active" if _is_active_leader else "standby",
        "circuit_breaker": {
            "open": await circuit_is_open(),
        },
    }


@app.get("/admin/runs")
async def admin_runs(limit: int = 20):
    """
    Recent leader runs with per-run sub-agent status counts.
    """
    runs = await get_admin_runs(limit=limit)
    return {
        "runs": [
            {
                "run_id":     r["run_id"],
                "query":      r["query"],
                "status":     r["status"],
                "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
                "sub_agents": {
                    "total":     r["total"],
                    "completed": r["completed"],
                    "failed":    r["failed"],
                    "running":   r["running"],
                    "cancelled": r["cancelled"],
                },
            }
            for r in runs
        ],
    }


@app.get("/timeline/{leader_run_id}")
async def get_timeline(leader_run_id: str):
    """
    Execution timeline for a research run.
    Returns per-sub-agent timing, retry grouping, and token stats.
    """
    data = await get_run_timeline_data(leader_run_id)
    leader = data["leader"]
    if not leader:
        raise HTTPException(status_code=404, detail="run not found")

    leader_start = leader["started_at"]
    leader_end   = leader["completed_at"]

    task_attempt_count: dict[str, int] = {}
    sub_agents = []
    for r in data["sub_agents"]:
        task_id = r["task_id"]
        task_attempt_count[task_id] = task_attempt_count.get(task_id, 0) + 1

        started_offset = (
            (r["started_at"] - leader_start).total_seconds()
            if r["started_at"] and leader_start else None
        )
        duration = (
            (r["completed_at"] - r["started_at"]).total_seconds()
            if r["completed_at"] and r["started_at"] else None
        )
        sub_agents.append({
            "run_id":                 r["run_id"],
            "task_id":                r["task_id"],
            "task":                   r["task_description"],
            "status":                 r["status"],
            "attempt":                task_attempt_count[task_id],
            "started_at":             r["started_at"].isoformat() if r["started_at"] else None,
            "completed_at":           r["completed_at"].isoformat() if r["completed_at"] else None,
            "started_offset_seconds": started_offset,
            "duration_seconds":       duration,
            "failure_reason":         r["failure_reason"],
            "failed_at_step":         r["failed_at_step"],
            "error_message":          r["error_message"],
            "confidence":             r["confidence"],
            "token_count":            r["token_count"],
            "model_used":             r["model_used"],
        })

    completed_durations = [
        s["duration_seconds"] for s in sub_agents
        if s["status"] == "completed" and s["duration_seconds"] is not None
    ]
    unique_tasks  = len(set(s["task_id"] for s in sub_agents))
    total_retries = len(sub_agents) - unique_tasks
    total_tokens  = sum(s["token_count"] or 0 for s in sub_agents)
    leader_dur    = (
        (leader_end - leader_start).total_seconds()
        if leader_end and leader_start else None
    )

    return {
        "run_id":           leader_run_id,
        "query":            leader["task_description"],
        "status":           leader["status"],
        "started_at":       leader_start.isoformat() if leader_start else None,
        "completed_at":     leader_end.isoformat()   if leader_end   else None,
        "duration_seconds": leader_dur,
        "sub_agents":       sub_agents,
        "stats": {
            "unique_tasks":         unique_tasks,
            "total_attempts":       len(sub_agents),
            "total_retries":        total_retries,
            "total_tokens":         total_tokens,
            "avg_duration_seconds": sum(completed_durations) / len(completed_durations) if completed_durations else None,
            "min_duration_seconds": min(completed_durations) if completed_durations else None,
            "max_duration_seconds": max(completed_durations) if completed_durations else None,
        },
    }


# ── Prometheus metrics ────────────────────────────────────────────────────────

class _ResearchCollector:
    """Prometheus custom collector: queries DB on every scrape."""

    def __init__(self, data: dict, scrape_window: int):
        self._d  = data
        self._scrape_window = scrape_window

    def collect(self):
        d = self._d
        w = self._scrape_window

        # ── Leader runs ─────────────────────────────────────────────────────────
        g = GaugeMetricFamily(
            "research_leader_runs",
            f"Leader runs in the last {w}s",
            labels=["status"],
        )
        for status in ("started", "completed", "failed"):
            g.add_metric([status], d["leader"][status])
        yield g

        # ── Sub-agent runs ──────────────────────────────────────────────────────
        g = GaugeMetricFamily(
            "research_sub_agent_runs",
            f"Sub-agent runs in the last {w}s",
            labels=["status"],
        )
        for status in ("started", "completed", "failed"):
            g.add_metric([status], d["sub_agents"][status])
        yield g

        # ── Circuit breaker ─────────────────────────────────────────────────────
        g = GaugeMetricFamily(
            "research_circuit_breaker_open",
            "1 if circuit breaker is open (service systemically down), 0 if closed",
        )
        g.add_metric([], 1.0 if d["circuit_breaker_open"] else 0.0)
        yield g

        g = GaugeMetricFamily(
            "research_service_down_recent",
            f"service_down failures in the last {w}s",
        )
        g.add_metric([], d["service_down_recent"])
        yield g

        # ── Tokens ─────────────────────────────────────────────────────────────
        g = GaugeMetricFamily(
            "research_tokens_consumed",
            f"LLM tokens consumed in the last {w}s",
        )
        g.add_metric([], d["tokens_recent"])
        yield g

        # ── Retries ────────────────────────────────────────────────────────────
        g = GaugeMetricFamily(
            "research_sub_agent_retries",
            f"Sub-agent retry attempts in the last {w}s",
        )
        g.add_metric([], d["retries_recent"])
        yield g


@app.get("/metrics")
async def metrics():
    """
    Prometheus metrics endpoint — only the active leader emits metrics.
    Standby returns empty to avoid double-counting from the shared DB.
    """
    if not _is_active_leader:
        return Response(content="", media_type=CONTENT_TYPE_LATEST)
    data = await get_prometheus_metrics(METRICS_SCRAPE_WINDOW_SECONDS)
    data["circuit_breaker_open"] = await circuit_is_open()
    registry = CollectorRegistry()
    registry.register(_ResearchCollector(data, METRICS_SCRAPE_WINDOW_SECONDS))
    return Response(content=generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


# ── Leader election loop ───────────────────────────────────────────────────────

async def resume_interrupted_runs() -> None:
    """
    After acquiring the lease, find any leader runs that were in-flight when the
    previous leader died and resume them from their LangGraph checkpoints.
    Results written during the leadership gap are collected naturally on the first
    poll cycle of wait_for_results_node.
    """
    runs = await get_interrupted_leader_runs()
    if not runs:
        return
    print(f"[Leader] Resuming {len(runs)} interrupted run(s) after failover")
    for run in runs:
        asyncio.create_task(_run_research_graph(
            run["run_id"], run["thread_id"], run["task_description"],
        ))


async def run_leader_election():
    """
    Main leader election loop.
    Runs in background — makes this pod active or standby.
    """
    global _is_active_leader

    while True:
        # wait until we acquire the lease
        await watch_for_lease(POD_NAME)
        await patch_pod_role(POD_NAME, "active")
        _is_active_leader = True

        # resume any runs that were interrupted when the previous leader died
        await resume_interrupted_runs()

        try:
            # renew lease in background while we're active
            await renew_lease_loop(POD_NAME)
        except RuntimeError as e:
            # lost the lease — step down
            print(f"[Leader] {e}")
            _is_active_leader = False
            await patch_pod_role(POD_NAME, "standby")
            # loop back to watch_for_lease


async def run_server():
    """Run FastAPI server."""
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        log_level="info",
    )
    server = uvicorn.Server(config)
    await server.serve()


async def main():
    """Start both the FastAPI server and leader election concurrently."""
    global _election_task
    _election_task = asyncio.create_task(run_leader_election())
    await run_server()
    # server has exited (SIGTERM received) — lifespan cleanup has already
    # cancelled _election_task, but cancel again in case lifespan didn't run
    if not _election_task.done():
        _election_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
