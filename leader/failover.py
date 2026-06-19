"""
Leader election and failover via K8s Lease.

Workflow:
  - Pod 1 acquires lease → becomes active leader
  - Pod 1 renews lease every RENEW_INTERVAL_SECONDS
  - Pod 1 gets stuck → stops renewing → lease expires
  - Pod 2 detects expired lease → acquires it → becomes active leader
  - Pod 2 resumes from last LangGraph checkpoint
  - Pod 2 reconciles result store to fill gap from leadership transfer
"""

import os
import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

from shared.db import get_results_for_run_ids, get_sub_agent_runs
from shared.models import RunStatus


LEASE_DURATION_SECONDS  = int(os.environ.get("LEASE_DURATION_SECONDS",  "30"))
RENEW_INTERVAL_SECONDS  = int(os.environ.get("RENEW_INTERVAL_SECONDS",  "10"))
LEASE_CHECK_INTERVAL    = int(os.environ.get("LEASE_CHECK_INTERVAL",    "5"))
LEASE_NAME              = os.environ.get("LEASE_NAME",      "research-leader-lease")
LEASE_NAMESPACE         = os.environ.get("K8S_NAMESPACE",   "research")


# ── Pod role labeling ─────────────────────────────────────────────────────────

async def patch_pod_role(pod_name: str, role: str) -> None:
    """
    Patch this pod's 'role' label to 'active' or 'standby'.
    The Service selector uses role=active so only the active leader receives traffic.
    """
    from kubernetes import client as k8s_client, config as k8s_config
    import asyncio

    try:
        k8s_config.load_incluster_config()
    except Exception:
        k8s_config.load_kube_config()

    v1 = k8s_client.CoreV1Api()
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        lambda: v1.patch_namespaced_pod(
            name=pod_name,
            namespace=LEASE_NAMESPACE,
            body={"metadata": {"labels": {"role": role}}},
        ),
    )
    print(f"[Leader] Pod {pod_name} labeled role={role}")


# ── K8s Lease ──────────────────────────────────────────────────────────────────

def _get_k8s_coordination_client():
    from kubernetes import client as k8s_client, config as k8s_config
    try:
        k8s_config.load_incluster_config()
    except Exception:
        k8s_config.load_kube_config()
    return k8s_client.CoordinationV1Api()


def _is_lease_expired(lease) -> bool:
    if lease.spec.renew_time is None:
        return True
    renew_time = lease.spec.renew_time
    if renew_time.tzinfo is None:
        renew_time = renew_time.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - renew_time).total_seconds()
    return elapsed > LEASE_DURATION_SECONDS


async def try_acquire_lease(pod_name: str) -> bool:
    """
    Attempt to acquire the K8s lease.
    Returns True if this pod now holds the lease.
    """
    from kubernetes import client as k8s_client
    import asyncio

    coord = _get_k8s_coordination_client()
    loop = asyncio.get_event_loop()

    try:
        lease = await loop.run_in_executor(
            None,
            lambda: coord.read_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE),
        )

        if not _is_lease_expired(lease) and lease.spec.holder_identity != pod_name:
            return False  # another pod holds a valid lease

        # lease is expired or we already hold it — update it
        lease.spec.holder_identity = pod_name
        lease.spec.renew_time = datetime.now(timezone.utc)
        lease.spec.lease_duration_seconds = LEASE_DURATION_SECONDS

        await loop.run_in_executor(
            None,
            lambda: coord.replace_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE, lease),
        )
        return True

    except Exception:
        # lease doesn't exist yet — create it
        try:
            body = k8s_client.V1Lease(
                metadata=k8s_client.V1ObjectMeta(
                    name=LEASE_NAME,
                    namespace=LEASE_NAMESPACE,
                ),
                spec=k8s_client.V1LeaseSpec(
                    holder_identity=pod_name,
                    lease_duration_seconds=LEASE_DURATION_SECONDS,
                    acquire_time=datetime.now(timezone.utc),
                    renew_time=datetime.now(timezone.utc),
                ),
            )
            await loop.run_in_executor(
                None,
                lambda: coord.create_namespaced_lease(LEASE_NAMESPACE, body),
            )
            return True
        except Exception as e:
            print(f"[Lease] Failed to create lease: {e}")
            return False


