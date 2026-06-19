"""
Leader spawning logic.
Handles inserting agent_runs records and creating K8s Jobs (or local tasks).
"""

import os
import uuid
from datetime import timedelta

from shared.db import insert_run, now
from shared.models import AgentRole, SUB_AGENT_TIMEOUT_SECONDS


async def spawn_sub_agent(
    run_id: str,
    task_id: str,
    thread_id: str,
    parent_run_id: str,
    task_description: str,
) -> None:
    """
    Insert agent_runs record then create K8s Job.
    DB first — if K8s fails, orphan record is cleaned up by timeout polling.
    If DB fails — no K8s Job created, clean state.
    """
    timeout_at = now() + timedelta(seconds=SUB_AGENT_TIMEOUT_SECONDS)

    # write DB record first
    await insert_run(
        run_id=run_id,
        task_id=task_id,
        thread_id=thread_id,
        agent_role=AgentRole.SUB_AGENT,
        task_description=task_description,
        parent_run_id=parent_run_id,
        timeout_at=timeout_at,
    )

    # then spawn compute
    await spawn_k8s_job(run_id, task_id, task_description, thread_id, parent_run_id)


async def get_failed_job_run_ids(run_ids: list[str]) -> list[str]:
    """
    Check K8s Job status for the given run_ids and return those whose pod
    has already failed. One API call (list by label) instead of N reads.
    """
    if not run_ids:
        return []

    from kubernetes import client as k8s_client, config as k8s_config
    import asyncio

    try:
        k8s_config.load_incluster_config()
    except Exception:
        k8s_config.load_kube_config()

    batch_v1 = k8s_client.BatchV1Api()
    namespace = os.environ.get("K8S_NAMESPACE", "research")
    loop = asyncio.get_event_loop()

    try:
        jobs = await loop.run_in_executor(
            None,
            lambda: batch_v1.list_namespaced_job(namespace, label_selector="app=sub-agent"),
        )
    except Exception as e:
        print(f"[Leader] K8s Job list failed — skipping fast-fail check: {e}")
        return []

    existing_job_names = {job.metadata.name for job in jobs.items}

    failed_job_names = {
        job.metadata.name
        for job in jobs.items
        if job.status.failed and job.status.failed > 0
    }

    return [
        run_id for run_id in run_ids
        if f"sub-agent-{run_id[:8]}" in failed_job_names          # pod exited non-zero
        or f"sub-agent-{run_id[:8]}" not in existing_job_names    # job deleted/missing
    ]


async def get_all_running_job_names(leader_run_id: str) -> list[str]:
    """
    Delete all running sub-agent K8s Jobs for a leader run.
    Returns the list of job names deleted.
    Used by the cancel endpoint — jobs are removed so no new pods start.
    """
    from kubernetes import client as k8s_client, config as k8s_config
    import asyncio

    try:
        k8s_config.load_incluster_config()
    except Exception:
        k8s_config.load_kube_config()

    batch_v1 = k8s_client.BatchV1Api()
    namespace = os.environ.get("K8S_NAMESPACE", "research")
    loop = asyncio.get_event_loop()

    try:
        jobs = await loop.run_in_executor(
            None,
            lambda: batch_v1.list_namespaced_job(
                namespace,
                label_selector=f"app=sub-agent,parent-run-id={leader_run_id[:8]}",
            ),
        )
    except Exception as e:
        print(f"[Leader] Failed to list jobs for cancel: {e}")
        return []

    deleted = []
    for job in jobs.items:
        try:
            await loop.run_in_executor(
                None,
                lambda j=job: batch_v1.delete_namespaced_job(
                    j.metadata.name, namespace,
                    body=k8s_client.V1DeleteOptions(propagation_policy="Foreground"),
                ),
            )
            deleted.append(job.metadata.name)
        except Exception as e:
            print(f"[Leader] Failed to delete job {job.metadata.name}: {e}")
    return deleted


async def spawn_k8s_job(run_id: str, task_id: str, task_description: str, thread_id: str, parent_run_id: str) -> None:
    """Spawn a K8s Job for the sub-agent."""
    await _spawn_k8s_job(run_id, task_id, task_description, thread_id, parent_run_id)


