"""
Sub-agent entry point.
Reads task from environment variables set by leader when spawning K8s Job,
runs the LangGraph sub-agent graph, then exits.
"""

import os
import asyncio

from shared.db import get_pool, close_pool, update_run_pod_name
from sub_agent.graph import build_graph
from sub_agent.nodes import initial_state


async def main():
    # env vars injected by leader via K8s Job spec
    run_id           = os.environ["RUN_ID"]
    task_id          = os.environ["TASK_ID"]
    thread_id        = os.environ["THREAD_ID"]
    parent_run_id    = os.environ["PARENT_RUN_ID"]
    task_description = os.environ["TASK_DESCRIPTION"]
    pod_name         = os.environ.get("POD_NAME", "local")

    print(f"[Sub-agent] Starting run_id={run_id} task='{task_description}'")

    try:
        # write pod_name so leader can correlate K8s logs on failure
        await update_run_pod_name(run_id, pod_name)

        graph = await build_graph()

        config = {"configurable": {"thread_id": thread_id}}

        state = initial_state(
            run_id=run_id,
            task_id=task_id,
            thread_id=thread_id,
            parent_run_id=parent_run_id,
            task_description=task_description,
        )

        # ainvoke with None resumes from last checkpoint if one exists
        # (same thread_id on retry → picks up from last completed node)
        existing = await graph.aget_state(config)
        if existing and existing.values:
            print(f"[Sub-agent] Resuming from checkpoint, next={existing.next}")
            await graph.ainvoke(None, config=config)
        else:
            print(f"[Sub-agent] Starting fresh execution")
            await graph.ainvoke(state, config=config)

        print(f"[Sub-agent] Completed run_id={run_id}")

    except Exception as e:
        print(f"[Sub-agent] Unhandled exception run_id={run_id}: {e}")
        from shared.db import fail_run
        from shared.models import FailureReason
        await fail_run(run_id, FailureReason.UNKNOWN, error_message=str(e))

    finally:
        await close_pool()
        # Signal the Cloud SQL proxy sidecar to exit so the Job pod completes.
        # Without this, the proxy runs indefinitely and the pod lingers until
        # activeDeadlineSeconds kills it.
        import subprocess, shutil
        if shutil.which("pkill"):
            subprocess.run(["pkill", "-f", "cloud-sql-proxy"], check=False)


if __name__ == "__main__":
    asyncio.run(main())
