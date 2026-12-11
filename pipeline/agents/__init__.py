"""Agent modules, one per stage of the pipeline."""

from pipeline.agents import (
    analysis,
    deployment,
    development,
    documentation,
    live_validation,
    research,
    testing,
)

AGENTS = {
    "analysis": analysis.run,
    "research": research.run,
    "development": development.run,
    "testing": testing.run,
    "deployment": deployment.run,
    "live_validation": live_validation.run,
    "documentation": documentation.run,
}

__all__ = [
    "AGENTS",
    "analysis",
    "research",
    "development",
    "testing",
    "deployment",
    "live_validation",
    "documentation",
]
