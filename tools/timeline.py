#!/usr/bin/env python3
"""
Run timeline inspector for the deep research multi-agent system.

Install:
  pip install -r tools/requirements.txt

Usage:
  python tools/timeline.py <run_id>

Configure leader URL (auto-detected from kubectl if not set):
  export LEADER_URL=http://<ip>:8080
  export K8S_NAMESPACE=research
"""

import os
import sys
import subprocess

import click
import requests

NAMESPACE = os.environ.get("K8S_NAMESPACE", "research")


# ── URL resolution ─────────────────────────────────────────────────────────────

def get_leader_url() -> str:
    if url := os.environ.get("LEADER_URL"):
        return url
    try:
        result = subprocess.run(
            ["kubectl", "get", "service", "leader-service",
             "-n", NAMESPACE, "-o", "jsonpath={.status.loadBalancer.ingress[0].ip}"],
            capture_output=True, text=True, timeout=10,
        )
        ip = result.stdout.strip()
        if ip:
            return f"http://{ip}:8080"
    except Exception:
        pass
    click.echo(
        "error: could not resolve leader URL — set LEADER_URL or ensure kubectl is configured",
        err=True,
    )
    sys.exit(1)


# ── HTTP helper ────────────────────────────────────────────────────────────────

def api(path: str):
    url = get_leader_url() + path
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.ConnectionError:
        click.echo(f"error: cannot connect to leader at {get_leader_url()}", err=True)
        sys.exit(1)
    except requests.exceptions.HTTPError as e:
        click.echo(f"error: {e.response.status_code} {e.response.text}", err=True)
        sys.exit(1)


# ── Formatting helpers ─────────────────────────────────────────────────────────

def fmt_dur(seconds) -> str:
    if seconds is None:
        return "    ?"
    s = int(seconds)
    if s < 60:
        return f" {s:3d}s"
    m, sec = divmod(s, 60)
    return f"{m}m{sec:02d}s"


def fmt_offset(seconds) -> str:
    if seconds is None:
        return "??:??"
    s = int(seconds)
    m, sec = divmod(s, 60)
    return f"{m:02d}:{sec:02d}"


# ── Command ────────────────────────────────────────────────────────────────────

@click.command()
@click.argument("run_id")
def timeline(run_id):
    """Show the execution timeline for a research run."""
    data = api(f"/timeline/{run_id}")

    status_color = {
        "completed": "green",
        "failed":    "red",
        "running":   "yellow",
    }.get(data["status"], "white")

    # ── Header ─────────────────────────────────────────────────────────────────
    click.echo()
    click.secho(f'Research: "{data["query"]}"', bold=True)
    click.echo(f'run_id  : {run_id}')
    click.secho(f'status  : {data["status"]}', fg=status_color, bold=True)
    if data["started_at"]:
        click.echo(f'started : {data["started_at"].replace("T", " ")[:19]} UTC')
    click.echo(f'duration: {fmt_dur(data["duration_seconds"]).strip()}')

    sub_agents = data["sub_agents"]
    stats      = data["stats"]

    if not sub_agents:
        click.echo("\nno sub-agents found.")
        return

    # ── Timeline table ─────────────────────────────────────────────────────────
    click.echo()
    click.secho("── TIMELINE " + "─" * 58, bold=True)
    click.echo(f"  {'TIME':>5}  {'DUR':>5}  {'CONF':4}  TASK")
    click.echo("  " + "─" * 68)

    # group by task_id preserving first-seen order
    seen_tasks: list[str] = []
    task_groups: dict[str, list] = {}
    for sa in sub_agents:
        tid = sa["task_id"]
        if tid not in task_groups:
            task_groups[tid] = []
            seen_tasks.append(tid)
        task_groups[tid].append(sa)

    for tid in seen_tasks:
        attempts = task_groups[tid]
        for i, sa in enumerate(attempts):
            offset = fmt_offset(sa["started_offset_seconds"])
            dur    = fmt_dur(sa["duration_seconds"])
            conf   = (sa["confidence"] or "-")[:4]
            task   = sa["task"][:50]
            icon   = {"completed": "✓", "failed": "✗", "running": "·"}.get(sa["status"], "?")
            color  = {"completed": "green", "failed": "red", "running": "yellow"}.get(sa["status"])

            retry_tag = f"  [retry {i}]" if i > 0 else ""
            line = f"  {offset}  {dur}  {conf:<4}  {icon} {task}{retry_tag}"
            click.secho(line, fg=color)

            if sa["status"] == "failed":
                parts = []
                if sa["failure_reason"]:
                    parts.append(sa["failure_reason"])
                if sa["failed_at_step"]:
                    parts.append(f"@ {sa['failed_at_step']}")
                if sa["error_message"]:
                    parts.append(f": {sa['error_message'][:55]}")
                if parts:
                    click.secho(f"             ✗ {' '.join(parts)}", fg="red", dim=True)

        # blank line between task groups when there were retries
        if len(attempts) > 1:
            click.echo()

    click.echo("  " + "─" * 68)

    # ── Stats footer ───────────────────────────────────────────────────────────
    click.echo()
    click.secho("── STATS " + "─" * 61, bold=True)
    click.echo(f"  unique tasks   : {stats['unique_tasks']}")

    attempts_line = f"  total attempts : {stats['total_attempts']}"
    if stats["total_retries"]:
        r = stats["total_retries"]
        attempts_line += f"  ({r} retr{'ies' if r != 1 else 'y'})"
    click.echo(attempts_line)

    if stats["total_tokens"]:
        click.echo(f"  total tokens   : {stats['total_tokens']:,}")

    if stats["avg_duration_seconds"] is not None:
        click.echo(
            f"  agent duration : "
            f"avg {fmt_dur(stats['avg_duration_seconds']).strip()}"
            f"  min {fmt_dur(stats['min_duration_seconds']).strip()}"
            f"  max {fmt_dur(stats['max_duration_seconds']).strip()}"
        )
    click.echo()


if __name__ == "__main__":
    timeline()
