"""
Leader LangGraph nodes.

Pipeline:
  decompose_query → spawn_sub_agents → wait_for_results → synthesize
"""

import os
import json
import asyncio
import uuid
from datetime import timedelta
from typing import TypedDict, List, Optional, Any

import anthropic

from shared.models import (
    FailureReason, ANTHROPIC_MODEL,
    MAX_PARALLEL_SUB_AGENTS, MAX_RETRIES,
    POLL_INTERVAL_SECONDS, SUB_AGENT_TIMEOUT_SECONDS,
    CIRCUIT_BREAKER_THRESHOLD, CIRCUIT_BREAKER_WINDOW_SECONDS,
    CIRCUIT_BREAKER_COOLDOWN_SECONDS,
)
from shared.db import (
    get_sub_agent_runs, get_timed_out_runs, fail_run,
    count_task_attempts, count_recent_service_down,
    get_results_for_run_ids, insert_runs_batch, now,
)


# ── State ──────────────────────────────────────────────────────────────────────

class LeaderState(TypedDict):
    # input
    query:             str
    leader_run_id:     str

    # set by decompose_query
    sub_topics:        List[str]

    # set by spawn_sub_agents — list of run_ids spawned
    spawned_run_ids:   List[str]
    # mapping run_id → task_id (for retry/decompose logic)
    run_to_task:       dict
    # mapping task_id → thread_id (reused on retry for checkpoint resume)
    task_to_thread:    dict
    # mapping task_id → task_description
    task_to_desc:      dict

    # accumulated results — updated by wait_for_results
    completed_results: List[dict]

    # final output
    final_report:      Optional[str]


def initial_leader_state(query: str, leader_run_id: str) -> LeaderState:
    return LeaderState(
        query=query,
        leader_run_id=leader_run_id,
        sub_topics=[],
        spawned_run_ids=[],
        run_to_task={},
        task_to_thread={},
        task_to_desc={},
        completed_results=[],
        final_report=None,
    )


# ── Anthropic client ───────────────────────────────────────────────────────────

def get_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


# ── Circuit breaker ────────────────────────────────────────────────────────────

async def circuit_is_open() -> bool:
    """Return True if too many recent service_down failures — stop spawning."""
    count = await count_recent_service_down(CIRCUIT_BREAKER_WINDOW_SECONDS)
    return count >= CIRCUIT_BREAKER_THRESHOLD


# ── Nodes ──────────────────────────────────────────────────────────────────────

async def decompose_query_node(state: LeaderState) -> dict:
    """
    Leader uses LLM to break the query into focused, roughly equal sub-topics.
    Sub-topics should be independently researchable.
    """
    client = get_client()
    query = state["query"]

    print(f"[Leader] Decomposing query: '{query}'")

    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=1000,
        messages=[{
            "role": "user",
            "content": (
                f"Break this research query into 3-5 focused, independent sub-topics:\n\n"
                f"'{query}'\n\n"
                "Requirements:\n"
                "- Each sub-topic should be independently researchable\n"
                "- Sub-topics should be roughly equal in complexity\n"
                "- Together they should cover the full query\n"
                "- Each should be specific enough for a focused search\n\n"
                "Return ONLY valid JSON: {\"sub_topics\": [\"...\", \"...\"]}"
            )
        }],
    )

    raw = response.content[0].text.strip()
    raw = raw.replace("```json", "").replace("```", "").strip()
    parsed = json.loads(raw)
    sub_topics = parsed["sub_topics"]

    print(f"[Leader] Decomposed into {len(sub_topics)} sub-topics: {sub_topics}")
    return {"sub_topics": sub_topics}


