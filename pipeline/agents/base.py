"""Shared agent context and helpers."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pipeline import config
from pipeline.llm import BaseLLM
from pipeline.tools import SearchProvider, Workspace


@dataclass
class PipelineContext:
    """Everything an agent is allowed to touch, passed explicitly (no globals)."""

    llm: BaseLLM
    workspace: Workspace
    out_dir: Path
    settings: config.Settings
    options: dict[str, Any] = field(default_factory=dict)
    search: SearchProvider | None = None
    runtime: dict[str, Any] = field(default_factory=dict)
    emit: Callable[[str, str], None] = lambda agent, message: None

    def log(self, agent: str, message: str) -> None:
        self.emit(agent, message)


def python_command(command: str) -> str:
    """Run generated projects with the interpreter that runs the pipeline."""
    stripped = command.strip()
    if stripped.startswith("python3 ") or stripped.startswith("python "):
        return f"{sys.executable} {stripped.split(' ', 1)[1]}"
    return stripped


def stop_process(proc: subprocess.Popen[Any] | None) -> None:
    """Terminate a server process group started by the deployment agent."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if hasattr(proc, "pid"):
            import os
            import signal

            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
        proc.wait(timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass
