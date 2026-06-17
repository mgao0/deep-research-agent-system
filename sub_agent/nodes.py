"""
Sub-agent LangGraph nodes.
Each node represents one step of the research pipeline:
  plan_search → web_search → llm_reasoning → summarize → write_result
"""

import os
import asyncio
import json
from typing import TypedDict, Optional, List

import anthropic

from shared.models import FailureReason, Step, ANTHROPIC_MODEL


# ── State ──────────────────────────────────────────────────────────────────────

class SubAgentState(TypedDict):
    # set by leader on spawn — never modified
    run_id:           str
    task_id:          str
    thread_id:        str
    parent_run_id:    str
    task_description: str

    # set by nodes as execution progresses
    search_queries:   List[str]
    sources_found:    List[dict]
    search_succeeded: bool
    analysis:         str
    summary:          str
    confidence:       str           # 'high' | 'medium' | 'low'
    caveat:           Optional[str] # set if web search unavailable
    token_count:      int

    # error tracking — set on failure before raising
    current_step:     str
    failure_reason:   Optional[str]
    failed_at_step:   Optional[str]
    error_message:    Optional[str]


def initial_state(
    run_id: str,
    task_id: str,
    thread_id: str,
    parent_run_id: str,
    task_description: str,
) -> SubAgentState:
    return SubAgentState(
        run_id=run_id,
        task_id=task_id,
        thread_id=thread_id,
        parent_run_id=parent_run_id,
        task_description=task_description,
        search_queries=[],
        sources_found=[],
        search_succeeded=False,
        analysis="",
        summary="",
        confidence="medium",
        caveat=None,
        token_count=0,
        current_step=Step.WEB_SEARCH,
        failure_reason=None,
        failed_at_step=None,
        error_message=None,
    )


# ── Anthropic client ───────────────────────────────────────────────────────────

def get_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


# ── Nodes ──────────────────────────────────────────────────────────────────────

async def web_search_node(state: SubAgentState) -> dict:
    """
    Search the web for sources on the task topic.
    Falls back to LLM knowledge if web search is unavailable,
    setting confidence to 'low' and adding a caveat.
    """
    client = get_client()
    task = state["task_description"]

    try:
        response = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=2000,
            tools=[{"type": "web_search_20250305", "name": "web_search"}],
            messages=[{
                "role": "user",
                "content": (
                    f"Search for information about: {task}\n\n"
                    "Find 3-5 relevant sources. For each source include: "
                    "title, url, and a brief excerpt of relevant content."
                )
            }],
        )

        # extract text from response (web search results embedded)
        sources = []
        full_text = ""
        for block in response.content:
            if hasattr(block, "text"):
                full_text += block.text

        sources = [{"content": full_text, "search_used": True}]
        token_count = response.usage.input_tokens + response.usage.output_tokens

        return {
            "sources_found":    sources,
            "search_succeeded": True,
            "token_count":      state["token_count"] + token_count,
            "current_step":     Step.LLM_REASONING,
        }

    except anthropic.RateLimitError as e:
        return {
            "failure_reason": FailureReason.RATE_LIMIT,
            "failed_at_step": Step.WEB_SEARCH,
            "error_message":  str(e),
        }

    except anthropic.APIError as e:
        # web search failed — fall back to LLM knowledge only
        print(f"[Sub-agent] Web search failed ({e}) — falling back to LLM knowledge")
        return {
            "sources_found":    [],
            "search_succeeded": False,
            "caveat":           "Based on training knowledge only — web search unavailable",
            "current_step":     Step.LLM_REASONING,
        }

    except Exception as e:
        return {
            "failure_reason": FailureReason.UNKNOWN,
            "failed_at_step": Step.WEB_SEARCH,
            "error_message":  str(e),
        }


async def llm_reasoning_node(state: SubAgentState) -> dict:
    """
    Use LLM to analyze sources and extract structured findings.
    If web search failed, reasons from training knowledge only.
    """
    client = get_client()
    task = state["task_description"]
    sources = state["sources_found"]

    try:
        if state["search_succeeded"] and sources:
            source_text = "\n\n".join([
                s.get("content", "") for s in sources
            ])
            prompt = (
                f"Analyze these sources about '{task}':\n\n"
                f"{source_text}\n\n"
                "Extract and synthesize the key findings. "
                "Focus on facts, evidence, and important insights."
            )
        else:
            # fallback — no web sources
            prompt = (
                f"Using your training knowledge, provide a detailed analysis of: '{task}'\n\n"
                "Note: web search was unavailable so rely on your training data. "
                "Be explicit about uncertainty and knowledge limitations."
            )

        response = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )

        analysis = response.content[0].text
        token_count = response.usage.input_tokens + response.usage.output_tokens

        return {
            "analysis":     analysis,
            "token_count":  state["token_count"] + token_count,
            "current_step": Step.SUMMARIZE,
        }

    except anthropic.RateLimitError as e:
        return {
            "failure_reason": FailureReason.RATE_LIMIT,
            "failed_at_step": Step.LLM_REASONING,
            "error_message":  str(e),
        }

    except asyncio.TimeoutError:
        return {
            "failure_reason": FailureReason.LLM_TIMEOUT,
            "failed_at_step": Step.LLM_REASONING,
            "error_message":  "LLM call timed out during reasoning",
        }

    except Exception as e:
        return {
            "failure_reason": FailureReason.UNKNOWN,
            "failed_at_step": Step.LLM_REASONING,
            "error_message":  str(e),
        }