async def spawn_sub_agents_node(state: LeaderState) -> dict:
    """
    Spawn one sub-agent K8s Job per sub-topic.
    Respects MAX_PARALLEL_SUB_AGENTS cap.
    Returns updated tracking maps.
    """
    from leader.spawn import spawn_sub_agent

    sub_topics = state["sub_topics"]
    leader_run_id = state["leader_run_id"]

    # check circuit breaker before spawning anything
    if await circuit_is_open():
        print("[Leader] Circuit breaker open — service down, skipping spawn")
        return {}

    spawned_run_ids = list(state["spawned_run_ids"])
    run_to_task = dict(state["run_to_task"])
    task_to_thread = dict(state["task_to_thread"])
    task_to_desc = dict(state["task_to_desc"])

    for topic in sub_topics:
        if len(spawned_run_ids) >= MAX_PARALLEL_SUB_AGENTS:
            print(f"[Leader] Hit MAX_PARALLEL_SUB_AGENTS={MAX_PARALLEL_SUB_AGENTS}, queuing remaining")
            break

        task_id = str(uuid.uuid4())
        thread_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())

        await spawn_sub_agent(
            run_id=run_id,
            task_id=task_id,
            thread_id=thread_id,
            parent_run_id=leader_run_id,
            task_description=topic,
        )

        spawned_run_ids.append(run_id)
        run_to_task[run_id] = task_id
        task_to_thread[task_id] = thread_id
        task_to_desc[task_id] = topic

        print(f"[Leader] Spawned sub-agent run_id={run_id} topic='{topic}'")

    return {
        "spawned_run_ids": spawned_run_ids,
        "run_to_task":     run_to_task,
        "task_to_thread":  task_to_thread,
        "task_to_desc":    task_to_desc,
    }


async def wait_for_results_node(state: LeaderState) -> dict:
    """
    Poll result store until all sub-agents complete or fail.
    Handles:
      - timeout detection and retry/decompose decisions
      - circuit breaker for systemic failures
      - reconciliation of results written during leader failover gap
    """
    from leader.spawn import spawn_sub_agent

    spawned_run_ids = list(state["spawned_run_ids"])
    run_to_task = dict(state["run_to_task"])
    task_to_thread = dict(state["task_to_thread"])
    task_to_desc = dict(state["task_to_desc"])
    completed_results = list(state["completed_results"])

    # track which run_ids we've already collected results for
    collected_run_ids = {r["run_id"] for r in completed_results}
    leader_run_id = state["leader_run_id"]

    print(f"[Leader] Waiting for {len(spawned_run_ids)} sub-agents")

    while True:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)

        # ── 1. detect and handle timed-out sub-agents ──────────────────────────
        timed_out = await get_timed_out_runs(leader_run_id)
        for run in timed_out:
            run_id = run["run_id"]
            task_id = run_to_task.get(run_id)
            if not task_id:
                continue

            attempt_count = await count_task_attempts(task_id, leader_run_id)

            # mark as failed with leader_timeout reason
            await fail_run(
                run_id=run_id,
                failure_reason=FailureReason.SUB_AGENT_TIMEOUT,
                error_message="Exceeded timeout_at deadline",
            )

            print(f"[Leader] Sub-agent {run_id} timed out (attempt {attempt_count})")

            if await circuit_is_open():
                print("[Leader] Circuit open — not retrying timed out sub-agent")
                continue

            if attempt_count <= MAX_RETRIES:
                # retry — reuse same thread_id so sub-agent resumes from checkpoint
                new_run_id = str(uuid.uuid4())
                await spawn_sub_agent(
                    run_id=new_run_id,
                    task_id=task_id,
                    thread_id=task_to_thread[task_id],  # same thread_id
                    parent_run_id=leader_run_id,
                    task_description=task_to_desc[task_id],
                )
                spawned_run_ids.append(new_run_id)
                run_to_task[new_run_id] = task_id
                print(f"[Leader] Retrying task {task_id} as run {new_run_id} (attempt {attempt_count + 1})")

            else:
                # max retries exceeded — decompose task
                print(f"[Leader] Task {task_id} exceeded max retries — decomposing")
                new_topics = await decompose_task(task_to_desc[task_id])

                new_runs = []
                for topic in new_topics:
                    new_task_id = str(uuid.uuid4())
                    new_thread_id = str(uuid.uuid4())
                    new_run_id = str(uuid.uuid4())
                    new_runs.append({
                        "run_id":          new_run_id,
                        "task_id":         new_task_id,
                        "thread_id":       new_thread_id,
                        "parent_run_id":   leader_run_id,
                        "task_description": topic,
                        "timeout_at":      now() + timedelta(seconds=SUB_AGENT_TIMEOUT_SECONDS),
                    })

                # atomic insert of all decomposed runs
                await insert_runs_batch(new_runs)

                for r in new_runs:
                    from leader.spawn import spawn_k8s_job
                    await spawn_k8s_job(r["run_id"], r["task_description"], r["thread_id"], leader_run_id)
                    spawned_run_ids.append(r["run_id"])
                    run_to_task[r["run_id"]] = r["task_id"]
                    task_to_thread[r["task_id"]] = r["thread_id"]
                    task_to_desc[r["task_id"]] = r["task_description"]

        # ── 2. collect newly completed results ─────────────────────────────────
        all_runs = await get_sub_agent_runs(leader_run_id)

        newly_completed_ids = [
            r["run_id"] for r in all_runs
            if r["status"] == "completed"
            and r["run_id"] not in collected_run_ids
            and r["run_id"] in spawned_run_ids
        ]

        if newly_completed_ids:
            new_results = await get_results_for_run_ids(newly_completed_ids)
            completed_results.extend(new_results)
            collected_run_ids.update(newly_completed_ids)
            print(f"[Leader] Collected {len(new_results)} new results, total={len(completed_results)}")

        # ── 3. check if all done ───────────────────────────────────────────────
        terminal_run_ids = {
            r["run_id"] for r in all_runs
            if r["status"] in ("completed", "failed")
            and r["run_id"] in set(spawned_run_ids)
        }

        if terminal_run_ids >= set(spawned_run_ids):
            print(f"[Leader] All sub-agents terminal. Completed={len(completed_results)}")
            break

    return {
        "completed_results": completed_results,
        "spawned_run_ids":   spawned_run_ids,
        "run_to_task":       run_to_task,
        "task_to_thread":    task_to_thread,
        "task_to_desc":      task_to_desc,
    }


