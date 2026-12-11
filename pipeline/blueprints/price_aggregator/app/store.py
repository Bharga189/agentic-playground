"""In-memory state: provider catalogues, users, sessions, tracked items, orders.

Everything lives in one lock-guarded object. The structures mirror what a
database-backed version would persist, so the HTTP layer does not change when
this is swapped for PostgreSQL.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from typing import Any

SESSION_TTL_SECONDS = 8 * 60 * 60
DEMO_EMAIL = "demo@shop.test"
DEMO_PASSWORD = "hunter2!"


def _hash(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


class StoreError(Exception):
    """A request the store refuses, carrying the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Store:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    # --------------------------------------------------------------- lifecycle
    def reset(self) -> None:
        with self._lock:
            self.catalog: dict[str, dict[str, dict[str, Any]]] = {}
            self.catalog_updated: dict[str, float] = {}
            self.users: dict[str, dict[str, str]] = {
                DEMO_EMAIL: {"salt": "demo-salt", "password_hash": _hash(DEMO_PASSWORD, "demo-salt")}
            }
            self.connections: dict[str, set[str]] = {DEMO_EMAIL: set()}
            self.sessions: dict[str, dict[str, Any]] = {}
            self.orders: dict[str, dict[str, Any]] = {}
            self.items: dict[int, dict[str, Any]] = {}
            self._next_item_id = 1

    # -------------------------------------------------------------------- users
    def authenticate(self, email: str, password: str) -> bool:
        with self._lock:
            user = self.users.get((email or "").strip().lower())
            if user is None:
                return False
            return _hash(password or "", user["salt"]) == user["password_hash"]

    def open_session(self, email: str) -> str:
        token = secrets.token_hex(16)
        with self._lock:
            self.sessions[token] = {
                "email": email,
                "expires_at": time.time() + SESSION_TTL_SECONDS,
            }
        return token

    def session_user(self, token: str | None) -> str | None:
        if not token:
            return None
        with self._lock:
            session = self.sessions.get(token)
            if session is None:
                return None
            if session["expires_at"] < time.time():
                self.sessions.pop(token, None)
                return None
            return str(session["email"])

    def close_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self.sessions.pop(token, None)

    # ------------------------------------------------------------ connections
    def connect(self, email: str, provider_id: str) -> None:
        with self._lock:
            self.connections.setdefault(email, set()).add(provider_id)

    def disconnect(self, email: str, provider_id: str) -> None:
        with self._lock:
            self.connections.setdefault(email, set()).discard(provider_id)

    def connected(self, email: str) -> set[str]:
        with self._lock:
            return set(self.connections.get(email, set()))

    # ------------------------------------------------------------------ catalog
    def replace_catalog(self, provider_id: str, offers: list[dict[str, Any]]) -> int:
        with self._lock:
            self.catalog[provider_id] = {offer["sku"]: dict(offer) for offer in offers}
            self.catalog_updated[provider_id] = time.time()
            return len(self.catalog[provider_id])

    def offer_count(self, provider_id: str) -> int:
        with self._lock:
            return len(self.catalog.get(provider_id, {}))

    def updated_at(self, provider_id: str) -> float:
        with self._lock:
            return float(self.catalog_updated.get(provider_id, 0.0))

    def offer(self, provider_id: str, sku: str) -> dict[str, Any] | None:
        with self._lock:
            found = self.catalog.get(provider_id, {}).get(sku)
            return dict(found) if found else None

    def search(self, provider_ids: list[str], query: str) -> list[dict[str, Any]]:
        needle = (query or "").strip().lower()
        if not needle:
            return []
        rows: list[dict[str, Any]] = []
        with self._lock:
            for provider_id in provider_ids:
                updated = self.catalog_updated.get(provider_id, 0.0)
                for offer in self.catalog.get(provider_id, {}).values():
                    if needle in offer["name"].lower() or needle in offer["sku"].lower():
                        rows.append(
                            {
                                "provider_id": provider_id,
                                "sku": offer["sku"],
                                "name": offer["name"],
                                "price_cents": int(offer["price_cents"]),
                                "in_stock": bool(offer.get("in_stock", True)),
                                "updated_at": updated,
                            }
                        )
        rows.sort(key=lambda row: (row["price_cents"], row["provider_id"]))
        return rows

    # ------------------------------------------------------------ tracked items
    def create_item(self, name: str) -> dict[str, Any]:
        name = (name or "").strip()
        with self._lock:
            item = {"id": self._next_item_id, "name": name, "created_at": time.time()}
            self.items[item["id"]] = item
            self._next_item_id += 1
            return dict(item)

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in sorted(self.items.values(), key=lambda entry: entry["id"])]

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            item = self.items.get(item_id)
            return dict(item) if item else None

    def delete_item(self, item_id: int) -> bool:
        with self._lock:
            return self.items.pop(item_id, None) is not None

    # ------------------------------------------------------------------- orders
    def create_order(
        self,
        email: str,
        provider_id: str,
        sku: str,
        expected_price_cents: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if provider_id not in self.connections.get(email, set()):
                raise StoreError(403, f"{provider_id} is not connected to your account")
            offer = self.catalog.get(provider_id, {}).get(sku)
            if offer is None:
                raise StoreError(404, f"{sku} is no longer offered by {provider_id}")
            if not offer.get("in_stock", True):
                raise StoreError(409, f"{offer['name']} is out of stock at {provider_id}")
            if expected_price_cents is not None and int(expected_price_cents) != int(offer["price_cents"]):
                raise StoreError(
                    409,
                    f"price changed to {int(offer['price_cents'])} cents since you searched; search again",
                )
            order = {
                "id": "ORD-" + secrets.token_hex(4).upper(),
                "email": email,
                "provider_id": provider_id,
                "sku": sku,
                "name": offer["name"],
                "price_cents": int(offer["price_cents"]),
                "status": "PLACED",
                "created_at": time.time(),
                "updated_at": time.time(),
                "eta_minutes": None,
            }
            self.orders[order["id"]] = order
            return dict(order)

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            order = self.orders.get((order_id or "").upper())
            return dict(order) if order else None

    def update_order(self, order_id: str, status: str, eta_minutes: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            order = self.orders.get((order_id or "").upper())
            if order is None:
                return None
            order["status"] = status
            if eta_minutes is not None:
                order["eta_minutes"] = int(eta_minutes)
            order["updated_at"] = time.time()
            return dict(order)
