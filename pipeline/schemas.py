"""Normalisation/validation of agent JSON replies.

Agents are LLM-backed, so replies are validated and repaired into the documented
shape. Every repair is reported back to the caller as a warning, which the graph
records in the run history instead of failing silently.
"""

from __future__ import annotations

import re
from typing import Any

VALID_VERDICTS = {"GO", "CONDITIONAL_GO", "NO_GO"}
VALID_QA_VERDICTS = {"APPROVED", "REJECTED"}


class SchemaError(ValueError):
    """Raised when an agent reply cannot be normalised into the contract."""


_OBJECT_CLAUSE = re.compile(
    r"\b(?:that|which)\s+(?:tracks?|manages?|organi[sz]es?|stores?|lists?|keeps? track of)\s+(.+)$",
    re.IGNORECASE,
)
_QUALIFIER = re.compile(r"\b(?:for|with|so that|in order to|to)\b", re.IGNORECASE)
_LEADING_VERBS = {
    "build", "make", "create", "design", "develop", "implement", "write", "add", "generate", "ship",
}
_STOP_WORDS = {
    "a", "an", "the", "of", "and", "or", "for", "with", "to", "that", "this", "my", "our", "me",
    "app", "application", "tool", "small", "simple", "basic", "internal", "new",
}


def project_name(idea: str, fallback: str = "Generated Project") -> str:
    """Derive a human-readable project name from the raw idea."""
    text = (idea or "").strip().rstrip(".!")
    clause = _OBJECT_CLAUSE.search(text)
    if clause:
        phrase = clause.group(1)
    else:
        qualifier = _QUALIFIER.search(text)
        phrase = text[: qualifier.start()] if qualifier else text

    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9+#'-]*", phrase)
    significant = [word for word in words if word.lower() not in _STOP_WORDS]
    while significant and significant[0].lower() in _LEADING_VERBS:
        significant.pop(0)
    if len(significant) < 2:
        # The qualifier cut left too little ("A marketplace for bikes" -> "Marketplace").
        significant = [word for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9+#'-]*", text) if word.lower() not in _STOP_WORDS]
        while significant and significant[0].lower() in _LEADING_VERBS:
            significant.pop(0)
    name = " ".join(
        word.upper() if word.isupper() and len(word) > 1 else word.capitalize() for word in significant[:5]
    ).strip()
    return (name or fallback)[:60]


def _text(value: Any, default: str = "") -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return default


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out = [_text(item) for item in value]
        return [item for item in out if item]
    return []


def _dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


# ----------------------------------------------------------------- analysis
def normalize_analysis(reply: Any, idea: str) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not isinstance(reply, dict):
        raise SchemaError("analysis reply must be a JSON object")
    recognised = {"project_name", "mvp_scope", "feasibility_verdict", "research_directives", "risk_assessment"}
    if not recognised & set(reply):
        raise SchemaError(
            f"analysis reply contained none of the expected fields (got: {sorted(reply)[:6]})"
        )

    verdict = _text(reply.get("feasibility_verdict")).upper().replace("-", "_").replace(" ", "_")
    if verdict not in VALID_VERDICTS:
        fallback = "CONDITIONAL_GO" if reply.get("mvp_scope") else "NO_GO"
        warnings.append(f"invalid feasibility_verdict {reply.get('feasibility_verdict')!r}; defaulted to {fallback}")
        verdict = fallback

    directives = []
    for raw in _dict_list(reply.get("research_directives")):
        queries = _str_list(raw.get("search_queries"))
        topic = _text(raw.get("topic"))
        if not topic and not queries:
            continue
        directives.append(
            {
                "topic": topic or queries[0],
                "search_queries": queries or [topic],
                "expected_outcome": _text(raw.get("expected_outcome"), "Actionable implementation detail"),
            }
        )

    mvp_scope = _str_list(reply.get("mvp_scope"))
    if not mvp_scope:
        warnings.append("empty mvp_scope; only the core health/read path will be built")
        mvp_scope = ["Core read path", "Health endpoint"]

    data = {
        "project_name": _text(reply.get("project_name"), project_name(idea)),
        "mvp_scope": mvp_scope,
        "feasibility_verdict": verdict,
        "risk_assessment": _str_list(reply.get("risk_assessment")),
        "research_directives": directives or [
            {
                "topic": "Implementation stack",
                "search_queries": [f"{mvp_scope[0]} web app framework 2026"],
                "expected_outcome": "Recommended stack with stable versions",
            }
        ],
        "handoff_to": "Research_Agent" if verdict != "NO_GO" else "User",
    }
    return data, warnings


# ----------------------------------------------------------------- research
def normalize_research(reply: Any) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not isinstance(reply, dict):
        raise SchemaError("research reply must be a JSON object")

    stack = _as_dict(reply.get("recommended_tech_stack"))
    if not stack:
        warnings.append("missing recommended_tech_stack; using the project default stack")
    external = []
    for api in _dict_list(stack.get("external_apis")):
        name = _text(api.get("name"))
        if name:
            external.append(
                {
                    "name": name,
                    "docs_url": _text(api.get("docs_url")),
                    "auth_type": _text(api.get("auth_type"), "unknown"),
                }
            )
    data = {
        "recommended_tech_stack": {
            "frontend": _text(stack.get("frontend"), "Not specified"),
            "backend": _text(stack.get("backend"), "Not specified"),
            "database": _text(stack.get("database"), "Not specified"),
            "external_apis": external,
        },
        "implementation_guidelines": _str_list(reply.get("implementation_guidelines")),
        "competitor_insights": _str_list(reply.get("competitor_insights")),
        "references": _str_list(reply.get("references")),
        "handoff_to": "Development_Agent",
    }
    return data, warnings


# --------------------------------------------------------------- development
def normalize_development(reply: Any) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not isinstance(reply, dict):
        raise SchemaError("development reply must be a JSON object")

    files: list[dict[str, str]] = []
    for raw in _dict_list(reply.get("files")):
        path = _text(raw.get("path")).lstrip("/")
        content = raw.get("content")
        if not path or not isinstance(content, str):
            continue
        files.append({"path": path, "content": content})
    if not files:
        raise SchemaError("development reply contained no writable files")

    commands = _as_dict(reply.get("build_and_run_commands"))
    data = {
        "architecture_overview": _text(reply.get("architecture_overview"), "Generated application"),
        "files_created_or_modified": [item["path"] for item in files],
        "environment_variables_required": _str_list(reply.get("environment_variables_required")),
        "build_and_run_commands": {
            "install": _text(commands.get("install")),
            "build": _text(commands.get("build")),
            "start": _text(commands.get("start"), "python -m app.server --host 127.0.0.1 --port {port}"),
            "test": _text(commands.get("test"), "python -m unittest discover -s tests -t . -v"),
        },
        "handoff_to": "Testing_Agent",
    }
    if not data["build_and_run_commands"]["test"]:
        warnings.append("no test command supplied; defaulted to unittest discovery")
    data["files"] = files
    return data, warnings


# -------------------------------------------------------------------- testing
def normalize_testing(reply: Any) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not isinstance(reply, dict):
        raise SchemaError("testing reply must be a JSON object")

    scenarios = []
    for index, raw in enumerate(_dict_list(reply.get("test_scenarios")), start=1):
        status = _text(raw.get("status")).upper()
        kind = _text(raw.get("type")).lower()
        scenarios.append(
            {
                "id": _text(raw.get("id"), f"TC-{index:02d}"),
                "description": _text(raw.get("description"), "Unnamed test scenario"),
                "type": kind if kind in {"unit", "integration", "e2e"} else "unit",
                "status": status if status in {"PASS", "FAIL"} else "FAIL",
            }
        )
    if not scenarios:
        warnings.append("test plan contained no scenarios; execution result is the only gate")

    bugs = []
    for raw in _dict_list(reply.get("bugs_found")):
        severity = _text(raw.get("severity"), "medium").lower()
        bugs.append(
            {
                "severity": severity if severity in {"high", "medium", "low"} else "medium",
                "description": _text(raw.get("description"), "Unspecified bug"),
                "reproduction_steps": _text(raw.get("reproduction_steps"), "Run the test suite"),
            }
        )

    verdict = _text(reply.get("qa_verdict")).upper()
    if verdict not in VALID_QA_VERDICTS:
        warnings.append("invalid qa_verdict; derived later from the executed test suite")
        verdict = ""

    test_files = [
        {"path": _text(raw.get("path")).lstrip("/"), "content": raw.get("content")}
        for raw in _dict_list(reply.get("test_files"))
        if _text(raw.get("path")) and isinstance(raw.get("content"), str)
    ]

    data = {
        "test_scenarios": scenarios,
        "test_coverage_summary": _text(reply.get("test_coverage_summary")),
        "bugs_found": bugs,
        "qa_verdict": verdict,
        "handoff_to": "Deployment_Agent",
    }
    if test_files:
        data["test_files"] = test_files
    return data, warnings
