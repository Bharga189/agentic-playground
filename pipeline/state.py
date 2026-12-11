"""Shared state passed between agents.

The nine documented handoff fields are kept exactly as specified in the design
document; orchestration-only bookkeeping lives in separate fields and is never
included in the documented contract (see :meth:`PipelineState.contract`).
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    """ISO-8601 timestamp with second precision, in UTC."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _deployment_metadata() -> dict[str, Any]:
    return {
        "live_url": "",
        "environment": "",
        "status": "",
        "health_check_endpoint": "",
        "deployment_logs_summary": "",
        "rollback_command": "",
    }


@dataclass
class PipelineState:
    """One mutable object every agent reads from and appends to."""

    # --- documented handoff contract -------------------------------------
    idea_summary: str = ""
    feasibility_report: dict[str, Any] = field(default_factory=dict)
    research_findings: dict[str, Any] = field(default_factory=dict)
    architecture_spec: dict[str, Any] = field(default_factory=dict)
    codebase_repo_or_files: list[str] = field(default_factory=list)
    test_scenarios_and_results: dict[str, Any] = field(default_factory=dict)
    deployment_metadata: dict[str, Any] = field(default_factory=_deployment_metadata)
    live_validation_report: dict[str, Any] = field(default_factory=dict)
    documentation_artifacts: list[dict[str, str]] = field(default_factory=list)

    # --- orchestration bookkeeping ---------------------------------------
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    idea: str = ""
    workspace: str = ""
    max_attempts: int = 3
    attempts: dict[str, int] = field(
        default_factory=lambda: {"development": 0, "testing": 0, "deployment": 0, "live_validation": 0}
    )
    hitl_decisions: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    current_agent: str = ""
    final_handover_summary: str = ""
    status: str = "running"
    started_at: str = field(default_factory=utc_now)
    finished_at: str = ""

    # ---------------------------------------------------------------- utils
    def record(self, agent: str, message: str) -> None:
        self.history.append({"at": utc_now(), "agent": agent, "message": message})

    @property
    def attempts_left(self) -> dict[str, int]:
        return {stage: max(0, self.max_attempts - used) for stage, used in self.attempts.items()}

    def contract(self) -> dict[str, Any]:
        """The documented shared-state object, and nothing else."""
        return {
            "idea_summary": self.idea_summary,
            "feasibility_report": self.feasibility_report,
            "research_findings": self.research_findings,
            "architecture_spec": self.architecture_spec,
            "codebase_repo_or_files": self.codebase_repo_or_files,
            "test_scenarios_and_results": self.test_scenarios_and_results,
            "deployment_metadata": self.deployment_metadata,
            "live_validation_report": self.live_validation_report,
            "documentation_artifacts": self.documentation_artifacts,
        }

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def summary(self) -> str:
        """Compact plain-text view handed to agents as context."""
        report = self.feasibility_report or {}
        return json.dumps(
            {
                "idea": self.idea,
                "project_name": report.get("project_name", ""),
                "mvp_scope": report.get("mvp_scope", []),
                "verdict": report.get("feasibility_verdict", ""),
                "attempts": self.attempts,
                "run_id": self.run_id,
            },
            indent=2,
        )

    def save(self, out_dir: str | Path) -> Path:
        """Persist both the full object and the documented contract."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "state.json").write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        (out / "shared_state.json").write_text(json.dumps(self.contract(), indent=2), encoding="utf-8")
        return out / "state.json"
