"""Agent 4 - Testing & QA: plan the scenarios, then actually run the suite."""

from __future__ import annotations

import re
from typing import Any

from pipeline import prompts
from pipeline.agents.base import PipelineContext, python_command
from pipeline.schemas import normalize_testing
from pipeline.state import PipelineState
from pipeline.tools import run_command

_RAN = re.compile(r"Ran (\d+) tests? in ([\d.]+)s")
_FAILURE_LINE = re.compile(r"^(FAIL|ERROR):\s+(\S+)", re.MULTILINE)


def _parse_unittest(output: str) -> dict[str, Any]:
    ran = _RAN.search(output)
    fails = _FAILURE_LINE.findall(output)
    return {
        "tests_run": int(ran.group(1)) if ran else None,
        "failures": [f"{kind}: {name}" for kind, name in fails],
    }


def run(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    commands = state.architecture_spec.get("build_and_run_commands", {})
    test_command = ctx.options.get("test_command") or commands.get("test") or "python -m unittest discover -s tests -t . -v"

    reply = ctx.llm.complete_json(
        agent="testing",
        system=prompts.TESTING,
        user=prompts.testing_user(state),
        context={
            "idea": state.idea,
            "state": {"mvp_scope": state.feasibility_report.get("mvp_scope", [])},
        },
    )
    plan, warnings = normalize_testing(reply)
    for test_file in plan.pop("test_files", []):
        ctx.workspace.write(test_file["path"], test_file["content"])
        state.record("testing", f"added test file {test_file['path']}")

    result = run_command(python_command(test_command), ctx.workspace.root, timeout=600)
    log_path = ctx.out_dir / "qa.log"
    log_path.write_text(
        f"$ {result.command}\nexit={result.exit_code}\n\n{result.stdout}\n{result.stderr}",
        encoding="utf-8",
    )
    parsed = _parse_unittest(result.stdout + result.stderr)
    execution = {
        **parsed,
        "command": result.command,
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
        "duration_s": round(result.duration_s, 2),
        "log_file": str(log_path),
        "output_tail": result.tail(30),
    }

    bugs = list(plan["bugs_found"])
    if not result.ok:
        # Deterministic routing: a red suite always rejects, even if the model said APPROVED.
        for scenario in plan["test_scenarios"]:
            scenario["status"] = "FAIL"
        if not any(bug["severity"] == "high" for bug in bugs):
            bugs.insert(
                0,
                {
                    "severity": "high",
                    "description": "Test suite is failing" if not result.timed_out else "Test suite timed out",
                    "reproduction_steps": (
                        f"cd {ctx.workspace.root} && {result.command}\n\n"
                        f"Last output:\n{result.tail(30)}"
                    ),
                },
            )

    verdict = "APPROVED" if result.ok and not any(bug["severity"] == "high" for bug in bugs) else "REJECTED"
    coverage = plan["test_coverage_summary"]
    if parsed["tests_run"] is not None:
        coverage = f"{parsed['tests_run']} automated tests executed. {coverage}".strip()

    state.test_scenarios_and_results = {
        "test_scenarios": plan["test_scenarios"],
        "test_coverage_summary": coverage,
        "bugs_found": bugs,
        "execution": execution,
        "qa_verdict": verdict,
        "handoff_to": "Deployment_Agent" if verdict == "APPROVED" else "Development_Agent",
    }
    state.record(
        "testing",
        f"verdict={verdict}; exit={result.exit_code}; tests={parsed['tests_run']}; {len(bugs)} bugs",
    )
    if verdict == "APPROVED":
        ctx.log("testing", f"APPROVED ({parsed['tests_run']} tests, {result.duration_s:.2f}s)")
    else:
        ctx.log("testing", f"REJECTED - routing back to development ({result.exit_code=})")
    return {
        "qa_verdict": verdict,
        "handoff_to": state.test_scenarios_and_results["handoff_to"],
        "tests_run": parsed["tests_run"],
        "bugs": len(bugs),
        "warnings": warnings,
    }