async def _spawn_k8s_job(run_id: str, task_id: str, task_description: str, thread_id: str, parent_run_id: str) -> None:
    """Create a K8s Job that runs the sub-agent container."""
    from kubernetes import client as k8s_client, config as k8s_config
    import asyncio

    try:
        k8s_config.load_incluster_config()
    except Exception:
        k8s_config.load_kube_config()

    batch_v1 = k8s_client.BatchV1Api()

    job_name = f"sub-agent-{run_id[:8]}"
    namespace = os.environ.get("K8S_NAMESPACE", "research")
    image = os.environ.get("SUB_AGENT_IMAGE", "sub-agent:latest")
    cloud_sql_proxy_image = os.environ.get("CLOUD_SQL_PROXY_IMAGE", "gcr.io/cloud-sql-connectors/cloud-sql-proxy:2")
    cloud_sql_instance = os.environ["CLOUD_SQL_INSTANCE"]

    job = k8s_client.V1Job(
        metadata=k8s_client.V1ObjectMeta(
            name=job_name,
            namespace=namespace,
            labels={"app": "sub-agent", "run-id": run_id[:8], "parent-run-id": parent_run_id[:8]},
        ),
        spec=k8s_client.V1JobSpec(
            backoff_limit=0,                          # no K8s retry — leader handles retry
            active_deadline_seconds=SUB_AGENT_TIMEOUT_SECONDS,
            template=k8s_client.V1PodTemplateSpec(
                metadata=k8s_client.V1ObjectMeta(
                    labels={"app": "sub-agent", "run-id": run_id[:8], "parent-run-id": parent_run_id[:8]},
                ),
                spec=k8s_client.V1PodSpec(
                    restart_policy="Never",
                    containers=[
                        k8s_client.V1Container(
                            name="sub-agent",
                            image=image,
                            command=["python", "-m", "sub_agent.main"],
                            env=[
                                k8s_client.V1EnvVar(name="RUN_ID",           value=run_id),
                                k8s_client.V1EnvVar(name="TASK_ID",          value=task_id),
                                k8s_client.V1EnvVar(name="THREAD_ID",        value=thread_id),
                                k8s_client.V1EnvVar(name="PARENT_RUN_ID",    value=parent_run_id),
                                k8s_client.V1EnvVar(name="TASK_DESCRIPTION", value=task_description),
                                k8s_client.V1EnvVar(
                                    name="POD_NAME",
                                    value_from=k8s_client.V1EnvVarSource(
                                        field_ref=k8s_client.V1ObjectFieldSelector(
                                            field_path="metadata.name"
                                        )
                                    ),
                                ),
                                k8s_client.V1EnvVar(
                                    name="DB_URL",
                                    value_from=k8s_client.V1EnvVarSource(
                                        secret_key_ref=k8s_client.V1SecretKeySelector(
                                            name="research-secrets", key="db-url"
                                        )
                                    ),
                                ),
                                k8s_client.V1EnvVar(
                                    name="ANTHROPIC_API_KEY",
                                    value_from=k8s_client.V1EnvVarSource(
                                        secret_key_ref=k8s_client.V1SecretKeySelector(
                                            name="research-secrets", key="anthropic-api-key"
                                        )
                                    ),
                                ),
                            ],
                            resources=k8s_client.V1ResourceRequirements(
                                requests={"cpu": "250m", "memory": "256Mi"},
                                limits={"cpu": "500m",  "memory": "512Mi"},
                            ),
                        ),
                        k8s_client.V1Container(
                            name="cloud-sql-proxy",
                            image=cloud_sql_proxy_image,
                            args=[
                                "--structured-logs",
                                "--port=5432",
                                cloud_sql_instance,
                            ],
                            env=[
                                k8s_client.V1EnvVar(
                                    name="GOOGLE_APPLICATION_CREDENTIALS",
                                    value="/secrets/service-account-key.json",
                                ),
                            ],
                            volume_mounts=[
                                k8s_client.V1VolumeMount(
                                    name="sa-key",
                                    mount_path="/secrets",
                                    read_only=True,
                                ),
                            ],
                            resources=k8s_client.V1ResourceRequirements(
                                requests={"cpu": "50m", "memory": "64Mi"},
                                limits={"cpu": "100m", "memory": "128Mi"},
                            ),
                            security_context=k8s_client.V1SecurityContext(
                                run_as_non_root=True,
                            ),
                        ),
                    ],
                    volumes=[
                        k8s_client.V1Volume(
                            name="sa-key",
                            secret=k8s_client.V1SecretVolumeSource(
                                secret_name="cloud-sql-sa-key",
                            ),
                        ),
                    ],
                )
            ),
        ),
    )

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        lambda: batch_v1.create_namespaced_job(namespace=namespace, body=job),
    )
    print(f"[Leader] Created K8s Job {job_name} for run_id={run_id}")


