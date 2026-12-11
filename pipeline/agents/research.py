"""Agent 2 - Research: online evidence in, technical/market dossier out."""

from __future__ import annotations

from typing import Any

from pipeline import prompts
from pipeline.agents.base import PipelineContext
from pipeline.schemas import normalize_research
from pipeline.state import PipelineState
from pipeline.tools import collect_evidence


def run(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    directives = state.feasibility_report.get("research_directives", [])
    evidence, errors = collect_evidence(ctx.search, directives)
    for error in errors:
        state.record("research", f"search error: {error}")

    reply = ctx.llm.complete_json(
        agent="research",
        system=prompts.RESEARCH,
        user=prompts.research_user(state, evidence),
        context={"idea": state.idea, "state": state.feasibility_report},
    )
    data, warnings = normalize_research(reply)
    data["evidence"] = evidence
    data["evidence_available"] = bool(evidence)
    state.research_findings = data

    for warning in warnings:
        state.record("research", f"schema repair: {warning}")
        ctx.log("research", f"schema repair: {warning}")
    state.record(
        "research",
        f"stack={data['recommended_tech_stack']['backend']}; "
        f"{len(evidence)} search results; {len(data['references'])} references",
    )
    ctx.log("research", f"dossier ready ({len(evidence)} live results)")
    return {
        "handoff_to": data["handoff_to"],
        "evidence_count": len(evidence),
        "warnings": warnings,
    }