async def release_lease(pod_name: str) -> None:
    """
    Explicitly release the lease on graceful shutdown so the standby can
    acquire it immediately instead of waiting for LEASE_DURATION_SECONDS.
    """
    import asyncio
    from kubernetes import client as k8s_client
    coord = _get_k8s_coordination_client()
    loop = asyncio.get_event_loop()
    try:
        lease = await loop.run_in_executor(
            None,
            lambda: coord.read_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE),
        )
        if lease.spec.holder_identity != pod_name:
            return  # we don't hold it, nothing to release
        # clear holder so standby can acquire without waiting for expiry
        lease.spec.holder_identity = None
        lease.spec.renew_time = None
        await loop.run_in_executor(
            None,
            lambda: coord.replace_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE, lease),
        )
        print(f"[Lease] {pod_name} released lease")
    except Exception as e:
        print(f"[Lease] Failed to release lease: {e}")


async def renew_lease(pod_name: str) -> bool:
    """Renew lease to signal this pod is still alive."""
    import asyncio
    coord = _get_k8s_coordination_client()
    loop = asyncio.get_event_loop()

    try:
        lease = await loop.run_in_executor(
            None,
            lambda: coord.read_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE),
        )
        if lease.spec.holder_identity != pod_name:
            return False  # we lost the lease

        lease.spec.renew_time = datetime.now(timezone.utc)
        await loop.run_in_executor(
            None,
            lambda: coord.replace_namespaced_lease(LEASE_NAME, LEASE_NAMESPACE, lease),
        )
        return True
    except Exception as e:
        print(f"[Lease] Renewal failed: {e}")
        return False


async def watch_for_lease(pod_name: str) -> None:
    """
    Standby pod loop — watch lease and acquire when it expires.
    Blocks until this pod becomes the active leader.
    """
    print(f"[Lease] {pod_name} watching for lease...")
    while True:
        acquired = await try_acquire_lease(pod_name)
        if acquired:
            print(f"[Lease] {pod_name} acquired lease — becoming active leader")
            return
        await asyncio.sleep(LEASE_CHECK_INTERVAL)


async def renew_lease_loop(pod_name: str) -> None:
    """
    Background task — active leader keeps renewing lease.
    If renewal fails (lease lost), raises to trigger shutdown.
    """
    while True:
        await asyncio.sleep(RENEW_INTERVAL_SECONDS)
        still_held = await renew_lease(pod_name)
        if not still_held:
            raise RuntimeError(f"[Lease] {pod_name} lost lease — stepping down")


# ── Failover reconciliation ────────────────────────────────────────────────────

async def reconcile_after_failover(
    leader_run_id: str,
    spawned_run_ids: list[str],
    already_collected_run_ids: set[str],
) -> list[dict]:
    """
    Called by standby pod after acquiring lease.

    Pod 2 resumes from LangGraph checkpoint which gives it spawned_run_ids
    and completed_results collected before pod 1 died.

    But sub-agents may have completed DURING the leadership gap (~15-30s).
    This function finds those newly completed results so pod 2 doesn't
    wait forever for results already written.

    Returns list of newly found result dicts to add to completed_results.
    """
    if not spawned_run_ids:
        return []

    print(f"[Failover] Reconciling {len(spawned_run_ids)} spawned runs...")

    # get current state of all spawned sub-agents from result store
    all_runs = await get_sub_agent_runs(leader_run_id)

    newly_completed_ids = [
        r["run_id"] for r in all_runs
        if r["status"] == RunStatus.COMPLETED
        and r["run_id"] not in already_collected_run_ids
        and r["run_id"] in set(spawned_run_ids)
    ]

    if not newly_completed_ids:
        print("[Failover] No new results found during leadership gap")
        return []

    new_results = await get_results_for_run_ids(newly_completed_ids)
    print(f"[Failover] Found {len(new_results)} results written during leadership gap")
    return new_results
