"""
DB connection pool and shared query helpers.
Used by both leader and sub-agent.
"""

import os
import asyncpg
from typing import Optional
from datetime import datetime, timezone


_pool: Optional[asyncpg.Pool] = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        import asyncio
        for attempt in range(10):
            try:
                _pool = await asyncpg.create_pool(
                    dsn=os.environ["DB_URL"],
                    min_size=2,
                    max_size=10,
                )
                break
            except Exception as e:
                if attempt == 9:
                    raise
                wait = 2 ** attempt
                print(f"[DB] Connection attempt {attempt + 1} failed, retrying in {wait}s: {e}")
                await asyncio.sleep(wait)
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def now() -> datetime:
    return datetime.now(timezone.utc)


# ── agent_runs ─────────────────────────────────────────────────────────────────

async def insert_run(
    run_id: str,
    task_id: str,
    thread_id: str,
    agent_role: str,
    task_description: str,
    parent_run_id: Optional[str] = None,
    timeout_at=None,
) -> None:
    pool = await get_pool()
    await pool.execute(
        """
        INSERT INTO agent_runs
            (run_id, task_id, thread_id, parent_run_id,
             agent_role, task_description, timeout_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
        run_id, task_id, thread_id, parent_run_id,
        agent_role, task_description, timeout_at,
    )


async def update_run_pod_name(run_id: str, pod_name: str) -> None:
    pool = await get_pool()
    await pool.execute(
        "UPDATE agent_runs SET pod_name = $2 WHERE run_id = $1",
        run_id, pod_name,
    )


async def complete_run(run_id: str) -> bool:
    """
    Atomically mark run as completed.
    Returns True if update succeeded (was still 'running').
    """
    pool = await get_pool()
    result = await pool.execute(
        """
        UPDATE agent_runs
        SET status = 'completed', completed_at = now()
        WHERE run_id = $1 AND status = 'running'
        """,
        run_id,
    )
    return result == "UPDATE 1"


async def fail_run(
    run_id: str,
    failure_reason: str,
    failed_at_step: Optional[str] = None,
    error_message: Optional[str] = None,
) -> bool:
    """
    Atomically mark run as failed.
    Returns True if update succeeded (was still 'running').
    """
    pool = await get_pool()
    result = await pool.execute(
        """
        UPDATE agent_runs
        SET status         = 'failed',
            failure_reason = $2,
            failed_at_step = $3,
            error_message  = $4,
            completed_at   = now()
        WHERE run_id = $1 AND status = 'running'
        """,
        run_id, failure_reason, failed_at_step, error_message,
    )
    return result == "UPDATE 1"


async def cancel_run(run_id: str) -> bool:
    """
    Mark a leader run and all its running sub-agents as cancelled.
    Returns True if the leader run was still running (i.e. cancel took effect).
    """
    pool = await get_pool()
    result = await pool.execute(
        """
        UPDATE agent_runs
        SET status       = 'cancelled',
            completed_at = now()
        WHERE run_id = $1 AND status = 'running'
        """,
        run_id,
    )
    if result != "UPDATE 1":
        return False
    await pool.execute(
        """
        UPDATE agent_runs
        SET status       = 'cancelled',
            completed_at = now()
        WHERE parent_run_id = $1 AND status = 'running'
        """,
        run_id,
    )
    return True


async def get_interrupted_leader_runs() -> list[dict]:
    """Find leader runs still in 'running' status — to be resumed after failover."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT run_id::text, thread_id, task_description
        FROM agent_runs
        WHERE agent_role = 'leader'
          AND status     = 'running'
        ORDER BY started_at
        """,
    )
    return [dict(r) for r in rows]


async def get_sub_agent_runs(parent_run_id: str) -> list[dict]:
    """Get current state of all sub-agents for a leader run."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT run_id::text, task_id::text, task_description, status,
               failure_reason, failed_at_step, timeout_at,
               started_at, completed_at, thread_id
        FROM agent_runs
        WHERE parent_run_id = $1
        ORDER BY started_at
        """,
        parent_run_id,
    )
    return [dict(r) for r in rows]


async def get_timed_out_runs(parent_run_id: str) -> list[dict]:
    """Find sub-agents still 'running' past their deadline."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT run_id::text, task_id::text, task_description,
               thread_id, timeout_at, started_at
        FROM agent_runs
        WHERE parent_run_id = $1
          AND status        = 'running'
          AND timeout_at    < now()
        """,
        parent_run_id,
    )
    return [dict(r) for r in rows]


async def count_task_attempts(task_id: str, parent_run_id: str) -> int:
    """Count how many times a task has been attempted (used instead of retry_count)."""
    pool = await get_pool()
    return await pool.fetchval(
        """
        SELECT COUNT(*)
        FROM agent_runs
        WHERE task_id       = $1
          AND parent_run_id = $2
        """,
        task_id, parent_run_id,
    )


async def get_admin_runs(limit: int = 20) -> list[dict]:
    """Return recent leader runs with per-run sub-agent status counts."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT
            r.run_id::text,
            r.task_description          AS query,
            r.status,
            r.started_at,
            r.completed_at,
            COUNT(sa.run_id)                                            AS total,
            COUNT(sa.run_id) FILTER (WHERE sa.status = 'completed')    AS completed,
            COUNT(sa.run_id) FILTER (WHERE sa.status = 'failed')       AS failed,
            COUNT(sa.run_id) FILTER (WHERE sa.status = 'running')      AS running,
            COUNT(sa.run_id) FILTER (WHERE sa.status = 'cancelled')    AS cancelled
        FROM agent_runs r
        LEFT JOIN agent_runs sa ON sa.parent_run_id = r.run_id
        WHERE r.agent_role = 'leader'
        GROUP BY r.run_id, r.task_description, r.status, r.started_at, r.completed_at
        ORDER BY r.started_at DESC
        LIMIT $1
        """,
        limit,
    )
    return [dict(r) for r in rows]



async def get_run_timeline_data(leader_run_id: str) -> dict:
    """Return leader row + enriched sub-agent rows (with result confidence/tokens) for timeline view."""
    pool = await get_pool()
    leader = await pool.fetchrow(
        """
        SELECT run_id::text, task_description, status, started_at, completed_at
        FROM agent_runs WHERE run_id = $1
        """,
        leader_run_id,
    )
    rows = await pool.fetch(
        """
        SELECT
            r.run_id::text,
            r.task_id::text,
            r.task_description,
            r.status,
            r.started_at,
            r.completed_at,
            r.failure_reason,
            r.failed_at_step,
            r.error_message,
            res.confidence,
            res.token_count,
            res.model_used
        FROM agent_runs r
        LEFT JOIN agent_results res ON res.run_id = r.run_id
        WHERE r.parent_run_id = $1
        ORDER BY r.started_at, r.run_id
        """,
        leader_run_id,
    )
    return {"leader": dict(leader) if leader else None, "sub_agents": [dict(r) for r in rows]}


async def count_recent_service_down(window_seconds: int = 60) -> int:
    """Circuit breaker: count service_down failures in recent window."""
    pool = await get_pool()
    return await pool.fetchval(
        """
        SELECT COUNT(*)
        FROM agent_runs
        WHERE failure_reason = 'service_down'
          AND completed_at   > now() - ($1 || ' seconds')::interval
        """,
        str(window_seconds),
    )


async def get_prometheus_metrics(scrape_window_seconds: int = 30) -> dict:
    """Gather all data needed for the /metrics Prometheus endpoint."""
    pool = await get_pool()
    sw = str(scrape_window_seconds)  # passed as number, concatenated in SQL

    leader_row = await pool.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE started_at   > now() - ($1 || ' seconds')::interval)                          AS started,
            COUNT(*) FILTER (WHERE completed_at > now() - ($1 || ' seconds')::interval AND status = 'completed') AS completed,
            COUNT(*) FILTER (WHERE completed_at > now() - ($1 || ' seconds')::interval AND status = 'failed')    AS failed
        FROM agent_runs WHERE agent_role = 'leader'
        """,
        sw,
    )
    sa_row = await pool.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE started_at   > now() - ($1 || ' seconds')::interval)                          AS started,
            COUNT(*) FILTER (WHERE completed_at > now() - ($1 || ' seconds')::interval AND status = 'completed') AS completed,
            COUNT(*) FILTER (WHERE completed_at > now() - ($1 || ' seconds')::interval AND status = 'failed')    AS failed
        FROM agent_runs WHERE agent_role = 'sub_agent'
        """,
        sw,
    )

    service_down_recent = int(await pool.fetchval(
        """
        SELECT COUNT(*) FROM agent_runs
        WHERE failure_reason = 'service_down'
          AND completed_at   > now() - ($1 || ' seconds')::interval
        """,
        sw,
    ) or 0)

    tokens_recent = int(await pool.fetchval(
        "SELECT COALESCE(SUM(token_count), 0) FROM agent_results WHERE created_at > now() - ($1 || ' seconds')::interval",
        sw,
    ) or 0)

    retries_recent = int(await pool.fetchval(
        """
        SELECT COUNT(*) FROM agent_runs a
        WHERE a.agent_role = 'sub_agent'
          AND a.started_at > now() - ($1 || ' seconds')::interval
          AND EXISTS (
              SELECT 1 FROM agent_runs b
              WHERE b.task_id = a.task_id AND b.started_at < a.started_at
          )
        """,
        sw,
    ) or 0)

    return {
        "leader":              {s: int(leader_row[s]) for s in ("started", "completed", "failed")},
        "sub_agents":          {s: int(sa_row[s])     for s in ("started", "completed", "failed")},
        "service_down_recent": service_down_recent,
        "tokens_recent":       tokens_recent,
        "retries_recent":      retries_recent,
    }


# ── agent_results ──────────────────────────────────────────────────────────────

async def insert_result(
    run_id: str,
    thread_id: str,
    payload: dict,
    result_type: str = "research",
    checkpoint_id: Optional[str] = None,
    token_count: Optional[int] = None,
    model_used: Optional[str] = None,
    confidence: Optional[str] = None,
) -> None:
    import json
    pool = await get_pool()
    await pool.execute(
        """
        INSERT INTO agent_results
            (run_id, thread_id, checkpoint_id, result_type,
             payload, token_count, model_used, confidence)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """,
        run_id, thread_id, checkpoint_id, result_type,
        json.dumps(payload), token_count, model_used, confidence,
    )


async def get_results_for_run_ids(run_ids: list[str]) -> list[dict]:
    """Leader fetches all results for a set of run_ids."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT r.run_id::text, r.task_description, r.task_id::text,
               res.payload, res.confidence, res.token_count,
               res.checkpoint_id, res.thread_id
        FROM agent_results res
        JOIN agent_runs r ON r.run_id = res.run_id
        WHERE res.run_id = ANY($1)
        """,
        run_ids,
    )
    return [dict(r) for r in rows]


async def complete_run_with_result(
    run_id: str,
    thread_id: str,
    payload: dict,
    result_type: str = "research",
    checkpoint_id: Optional[str] = None,
    token_count: Optional[int] = None,
    model_used: Optional[str] = None,
    confidence: Optional[str] = None,
) -> bool:
    """
    Atomically update agent_runs status to completed
    AND insert into agent_results in one transaction.
    Returns True if succeeded.
    """
    import json
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                """
                UPDATE agent_runs
                SET status = 'completed', completed_at = now()
                WHERE run_id = $1 AND status = 'running'
                """,
                run_id,
            )
            if result != "UPDATE 1":
                # already marked failed by leader — don't write result
                return False

            await conn.execute(
                """
                INSERT INTO agent_results
                    (run_id, thread_id, checkpoint_id, result_type,
                     payload, token_count, model_used, confidence)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                run_id, thread_id, checkpoint_id, result_type,
                json.dumps(payload), token_count, model_used, confidence,
            )
    return True


async def insert_runs_batch(runs: list[dict]) -> None:
    """
    Atomically insert multiple agent_runs rows.
    Used by leader when decomposing a task — all or nothing.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            for run in runs:
                await conn.execute(
                    """
                    INSERT INTO agent_runs
                        (run_id, task_id, thread_id, parent_run_id,
                         agent_role, task_description, timeout_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    run["run_id"], run["task_id"], run["thread_id"],
                    run["parent_run_id"], "sub_agent",
                    run["task_description"], run["timeout_at"],
                )
