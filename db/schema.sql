-- ══════════════════════════════════════════════════════════════════════════════
-- DEEP RESEARCH MULTI-AGENT SYSTEM — SCHEMA
-- ══════════════════════════════════════════════════════════════════════════════

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- ── 1. AGENT RUNS ─────────────────────────────────────────────────────────────
-- Tracks every agent invocation — leader and sub-agents.
-- One row per execution. Each retry creates a new row with a new run_id.

CREATE TABLE IF NOT EXISTS agent_runs (

    -- set by leader on spawn
    run_id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id             UUID        NOT NULL,
    thread_id           TEXT        NOT NULL,
    parent_run_id       UUID        REFERENCES agent_runs(run_id),
    agent_role          TEXT        NOT NULL CHECK (agent_role IN ('leader', 'sub_agent')),
    task_description    TEXT        NOT NULL,
    timeout_at          TIMESTAMPTZ,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- set by sub-agent on startup
    pod_name            TEXT,

    -- set by sub-agent on completion or self-caught failure
    -- leader backfills for K8s-killed pods
    status              TEXT        NOT NULL DEFAULT 'running'
                                    CHECK (status IN ('running', 'completed', 'failed')),
    completed_at        TIMESTAMPTZ,
    failure_reason      TEXT        CHECK (failure_reason IN (
                                        'rate_limit',
                                        'llm_timeout',
                                        'service_down',
                                        'sub_agent_timeout',
                                        'oom_killed',
                                        'node_eviction',
                                        'startup_failure',
                                        'unknown'
                                    )),
    failed_at_step      TEXT,
    error_message       TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_timeout
    ON agent_runs(timeout_at)
    WHERE status = 'running';

CREATE INDEX IF NOT EXISTS idx_runs_parent
    ON agent_runs(parent_run_id);

CREATE INDEX IF NOT EXISTS idx_runs_thread
    ON agent_runs(thread_id);

CREATE INDEX IF NOT EXISTS idx_runs_task_id
    ON agent_runs(task_id);

CREATE INDEX IF NOT EXISTS idx_runs_status
    ON agent_runs(status);


-- ── 2. AGENT RESULTS ──────────────────────────────────────────────────────────
-- Stores final output from successfully completed sub-agents.
-- Written once by sub-agent on success. Immutable after insert.

CREATE TABLE IF NOT EXISTS agent_results (

    -- set by sub-agent on successful completion
    result_id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id              UUID        NOT NULL REFERENCES agent_runs(run_id),
    thread_id           TEXT        NOT NULL,
    checkpoint_id       TEXT,
    result_type         TEXT        NOT NULL,
    payload             JSONB       NOT NULL,
    token_count         INTEGER,
    model_used          TEXT,
    confidence          TEXT        CHECK (confidence IN ('high', 'medium', 'low')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_results_run
    ON agent_results(run_id);

CREATE INDEX IF NOT EXISTS idx_results_thread
    ON agent_results(thread_id);

CREATE INDEX IF NOT EXISTS idx_results_payload
    ON agent_results USING GIN(payload);
