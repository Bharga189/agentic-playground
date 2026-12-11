"""Deterministic offline fixtures used by MockLLM.

These are what make `--llm mock` a real end-to-end demo: the reasoning agents
return plausible contracts, while the development/testing/deployment/validation
agents do genuine work against a real generated app.
"""

from __future__ import annotations

from typing import Any

from pipeline.schemas import project_name


def mock_response(agent: str, idea: str = "", state: dict[str, Any] | None = None) -> dict[str, Any]:
    if agent == "analysis":
        return _analysis(idea)
    if agent == "research":
        return _research(idea)
    if agent == "testing":
        return _testing(state or {})
    return {"handoff_to": "next"}


def _analysis(idea: str) -> dict[str, Any]:
    name = project_name(idea)
    return {
        "project_name": name,
        "mvp_scope": [
            "Serve a health endpoint for uptime monitoring",
            "List and read the primary records over a JSON API",
            "Create records through a validated POST endpoint",
            "Render a server-side HTML index page",
        ],
        "feasibility_verdict": "GO",
        "risk_assessment": [
            "In-memory storage loses data on restart; a database is required before real traffic",
            "No authentication in the MVP, so write endpoints must not be exposed publicly as-is",
            "No rate limiting yet; add one before opening the API to third parties",
        ],
        "research_directives": [
            {
                "topic": "HTTP service stack",
                "search_queries": [
                    "python stdlib http.server production readiness 2026",
                    "minimal python web framework comparison 2026",
                ],
                "expected_outcome": "A stack that runs with no third-party dependencies",
            },
            {
                "topic": "Deployment target",
                "search_queries": ["containerize python http server healthcheck dockerfile"],
                "expected_outcome": "Dockerfile and health check configuration",
            },
        ],
        "handoff_to": "Research_Agent",
    }


def _research(idea: str) -> dict[str, Any]:
    return {
        "recommended_tech_stack": {
            "frontend": "Server-rendered HTML emitted by the Python service (no build step)",
            "backend": "Python 3 standard library (http.server.ThreadingHTTPServer)",
            "database": "In-process store for the MVP, PostgreSQL behind the same interface next",
            "external_apis": [],
        },
        "implementation_guidelines": [
            "Keep the service dependency-free so CI and the container image stay reproducible",
            "Expose /health with a JSON body so the deployment and validation agents can poll it",
            "Validate every write payload and return 400 with a machine-readable error",
            "Read configuration (host, port) from CLI flags or environment variables, never hardcode it",
            "Keep the storage layer behind small functions so swapping in PostgreSQL is a one-file change",
        ],
        "competitor_insights": [
            "Comparable tools ship a single binary or container plus a health endpoint; onboarding friction is the differentiator",
            "Most competitors gate the useful export behind a paid tier, which the MVP deliberately keeps open",
        ],
        "references": [
            "https://docs.python.org/3/library/http.server.html",
            "https://docs.python.org/3/howto/urllib2.html",
        ],
        "handoff_to": "Development_Agent",
    }


def _testing(state: dict[str, Any]) -> dict[str, Any]:
    scope = state.get("mvp_scope") or [
        "Health endpoint",
        "List and read records",
        "Create records",
        "Index page",
    ]
    scenarios = [
        {"id": "TC-01", "description": "Health endpoint returns 200 with status ok", "type": "integration", "status": "PASS"},
        {"id": "TC-02", "description": "Collection endpoint returns a JSON list", "type": "integration", "status": "PASS"},
        {"id": "TC-03", "description": "Creating a record returns 201 and the record is readable", "type": "e2e", "status": "PASS"},
        {"id": "TC-04", "description": "Invalid write payload is rejected with 400", "type": "unit", "status": "PASS"},
        {"id": "TC-05", "description": "Unknown route returns 404", "type": "unit", "status": "PASS"},
        {"id": "TC-06", "description": "Index page renders HTML", "type": "e2e", "status": "PASS"},
    ]
    return {
        "test_scenarios": scenarios,
        "test_coverage_summary": (
            "Happy paths, validation failure, and unknown-route handling are covered for: "
            + "; ".join(scope[:4])
        ),
        "bugs_found": [],
        "qa_verdict": "APPROVED",
        "handoff_to": "Deployment_Agent",
    }
