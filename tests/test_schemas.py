"""Tests for reply normalisation and deploy-file rendering."""

from __future__ import annotations

import unittest

from pipeline import templates
from pipeline.schemas import (
    SchemaError,
    normalize_analysis,
    normalize_development,
    normalize_research,
    normalize_testing,
)


class AnalysisSchemaTest(unittest.TestCase):
    def test_unknown_verdict_becomes_conditional_go_and_warns(self) -> None:
        data, warnings = normalize_analysis(
            {"mvp_scope": ["Only feature"], "feasibility_verdict": "maybe"}, "an idea"
        )
        self.assertEqual(data["feasibility_verdict"], "CONDITIONAL_GO")
        self.assertTrue(warnings)
        self.assertEqual(data["handoff_to"], "Research_Agent")

    def test_missing_scope_is_repaired(self) -> None:
        data, warnings = normalize_analysis({"feasibility_verdict": "NO_GO"}, "an idea")
        self.assertEqual(data["feasibility_verdict"], "NO_GO")
        self.assertIn("mvp_scope", " ".join(warnings))
        self.assertEqual(data["handoff_to"], "User")

    def test_non_object_reply_is_rejected(self) -> None:
        with self.assertRaises(SchemaError):
            normalize_analysis(["not", "an", "object"], "an idea")


class OtherSchemaTest(unittest.TestCase):
    def test_research_defaults_stack(self) -> None:
        data, warnings = normalize_research({})
        self.assertEqual(data["recommended_tech_stack"]["backend"], "Not specified")
        self.assertTrue(warnings)

    def test_development_requires_files(self) -> None:
        with self.assertRaises(SchemaError):
            normalize_development({"architecture_overview": "no files here"})

    def test_testing_plan_repairs_bad_enums(self) -> None:
        data, warnings = normalize_testing(
            {
                "test_scenarios": [{"id": "TC-01", "description": "d", "type": "smoke", "status": "maybe"}],
                "qa_verdict": "LGTM",
            }
        )
        self.assertEqual(data["test_scenarios"][0]["type"], "unit")
        self.assertEqual(data["test_scenarios"][0]["status"], "FAIL")
        self.assertEqual(data["qa_verdict"], "")
        self.assertTrue(warnings)


class DeployFileTest(unittest.TestCase):
    def test_placeholders_are_rendered_for_the_container(self) -> None:
        files = templates.deploy_files(
            "Reading List",
            "python -m app.server --host {host} --port {port}",
            "python -m unittest discover -s tests -t . -v",
            variables=["PORT"],
        )
        self.assertIn("--host 0.0.0.0 --port 8000", files["Dockerfile"])
        self.assertNotIn("{port}", files["Dockerfile"])
        self.assertNotIn("{host}", files["Dockerfile"])
        self.assertIn("PORT=", files[".env.example"])
        self.assertIn("reading-list", files["docker-compose.yml"])
        self.assertIn("unittest", files[".github/workflows/ci.yml"])


if __name__ == "__main__":
    unittest.main()
