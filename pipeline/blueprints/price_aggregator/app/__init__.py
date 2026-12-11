"""Price aggregator for instant-delivery apps and live storefronts (MVP)."""

from __future__ import annotations

import os

BLUEPRINT_NAME = "Price Aggregator"


def project_name() -> str:
    """Brand shown in the UI: SERVICE_NAME, else the scaffolded name, else the blueprint name."""
    override = (os.environ.get("SERVICE_NAME") or "").strip()
    if override:
        return override
    raw = "__PROJECT_NAME__"  # replaced by the scaffold when it copies this blueprint
    if raw.startswith("__") and raw.endswith("__"):
        # The token survived, so we are running the blueprint directly.
        return BLUEPRINT_NAME
    return raw


__all__ = ["config", "project_name", "providers", "store", "views", "webapp", "webhooks"]
