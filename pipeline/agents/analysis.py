"""Agent 1 - Analysis: feasibility verdict plus research directives."""

from __future__ import annotations

from typing import Any

from pipeline import prompts
from pipeline.agents.base import PipelineContext
from pipeline.schemas import normalize_analysis
from pipeline.state import PipelineState


def run(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    reply = ctx.llm.complete_json(
        agent="analysis",
        system=prompts.ANALYSIS,
        user=prompts.analysis_user(state.idea),
        context={"idea": state.idea, "state": {}},
    )
    data, warnings = normalize_analysis(reply, state.idea)
    state.feasibility_report = data
    scope = data["mvp_scope"]
    state.idea_summary = f"{data['project_name']}: " + "; ".join(scope[:4])
    for warning in warnings:
        state.record("analysis", f"schema repair: {warning}")
        ctx.log("analysis", f"schema repair: {warning}")

    verdict = data["feasibility_verdict"]
    state.record("analysis", f"verdict={verdict}; {len(scope)} MVP features; {len(data['research_directives'])} research directives")
    ctx.log("analysis", f"{data['project_name']} -> {verdict}")
    return {
        "feasibility_verdict": verdict,
        "project_name": data["project_name"],
        "handoff_to": data["handoff_to"],
        "warnings": warnings,
    }
