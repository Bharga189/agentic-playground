"""Provider allowlist loading.

The allowlist is the only thing that decides which apps this aggregator is
allowed to talk to: signed webhook senders and real websites alike. Secrets are
read from the environment when present (``ZIPDASH_WEBHOOK_SECRET`` and so on) so
a real deployment never has to keep them in the repository; the bundled file
holds development placeholders.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "providers.json"


class ConfigError(RuntimeError):
    """The provider allowlist could not be read."""


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path or os.environ.get("PROVIDERS_CONFIG") or DEFAULT_CONFIG)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read provider allowlist at {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"provider allowlist at {config_path} must be a JSON object")

    providers: list[dict[str, Any]] = []
    for entry in raw.get("providers") or []:
        if not isinstance(entry, dict):
            continue
        provider_id = str(entry.get("id") or "").strip().lower()
        if not provider_id:
            continue
        kind = str(entry.get("kind") or "webhook").strip().lower()
        if kind not in {"webhook", "web"}:
            kind = "webhook"
        secret = os.environ.get(f"{provider_id.upper()}_WEBHOOK_SECRET") or str(
            entry.get("webhook_secret") or ""
        )
        cookies = entry.get("cookies")
        cookies = cookies if isinstance(cookies, dict) else {}
        providers.append(
            {
                "id": provider_id,
                "name": str(entry.get("name") or provider_id.title()),
                "kind": kind,
                "enabled": bool(entry.get("enabled", True)),
                "webhook_secret": secret,
                "delivery_eta_minutes": int(entry.get("delivery_eta_minutes", 20)),
                "home_url": str(entry.get("home_url") or ""),
                "search_url": str(entry.get("search_url") or ""),
                "price_pattern": str(entry.get("price_pattern") or ""),
                "currency": str(entry.get("currency") or "$"),
                "cookies": {str(name): str(value) for name, value in cookies.items()},
            }
        )
    return {
        "providers": providers,
        "webhook_tolerance_seconds": int(raw.get("webhook_tolerance_seconds", 300)),
    }
