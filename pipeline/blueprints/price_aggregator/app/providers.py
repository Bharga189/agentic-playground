"""The configured provider allowlist and the parallel price search.

A search asks every *enabled and connected* app at the same time and merges the
answers into one ranked list. Webhook apps answer from the catalogue pushed to
:mod:`app.webhooks`; website apps (Amazon, Flipkart) are fetched live through
:mod:`app.webapp`. One app being slow or down never fails the page.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from app import webapp
from app.store import Store


class ProviderRegistry:
    """The allowlist: which apps this deployment may use, and how to reach them."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._providers = {
            str(entry["id"]).lower(): entry for entry in config.get("providers", [])
        }
        self.tolerance_seconds = int(config.get("webhook_tolerance_seconds", 300))

    def all(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self._providers.values()]

    def get(self, provider_id: str) -> dict[str, Any] | None:
        entry = self._providers.get((provider_id or "").lower())
        return dict(entry) if entry else None

    def is_configured(self, provider_id: str) -> bool:
        return (provider_id or "").lower() in self._providers

    def is_enabled(self, provider_id: str) -> bool:
        entry = self.get(provider_id)
        return bool(entry and entry["enabled"])

    def kind(self, provider_id: str) -> str:
        entry = self.get(provider_id)
        return str(entry["kind"]) if entry else ""

    def is_web(self, provider_id: str) -> bool:
        return self.kind(provider_id) == "web" and bool(self.home_url(provider_id))

    def home_url(self, provider_id: str) -> str:
        entry = self.get(provider_id)
        return str(entry.get("home_url") or "") if entry else ""

    def has_search_url(self, provider_id: str) -> bool:
        entry = self.get(provider_id)
        return bool(entry and entry.get("search_url"))

    def enabled_ids(self) -> list[str]:
        return [pid for pid, entry in self._providers.items() if entry["enabled"]]

    def webhook_ids(self) -> list[str]:
        return [
            pid for pid, entry in self._providers.items() if entry["enabled"] and entry["kind"] != "web"
        ]

    def secret(self, provider_id: str) -> str:
        entry = self.get(provider_id)
        return str(entry["webhook_secret"]) if entry else ""

    def name(self, provider_id: str) -> str:
        entry = self.get(provider_id)
        return str(entry["name"]) if entry else provider_id

    def eta_minutes(self, provider_id: str) -> int:
        entry = self.get(provider_id)
        return int(entry["delivery_eta_minutes"]) if entry else 20

    def currency(self, provider_id: str) -> str:
        entry = self.get(provider_id)
        return str(entry.get("currency") or "$") if entry else "$"


def rows_for(
    registry: ProviderRegistry,
    store: Store,
    provider_id: str,
    query: str,
) -> list[dict[str, Any]]:
    """Ask one app for its offers: signed catalogue for webhook apps, live site for web apps."""
    entry = registry.get(provider_id)
    if entry is None:
        return []
    if entry["kind"] == "web":
        return webapp.search(entry, query)
    return store.search([provider_id], query)


def search_all(
    registry: ProviderRegistry,
    store: Store,
    provider_ids: list[str],
    query: str,
    timeout_s: float = 2.0,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Query every allowed provider concurrently; return (ranked rows, errors)."""
    active = [pid for pid in provider_ids if registry.is_enabled(pid)]
    rows: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    if not active or not (query or "").strip():
        return rows, errors

    with ThreadPoolExecutor(max_workers=min(8, len(active))) as pool:
        futures = {pool.submit(rows_for, registry, store, pid, query): pid for pid in active}
        for future in as_completed(futures):
            provider_id = futures[future]
            try:
                rows.extend(future.result(timeout=timeout_s))
            except Exception as exc:  # a single app failing must not fail the page
                errors[provider_id] = str(exc)

    rows.sort(key=lambda row: (row["price_cents"], row["provider_id"]))
    return rows, errors
