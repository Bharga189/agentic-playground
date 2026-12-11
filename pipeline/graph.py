"""Cyclical orchestration graph over the seven agents."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pipeline import config
from pipeline.agents import AGENTS
from pipeline.agents.base import PipelineContext, stop_process
from pipeline.llm import BaseLLM, LLMError, build_llm
from pipeline.schemas import SchemaError
from pipeline.state import PipelineState, utc_now
from pipeline.tools import Workspace, build_search_provider

Approval = Callable[[str, PipelineState], bool]
EventHandler = Callable[[str, str], None]


@dataclass
class PipelineOptions:
    """Knobs for a single run (mirrors the CLI flags)."""

    out_dir: str | Path = "runs/latest"
    deploy_mode: str | None = None
    max_attempts: int = 3
    port: int | None = None
    test_command: str | None = None
    auto_approve: bool = True
    keep_server: bool = False
    offline_scaffold: bool = False
    blueprint: str | None = None
    max_latency_ms: int = 2000
    deploy_timeout: float = 20.0

    def agent_options(self) -> dict[str, Any]:
        return {
            "offline_scaffold": self.offline_scaffold,
            "blueprint": self.blueprint,
            "deploy_mode": self.deploy_mode,
            "port": self.port,
            "test_command": self.test_command,
            "max_latency_ms": self.max_latency_ms,
            "deploy_timeout": self.deploy_timeout,
        }


class Pipeline:
    """Runs analysis -> research -> (dev <-> qa) -> (deploy <-> validate) -> docs."""

    def __init__(
        self,
        llm: BaseLLM | None = None,
        options: PipelineOptions | None = None,
        settings: config.Settings | None = None,
        approval: Approval | None = None,
        on_event: EventHandler | None = None,
    ) -> None:
        self.settings = settings or config.Settings()
        self.options = options or PipelineOptions(max_attempts=self.settings.max_attempts)
        self.llm = llm or build_llm(None, self.settings)
        self.approval = approval
        self.on_event = on_event or (lambda agent, message: None)

    # ------------------------------------------------------------------ public
    def run(self, idea: str) -> PipelineState:
        idea = (idea or "").strip()
        if not idea:
            raise ValueError("an idea is required to start the pipeline")

        out_dir = Path(self.options.out_dir).resolve()
        workspace = Workspace(out_dir / "workspace")
        state = PipelineState(
            idea=idea,
            workspace=str(workspace.root),
            max_attempts=self.options.max_attempts,
        )

        def emit(agent: str, message: str) -> None:
            self.on_event(agent, message)
            self._append_event(out_dir, state, agent, message)

        ctx = PipelineContext(
            llm=self.llm,
            workspace=workspace,
            out_dir=out_dir,
            settings=self.settings,
            options=self.options.agent_options(),
            search=build_search_provider(self.settings.tavily_key),
            emit=emit,
        )

        emit("pipeline", f"run {state.run_id} started (llm={getattr(self.llm, 'name', 'custom')}, out={out_dir})")
        state.record("pipeline", f"started; llm={getattr(self.llm, 'name', 'custom')}")
        self._save(state, out_dir)

        next_agent: str | None = "analysis"
        while next_agent:
            state.current_agent = next_agent
            state.attempts[next_agent] = state.attempts.get(next_agent, 0) + 1
            emit(next_agent, f"started (attempt {state.attempts[next_agent]})")
            try:
                result = AGENTS[next_agent](state, ctx)
            except (SchemaError, LLMError) as exc:
                state.status = "failed"
                state.record(next_agent, f"error: {exc}")
                emit(next_agent, f"error: {exc}")
                next_agent = None
                break
            state.record(next_agent, json.dumps(result, default=str)[:1500])
            self._save(state, out_dir)
            next_agent = self._route(next_agent, state, result, emit)

        if state.status == "running":
            state.status = "failed"
        state.current_agent = ""
        state.finished_at = utc_now()
        state.record("pipeline", f"finished with status={state.status}")

        if not self.options.keep_server:
            stop_process(ctx.runtime.get("server_proc"))
            ctx.runtime["server_proc"] = None
        else:
            emit("deployment", f"leaving deployment running at {state.deployment_metadata.get('live_url', '')}")

        self._save(state, out_dir)
        emit("pipeline", f"status={state.status}; state saved to {out_dir / 'state.json'}")
        return state

    # ----------------------------------------------------------------- routing
    def _route(
        self,
        agent: str,
        state: PipelineState,
        result: dict[str, Any],
        emit: EventHandler,
    ) -> str | None:
        if agent == "analysis":
            if result.get("feasibility_verdict") == "NO_GO" or result.get("handoff_to") == "User":
                emit("analysis", "NO_GO - returning the idea to the user for a pivot")
                state.status = "halted_needs_user"
                return None
            if not self._approve("post_analysis", state, emit):
                state.status = "halted_needs_user"
                return None
            return "research"

        if agent == "research":
            return "development"

        if agent == "development":
            return "testing"

        if agent == "testing":
            if result.get("qa_verdict") == "APPROVED":
                if not self._approve("pre_deployment", state, emit):
                    state.status = "halted_needs_user"
                    return None
                return "deployment"
            if state.attempts.get("development", 0) >= state.max_attempts:
                emit("pipeline", f"QA still failing after {state.attempts['development']} development rounds - stopping")
                state.status = "failed_max_dev_attempts"
                return None
            return "development"

        if agent == "deployment":
            if result.get("deployment_status") == "SUCCESS":
                return "live_validation"
            if state.attempts.get("deployment", 0) >= state.max_attempts:
                emit("deployment", f"deployment failed {state.attempts['deployment']} times - stopping")
                state.status = "failed_deployment"
                return None
            return "deployment"

        if agent == "live_validation":
            if result.get("validation_status") == "PASSED":
                return "documentation"
            if state.attempts.get("deployment", 0) >= state.max_attempts:
                emit("live_validation", "live validation failed and deployment attempts are exhausted")
                state.status = "failed_live_validation"
                return None
            emit("live_validation", "requesting rollback + redeploy from the deployment agent")
            return "deployment"

        if agent == "documentation":
            state.final_handover_summary = str(result.get("final_handover_summary", ""))
            state.status = "completed"
            return None

        raise RuntimeError(f"no route defined for agent {agent!r}")

    # ------------------------------------------------------------------ helpers
    def _approve(self, stage: str, state: PipelineState, emit: EventHandler) -> bool:
        if self.options.auto_approve or self.approval is None:
            state.hitl_decisions.append({"stage": stage, "approved": True, "mode": "auto"})
            return True
        try:
            approved = bool(self.approval(stage, state))
        except (EOFError, KeyboardInterrupt):
            approved = False
        state.hitl_decisions.append({"stage": stage, "approved": approved, "mode": "interactive"})
        state.record("hitl", f"{stage}: {'approved' if approved else 'rejected'} by human")
        emit("hitl", f"{stage} {'approved' if approved else 'rejected'}")
        return approved

    @staticmethod
    def _save(state: PipelineState, out_dir: Path) -> None:
        state.save(out_dir)

    @staticmethod
    def _append_event(out_dir: Path, state: PipelineState, agent: str, message: str) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": utc_now(), "run": state.run_id, "agent": agent, "message": message})
        with (out_dir / "events.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
