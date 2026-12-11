"""Idea-to-production multi-agent pipeline.

Seven collaborating agents (analysis, research, development, testing, deployment,
live validation, documentation) share one JSON state object and are wired into a
cyclical graph: QA can send work back to development, and live validation can
request a redeploy.
"""

from pipeline.state import PipelineState
from pipeline.graph import Pipeline, PipelineOptions

__all__ = ["Pipeline", "PipelineOptions", "PipelineState"]
__version__ = "1.0.0"
