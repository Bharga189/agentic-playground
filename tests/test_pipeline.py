"""End-to-end tests for the orchestration graph (offline, no credentials needed)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pipeline.graph import Pipeline, PipelineOptions
from pipeline.llm import MockLLM

IDEA = "Build a small internal tool that tracks team reading list items"
DOC_SET = {"README.md", "docs/ARCHITECTURE.md", "docs/API_AND_TESTING.md", "docs/DEPLOYMENT_RUNBOOK.md"}
CONTRACT_KEYS = {
    "idea_summary",
    "feasibility_report",
    "research_findings",
    "architecture_spec",
    "codebase_repo_or_files",
    "test_scenarios_and_results",
    "deployment_metadata",
    "live_validation_report",
    "documentation_artifacts",
}


class PipelineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name) / "run"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def pipeline(self, approval=None, **options) -> Pipeline:
        options.setdefault("max_attempts", 2)
        return Pipeline(
            llm=MockLLM(),
            options=PipelineOptions(out_dir=self.out, **options),
            approval=approval,
        )

    # -- happy path ------------------------------------------------------
    def test_full_run_deploys_validates_and_documents(self) -> None:
        state = self.pipeline().run(IDEA)

        self.assertEqual(state.status, "completed")
        self.assertEqual(state.feasibility_report["feasibility_verdict"], "GO")
        self.assertEqual(state.test_scenarios_and_results["qa_verdict"], "APPROVED")
        self.assertEqual(state.test_scenarios_and_results["execution"]["exit_code"], 0)
        self.assertEqual(state.live_validation_report["validation_status"], "PASSED")
        self.assertEqual(state.live_validation_report["ui_smoke_test_result"], "PASS")
        self.assertIn("127.0.0.1", state.deployment_metadata["live_url"])
        self.assertEqual(state.deployment_metadata["status"], "SUCCESS")
        self.assertIn("Dockerfile", state.codebase_repo_or_files)

        workspace = Path(state.workspace)
        self.assertEqual({item["filename"] for item in state.documentation_artifacts}, DOC_SET)
        for name in DOC_SET:
            self.assertTrue((workspace / name).is_file(), name)
        self.assertIn(state.deployment_metadata["live_url"], (workspace / "README.md").read_text())
        self.assertIn("```mermaid", (workspace / "docs/ARCHITECTURE.md").read_text())
        self.assertIn("rollback", (workspace / "docs/DEPLOYMENT_RUNBOOK.md").read_text().lower())

        shared = json.loads((self.out / "shared_state.json").read_text())
        self.assertEqual(set(shared), CONTRACT_KEYS)
        self.assertTrue((self.out / "state.json").is_file())
        self.assertTrue((self.out / "events.log").is_file())

    # -- QA -> development loop -----------------------------------------
    def test_failing_suite_routes_back_to_development_then_escalates(self) -> None:
        state = self.pipeline(test_command='python -c "import sys; sys.exit(1)"').run(IDEA)

        self.assertEqual(state.status, "failed_max_dev_attempts")
        self.assertEqual(state.attempts["development"], 2)
        self.assertEqual(state.test_scenarios_and_results["qa_verdict"], "REJECTED")
        self.assertTrue(state.test_scenarios_and_results["bugs_found"])
        self.assertEqual(state.test_scenarios_and_results["bugs_found"][0]["severity"], "high")
        self.assertEqual(state.deployment_metadata["live_url"], "")
        self.assertEqual(state.attempts.get("deployment", 0), 0)

    # -- NO_GO short-circuit --------------------------------------------
    def test_no_go_stops_before_research(self) -> None:
        class NoGoLLM(MockLLM):
            def complete_json(self, *, agent, system, user, context=None):
                payload = super().complete_json(agent=agent, system=system, user=user, context=context)
                if agent == "analysis":
                    payload["feasibility_verdict"] = "NO_GO"
                return payload

        state = Pipeline(llm=NoGoLLM(), options=PipelineOptions(out_dir=self.out)).run(IDEA)

        self.assertEqual(state.status, "halted_needs_user")
        self.assertEqual(state.attempts.get("research", 0), 0)
        self.assertEqual(state.feasibility_report["handoff_to"], "User")
        self.assertEqual(state.deployment_metadata["live_url"], "")

    # -- human in the loop ----------------------------------------------
    def test_hitl_rejection_before_deployment_halts(self) -> None:
        stages: list[str] = []

        def approval(stage: str, state) -> bool:
            stages.append(stage)
            return stage == "post_analysis"

        state = self.pipeline(approval=approval, auto_approve=False).run(IDEA)

        self.assertEqual(stages, ["post_analysis", "pre_deployment"])
        self.assertEqual(state.status, "halted_needs_user")
        self.assertEqual(state.attempts.get("deployment", 0), 0)
        self.assertEqual(state.deployment_metadata["live_url"], "")
        self.assertFalse(state.hitl_decisions[-1]["approved"])

    # -- LLM contract errors are contained -------------------------------
    def test_invalid_agent_reply_fails_the_run_cleanly(self) -> None:
        class BrokenLLM(MockLLM):
            def complete_json(self, *, agent, system, user, context=None):
                return {"unexpected": True}

        state = Pipeline(llm=BrokenLLM(), options=PipelineOptions(out_dir=self.out)).run(IDEA)

        self.assertEqual(state.status, "failed")
        self.assertEqual(state.current_agent, "")
        self.assertTrue(any("error:" in entry["message"] for entry in state.history))


if __name__ == "__main__":
    unittest.main()
