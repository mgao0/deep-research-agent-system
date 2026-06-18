#!/usr/bin/env python3
"""
CLI for the deep research multi-agent system.

Install:
  pip install -r tools/requirements.txt

Usage:
  python tools/research.py submit "query"
  python tools/research.py status <run_id>
  python tools/research.py logs <run_id>
  python tools/research.py kill <run_id>
  python tools/research.py circuit

Configure leader URL:
  export LEADER_URL=http://35.254.16.235:8080  (default)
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

def api(method: str, path: str, **kwargs):
    leader_url = get_leader_url()
    url = f"{leader_url}{path}"
    try:
        resp = requests.request(method, url, timeout=15, **kwargs)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.ConnectionError:
        click.echo(f"error: cannot connect to leader at {leader_url}", err=True)
        sys.exit(1)
    except requests.exceptions.HTTPError as e:
        click.echo(f"error: {e.response.status_code} {e.response.text}", err=True)
        sys.exit(1)


# ── CLI group ──────────────────────────────────────────────────────────────────

@click.group()
def cli():
    """Deep research multi-agent system CLI."""
    pass


# ── submit ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument("query")
def submit(query):
    """Submit a research query and print the run_id."""
    data = api("POST", "/research", json={"query": query})
    click.echo(data["run_id"])
    click.echo(f"  hint: python tools/research.py status {data['run_id']}", err=True)


# ── status ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument("run_id")
def status(run_id):
    """Pretty-print the status of a research run."""
    data = api("GET", f"/status/{run_id}")

    total     = data["total"]     or 0
    completed = data["completed"] or 0
    failed    = data["failed"]    or 0

    # progress bar
    bar_width = 30
    filled    = int(bar_width * completed / total) if total else 0
    bar       = "█" * filled + "░" * (bar_width - filled)

    status_color = {
        "running":   "yellow",
        "completed": "green",
        "failed":    "red",
    }.get(data["status"], "white")

    click.echo(f"\nrun_id : {run_id}")
    click.secho(f"status : {data['status']}", fg=status_color, bold=True)
    click.echo(f"agents : [{bar}] {completed}/{total} completed"
               + (click.style(f"  {failed} failed", fg="red") if failed else ""))

    if data.get("sub_agents"):
        click.echo("\nsub-agents:")
        for sa in data["sub_agents"]:
            icon  = {"completed": "✓", "failed": "✗", "running": "·"}.get(sa["status"], "?")
            color = {"completed": "green", "failed": "red", "running": "yellow"}.get(sa["status"])
            line  = f"  {icon}  {sa['task'][:65]}"
            if sa.get("failure_reason"):
                line += click.style(f"  [{sa['failure_reason']}]", fg="red")
            click.secho(line, fg=color)

    if data.get("final_report"):
        click.echo("\n" + "─" * 60)
        click.secho("final report", bold=True)
        click.echo("─" * 60)
        click.echo(data["final_report"])


# ── logs ───────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument("run_id")
@click.option("--tail", default=100, show_default=True, help="Lines per source.")
def logs(run_id, tail):
    """Show leader and sub-agent logs for a run."""

    # leader logs — grep for this run's short id so output stays relevant
    click.secho(f"── leader logs (grep {run_id[:8]}) ", bold=True, nl=False)
    click.secho("─" * 30, bold=True)

    kubectl = ["kubectl", "logs", "-n", NAMESPACE,
               "-l", "app=leader-agent,role=active",
               "-c", "leader", f"--tail={tail * 3}"]
    grep    = ["grep", "--color=never", run_id[:8]]

    leader_proc = subprocess.Popen(kubectl, stdout=subprocess.PIPE)
    grep_proc   = subprocess.Popen(grep, stdin=leader_proc.stdout,
                                   stdout=subprocess.PIPE, text=True)
    leader_proc.stdout.close()
    output, _ = grep_proc.communicate()
    click.echo(output.strip() or "(no matching leader log lines)")

    # sub-agent logs — one section per agent
    data        = api("GET", f"/status/{run_id}")
    sub_agents  = data.get("sub_agents", [])

    if not sub_agents:
        click.echo("\nno sub-agents found for this run.")
        return

    click.echo("")
    click.secho(f"── sub-agent logs ({len(sub_agents)} agents) ", bold=True, nl=False)
    click.secho("─" * 25, bold=True)

    for sa in sub_agents:
        sa_id  = sa["run_id"]
        color  = {"completed": "green", "failed": "red", "running": "yellow"}.get(sa["status"])
        click.echo("")
        click.secho(f"  ▸ {sa_id[:8]}  {sa['task'][:55]}  [{sa['status']}]",
                    fg=color, bold=True)
        subprocess.run([
            "kubectl", "logs", "-n", NAMESPACE,
            "-l", f"run-id={sa_id[:8]}",
            "-c", "sub-agent", f"--tail={tail}",
        ])


# ── kill ───────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument("run_id")
@click.confirmation_option(prompt="Delete all running sub-agent jobs for this run?")
def kill(run_id):
    """Delete all running sub-agent K8s Jobs for a run."""
    data       = api("GET", f"/status/{run_id}")
    running_sa = [sa for sa in data.get("sub_agents", []) if sa["status"] == "running"]

    if not running_sa:
        click.echo("no running sub-agents to kill.")
        return

    for sa in running_sa:
        job_name = f"sub-agent-{sa['run_id'][:8]}"
        result   = subprocess.run(
            ["kubectl", "delete", "job", job_name, "-n", NAMESPACE],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            click.secho(f"  ✓ deleted {job_name}", fg="green")
        else:
            click.secho(f"  ✗ {job_name}: {result.stderr.strip()}", fg="red")


# ── circuit ────────────────────────────────────────────────────────────────────

@cli.command()
def circuit():
    """Show circuit breaker state."""
    data = api("GET", "/admin/status")
    cb   = data["circuit_breaker"]

    state = "OPEN" if cb["open"] else "CLOSED"
    color = "red"  if cb["open"] else "green"

    click.echo(f"pod    : {data['pod']} ({data['role']})")
    click.secho(f"circuit: {state}", fg=color, bold=True)
    click.echo(f"  recent service_down : {cb['recent_service_down']} / {cb['threshold']}")
    click.echo(f"  window              : {cb['window_seconds']}s")


# ── entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    cli()
