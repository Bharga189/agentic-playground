"""Agent 5 - Deployment: containerise, start, health-check, expose a live URL.

Two modes:

* ``local``  - start the generated service as a background process on a free port
  and wait for ``/health``. This is a real deployment, so live validation has
  something genuine to probe.
* ``command`` - run the user-supplied deploy command (``DEPLOY_COMMAND``), e.g. a
  platform CLI, and pick the URL out of its output.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from pipeline import templates
from pipeline.agents.base import PipelineContext, python_command, stop_process
from pipeline.state import PipelineState
from pipeline.tools import free_port, tail_file, wait_for_http

_URL = re.compile(r"https?://[^\s\"'<>]+")


def _stop_previous(ctx: PipelineContext, state: PipelineState) -> None:
    proc = ctx.runtime.get("server_proc")
    if proc is not None:
        stop_process(proc)
        ctx.runtime["server_proc"] = None
        state.record("deployment", "stopped previous server instance before redeploying")
        ctx.log("deployment", "previous instance stopped (rollback before retry)")


def run(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    project = state.feasibility_report.get("project_name") or "app"
    commands = state.architecture_spec.get("build_and_run_commands", {})
    start_command = commands.get("start") or "python -m app.server --host {host} --port {port}"
    test_command = commands.get("test") or "python -m unittest discover -s tests -v"
    mode = (ctx.options.get("deploy_mode") or ctx.settings.deploy_mode or "local").lower()

    deploy_files = templates.deploy_files(
        project,
        start_command,
        test_command,
        install_command=commands.get("install", ""),
        variables=state.architecture_spec.get("environment_variables_required", []),
    )
    created, kept = templates.existing_or_generated(ctx.workspace, deploy_files)
    state.architecture_spec.setdefault("deploy_config", {})
    state.architecture_spec["deploy_config"].update(
        {"created": created, "existing": kept, "files": sorted(set(created) | set(kept))}
    )

    _stop_previous(ctx, state)
    if mode == "command":
        metadata = _deploy_with_command(state, ctx)
    else:
        metadata = _deploy_locally(state, ctx, start_command)

    metadata.update(
        {
            "environment": mode,
            "deployment_mode": mode,
            "container_files_created": created,
            "container_files_existing": kept,
            "attempt": state.attempts["deployment"],
        }
    )
    state.deployment_metadata = metadata
    state.record(
        "deployment",
        f"status={metadata['status']} environment={mode} url={metadata['live_url'] or '-'}",
    )
    ctx.log(
        "deployment",
        f"{metadata['status']}: {metadata['live_url'] or metadata['deployment_logs_summary'][:120]}",
    )
    return {"deployment_status": metadata["status"], "live_url": metadata["live_url"]}


def _deploy_locally(state: PipelineState, ctx: PipelineContext, start_command: str) -> dict[str, Any]:
    port = int(ctx.options.get("port") or free_port())
    command = python_command(templates.render_command(start_command, "127.0.0.1", port))
    log_dir = ctx.out_dir / "deployment"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"server-{state.attempts['deployment']}-{int(time.time())}.log"
    log_file = log_path.open("w", encoding="utf-8")

    try:
        proc = subprocess.Popen(
            command,
            cwd=str(ctx.workspace.root),
            shell=True,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PORT": str(port)},
            start_new_session=True,
        )
    except OSError as exc:
        log_file.close()
        return {
            "live_url": "",
            "status": "FAILED",
            "health_check_endpoint": "",
            "deployment_logs_summary": f"could not start process: {exc}",
            "rollback_command": "",
            "logs_path": str(log_path),
        }
    finally:
        log_file.close()

    ctx.runtime["server_proc"] = proc
    ctx.runtime["server_port"] = port
    ctx.runtime["server_log"] = log_path

    live_url = f"http://127.0.0.1:{port}"
    healthy, status = wait_for_http(f"{live_url}/health", timeout_s=float(ctx.options.get("deploy_timeout", 20)))
    if not healthy or proc.poll() is not None:
        log_tail = tail_file(log_path, 40)
        return {
            "live_url": "",
            "status": "FAILED",
            "health_check_endpoint": f"{live_url}/health",
            "deployment_logs_summary": (
                f"service did not become healthy (exit={proc.poll()}, last health status={status}).\n"
                f"log tail:\n{log_tail[-1500:]}"
            ),
            "rollback_command": f"kill -- -{os.getpgid(proc.pid)}",
            "logs_path": str(log_path),
            "pid": proc.pid,
            "port": port,
        }

    pgid = os.getpgid(proc.pid)
    return {
        "live_url": live_url,
        "status": "SUCCESS",
        "health_check_endpoint": f"{live_url}/health",
        "deployment_logs_summary": (
            f"local process pid={proc.pid} serving {live_url} (health HTTP {status}) after "
            f"{state.attempts['deployment']} deploy attempt(s); container config ensured: "
            f"{', '.join(created_or_kept(state))}"
        ),
        "rollback_command": f"kill -- -{pgid}",
        "logs_path": str(log_path),
        "pid": proc.pid,
        "port": port,
    }


def created_or_kept(state: PipelineState) -> list[str]:
    config = state.architecture_spec.get("deploy_config", {})
    return config.get("files", [])


def _deploy_with_command(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    command = ctx.settings.deploy_command
    if not command:
        return {
            "live_url": "",
            "status": "FAILED",
            "health_check_endpoint": "",
            "deployment_logs_summary": "DEPLOY_MODE=command but DEPLOY_COMMAND is empty",
            "rollback_command": state.deployment_metadata.get("rollback_command", ""),
            "logs_path": "",
        }
    from pipeline.tools import run_command

    result = run_command(command, ctx.workspace.root, timeout=900)
    log_dir = ctx.out_dir / "deployment"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"deploy-command-{state.attempts['deployment']}.log"
    log_path.write_text(f"$ {command}\n{result.stdout}\n{result.stderr}", encoding="utf-8")

    urls = _URL.findall(result.stdout + "\n" + result.stderr)
    live_url = urls[-1] if urls else ""
    healthy = False
    status_code = 0
    if live_url:
        healthy, status_code = wait_for_http(f"{live_url.rstrip('/')}/health", timeout_s=30)

    ok = result.ok and bool(live_url) and healthy
    return {
        "live_url": live_url if ok else "",
        "status": "SUCCESS" if ok else "FAILED",
        "health_check_endpoint": f"{live_url.rstrip('/')}/health" if live_url else "",
        "deployment_logs_summary": (
            f"deploy command exit={result.exit_code}; url={live_url or 'not found'}; health={status_code}"
        ),
        "rollback_command": ctx.options.get("rollback_command", "re-run the previous known-good deploy command"),
        "logs_path": str(log_path),
    }