async def decompose_task(task_description: str) -> list[str]:
    """Ask LLM to split a complex task into smaller sub-tasks."""
    client = get_client()
    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=500,
        messages=[{
            "role": "user",
            "content": (
                f"This research task is too complex for a single agent:\n'{task_description}'\n\n"
                "Break it into 2-3 smaller, more focused sub-tasks that can each be "
                "completed faster and independently.\n\n"
                "Return ONLY valid JSON: {\"sub_tasks\": [\"...\", \"...\"]}"
            )
        }],
    )
    raw = response.content[0].text.strip().replace("```json", "").replace("```", "").strip()
    return json.loads(raw)["sub_tasks"]


async def synthesize_node(state: LeaderState) -> dict:
    """
    Leader synthesizes all sub-agent results into a final coherent report.
    Surfaces contradictions and low-confidence findings explicitly.
    """
    client = get_client()
    query = state["query"]
    results = state["completed_results"]

    if not results:
        return {"final_report": "No results were collected — all sub-agents failed."}

    # format results for synthesis
    findings_text = ""
    caveats = []
    low_confidence_topics = []

    for r in results:
        payload = r.get("payload", {})
        if isinstance(payload, str):
            import json as _json
            payload = _json.loads(payload)

        task = r.get("task_description", payload.get("task", "unknown"))
        summary = payload.get("summary", "")
        confidence = payload.get("confidence", "medium")
        caveat = payload.get("caveat")

        findings_text += f"\n\n## {task}\n{summary}\n[Confidence: {confidence}]"

        if caveat:
            caveats.append(f"- {task}: {caveat}")
        if confidence == "low":
            low_confidence_topics.append(task)

    caveat_section = ""
    if caveats:
        caveat_section = (
            "\n\nIMPORTANT — the following sub-topics have limitations:\n"
            + "\n".join(caveats)
        )

    print(f"[Leader] Synthesizing {len(results)} results")

    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=3000,
        messages=[{
            "role": "user",
            "content": (
                f"Original research query: '{query}'\n\n"
                f"Sub-agent findings:{findings_text}"
                f"{caveat_section}\n\n"
                "Synthesize these findings into a comprehensive, well-structured research report.\n\n"
                "Requirements:\n"
                "1. DO NOT paper over contradictions — surface them explicitly\n"
                "2. Note any low-confidence sections clearly\n"
                "3. Structure with clear sections per sub-topic\n"
                "4. Include a summary at the top\n"
                "5. If any sub-topics had web search limitations, note this in conclusions"
            )
        }],
    )

    final_report = response.content[0].text
    print("[Leader] Synthesis complete")
    return {"final_report": final_report}