async def summarize_node(state: SubAgentState) -> dict:
    """
    Produce a structured summary with confidence assessment.
    Confidence is cross-validated against source count to prevent
    overconfident outputs without grounding.
    """
    client = get_client()
    task = state["task_description"]
    analysis = state["analysis"]
    search_succeeded = state["search_succeeded"]
    sources_count = len(state["sources_found"])

    try:
        prompt = (
            f"Research task: '{task}'\n\n"
            f"Analysis: {analysis}\n\n"
            "Provide a concise research summary (2-3 paragraphs) and rate your confidence:\n"
            "- high: multiple consistent sources, well-established facts\n"
            "- medium: some sources or minor uncertainties\n"
            "- low: few/no sources, significant uncertainty, or knowledge cutoff limitations\n\n"
            "Return ONLY valid JSON in this exact format:\n"
            '{"summary": "...", "confidence": "high|medium|low"}'
        )

        response = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1000,
            messages=[{"role": "user", "content": prompt}],
        )

        raw = response.content[0].text.strip()
        # strip markdown fences if present
        raw = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(raw)

        summary = parsed.get("summary", "")
        confidence = parsed.get("confidence", "medium")
        token_count = response.usage.input_tokens + response.usage.output_tokens

        # confidence calibration: override if no web sources
        if not search_succeeded and confidence != "low":
            confidence = "low"

        # override if high confidence but very few sources
        if confidence == "high" and sources_count < 2:
            confidence = "medium"

        return {
            "summary":      summary,
            "confidence":   confidence,
            "token_count":  state["token_count"] + token_count,
            "current_step": Step.WRITE_RESULT,
        }

    except anthropic.RateLimitError as e:
        return {
            "failure_reason": FailureReason.RATE_LIMIT,
            "failed_at_step": Step.SUMMARIZE,
            "error_message":  str(e),
        }

    except asyncio.TimeoutError:
        return {
            "failure_reason": FailureReason.LLM_TIMEOUT,
            "failed_at_step": Step.SUMMARIZE,
            "error_message":  "LLM call timed out during summarization",
        }

    except Exception as e:
        return {
            "failure_reason": FailureReason.UNKNOWN,
            "failed_at_step": Step.SUMMARIZE,
            "error_message":  f"Summarize failed: {e}",
        }


async def write_result_node(state: SubAgentState) -> dict:
    """
    Atomically write result to agent_results and mark run completed.
    This is the terminal success node.
    """
    from shared.db import complete_run_with_result

    try:
        payload = {
            "summary":       state["summary"],
            "confidence":    state["confidence"],
            "sources_count": len(state["sources_found"]),
            "task":          state["task_description"],
        }
        if state.get("caveat"):
            payload["caveat"] = state["caveat"]

        succeeded = await complete_run_with_result(
            run_id=state["run_id"],
            thread_id=state["thread_id"],
            payload=payload,
            result_type="research",
            checkpoint_id=None,       # set if using checkpoint inspection
            token_count=state["token_count"],
            model_used=ANTHROPIC_MODEL,
            confidence=state["confidence"],
        )

        if not succeeded:
            print(f"[Sub-agent {state['run_id']}] Leader already marked us failed — skipping result write")

        return {}

    except Exception as e:
        return {
            "failure_reason": FailureReason.UNKNOWN,
            "failed_at_step": Step.WRITE_RESULT,
            "error_message":  str(e),
        }


# ── Router ─────────────────────────────────────────────────────────────────────

def route_after_node(state: SubAgentState) -> str:
    """
    After any node, check if a failure was recorded.
    If so, route to failure handler. Otherwise continue to next step.
    """
    if state.get("failure_reason"):
        return "handle_failure"

    step = state.get("current_step", "")
    routing = {
        Step.LLM_REASONING: "llm_reasoning",
        Step.SUMMARIZE:      "summarize",
        Step.WRITE_RESULT:   "write_result",
    }
    return routing.get(step, "write_result")


async def handle_failure_node(state: SubAgentState) -> dict:
    """
    Terminal failure node — write failure to agent_runs and exit.
    """
    from shared.db import fail_run

    await fail_run(
        run_id=state["run_id"],
        failure_reason=state.get("failure_reason", FailureReason.UNKNOWN),
        failed_at_step=state.get("failed_at_step"),
        error_message=state.get("error_message"),
    )

    print(
        f"[Sub-agent {state['run_id']}] Failed at {state.get('failed_at_step')} "
        f"reason={state.get('failure_reason')}"
    )
    return {}
