"""
Shared types, constants, and config used by leader and sub-agent.
"""

import os
from dataclasses import dataclass, field
from typing import Optional
from datetime import timedelta


# ── Config ─────────────────────────────────────────────────────────────────────

MAX_PARALLEL_SUB_AGENTS = int(os.environ.get("MAX_PARALLEL_SUB_AGENTS", "5"))
MAX_SUB_AGENTS_PER_RUN  = int(os.environ.get("MAX_SUB_AGENTS_PER_RUN",  "15"))
SUB_AGENT_TIMEOUT_SECONDS = int(os.environ.get("SUB_AGENT_TIMEOUT_SECONDS", "300"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "2"))
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "5"))

# circuit breaker
CIRCUIT_BREAKER_WINDOW_SECONDS = int(os.environ.get("CIRCUIT_BREAKER_WINDOW_SECONDS", "60"))
CIRCUIT_BREAKER_THRESHOLD = int(os.environ.get("CIRCUIT_BREAKER_THRESHOLD", "3"))
CIRCUIT_BREAKER_COOLDOWN_SECONDS = int(os.environ.get("CIRCUIT_BREAKER_COOLDOWN_SECONDS", "120"))

# must match the interval in k8s/monitoring.yaml so the gauge reflects one scrape window
METRICS_SCRAPE_WINDOW_SECONDS = int(os.environ.get("METRICS_SCRAPE_WINDOW_SECONDS", "30"))


# ── Agent state types ──────────────────────────────────────────────────────────

@dataclass
class SubAgentTask:
    task_id: str
    run_id: str
    thread_id: str
    parent_run_id: str
    task_description: str


@dataclass
class SubAgentResult:
    run_id: str
    task_id: str
    task_description: str
    summary: str
    confidence: str           # 'high' | 'medium' | 'low'
    sources_count: int
    caveat: Optional[str]     # set when web search unavailable


@dataclass
class FailedTask:
    run_id: str
    task_id: str
    task_description: str
    thread_id: str
    failure_reason: Optional[str]
    failed_at_step: Optional[str]
    attempt_count: int


# ── LLM constants ──────────────────────────────────────────────────────────────

DEFAULT_LLM_MODEL = "claude-sonnet-4-6"

MAX_TOKENS_DECOMPOSE      = 1000
MAX_TOKENS_DECOMPOSE_TASK = 500
MAX_TOKENS_SYNTHESIZE     = 3000
MAX_TOKENS_REASONING      = 2000
MAX_TOKENS_SUMMARIZE      = 1000
MAX_TOKENS_SEARCH         = 2000


# ── Failure reason constants ───────────────────────────────────────────────────

class FailureReason:
    RATE_LIMIT        = "rate_limit"
    LLM_TIMEOUT       = "llm_timeout"
    SERVICE_DOWN      = "service_down"
    SUB_AGENT_TIMEOUT = "sub_agent_timeout"
    UNKNOWN           = "unknown"


class Step:
    WEB_SEARCH    = "web_search"
    LLM_REASONING = "llm_reasoning"
    SUMMARIZE     = "summarize"
    WRITE_RESULT  = "write_result"


class Confidence:
    HIGH   = "high"
    MEDIUM = "medium"
    LOW    = "low"


class RunStatus:
    RUNNING    = "running"
    COMPLETED  = "completed"
    FAILED     = "failed"
    CANCELLED  = "cancelled"


class ResultType:
    RESEARCH  = "research"
    SYNTHESIS = "synthesis"


class AgentRole:
    LEADER    = "leader"
    SUB_AGENT = "sub_agent"
