"""Price aggregator service.

Apps come in two kinds, both declared in ``providers.json``. ``webhook`` apps
push signed price snapshots to us; ``web`` apps (Amazon, Flipkart) are real
websites that we fetch on demand, render read-only inside this app, and scan for
prices. One search fans out across every app the signed-in user has connected
and renders all offers on one page.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

from app import project_name, webapp, webhooks
from app.config import ConfigError, load_config
from app.providers import ProviderRegistry, search_all
from app.store import Store, StoreError
from app.views import error_page, index_page, login_page, order_page, render_page, results_page

SERVICE_NAME = project_name()
COOKIE_NAME = "sid"
SESSION_MAX_AGE = 8 * 60 * 60
MAX_BODY_BYTES = 1_000_000
MAX_ITEM_NAME = 200

store = Store()
try:
    registry = ProviderRegistry(load_config())
except ConfigError as exc:  # pragma: no cover - startup misconfiguration
    raise SystemExit(f"cannot start {SERVICE_NAME}: {exc}") from exc
_started_at = time.time()


class AggregatorHandler(BaseHTTPRequestHandler):
    server_version = "PriceAggregator/1.0"
    protocol_version = "HTTP/1.1"

    # -------------------------------------------------------------- responses
    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _send_html(self, status: int, markup: str) -> None:
        self._send(status, markup.encode("utf-8"), "text/html; charset=utf-8")

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        extra = {"Location": location}
        if cookie is not None:
            extra["Set-Cookie"] = cookie
        self._send(303, b"", "text/plain; charset=utf-8", extra)

    def _set_session_cookie(self, token: str) -> str:
        return f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_MAX_AGE}"

    # ------------------------------------------------------------------- auth
    def _token(self) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for chunk in raw.split(";"):
            name, _, value = chunk.strip().partition("=")
            if name == COOKIE_NAME and value:
                return value
        return None

    def _user(self) -> str | None:
        return store.session_user(self._token())

    # ------------------------------------------------------------------ bodies
    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise webhooks.WebhookError(413, "request body is too large")
        return self.rfile.read(length)

    def _form(self) -> dict[str, str]:
        raw = self._read_body().decode("utf-8", errors="replace")
        return {key: values[-1] for key, values in parse_qs(raw, keep_blank_values=True).items()}

    def _json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        return self._decode_json(raw)

    @staticmethod
    def _decode_json(raw: bytes) -> Any:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise webhooks.WebhookError(400, "body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise webhooks.WebhookError(400, "body must be a JSON object")
        return payload

    # ------------------------------------------------------------------ shared
    def _cards(self, user: str | None) -> list[dict[str, Any]]:
        connected = store.connected(user) if user else set()
        return [
            {
                "id": entry["id"],
                "name": entry["name"],
                "kind": entry["kind"],
                "enabled": entry["enabled"],
                "connected": entry["id"] in connected,
                "eta_minutes": entry["delivery_eta_minutes"],
                "items": store.offer_count(entry["id"]),
                "updated_at": store.updated_at(entry["id"]),
                "home_url": entry.get("home_url") or "",
                "search_url": entry.get("search_url") or "",
            }
            for entry in registry.all()
        ]

    def _items_payload(self) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        for item in store.list_items():
            # Tracked items report the signed catalogues only; live website scans
            # happen in the search view where the user expects to wait for them.
            offers, _errors = search_all(registry, store, registry.webhook_ids(), item["name"])
            best = offers[0] if offers else None
            payload.append(
                {
                    **item,
                    "offers": len(offers),
                    "best_offer": (
                        {
                            "provider_id": best["provider_id"],
                            "provider_name": registry.name(best["provider_id"]),
                            "sku": best["sku"],
                            "price_cents": best["price_cents"],
                        }
                        if best
                        else None
                    ),
                }
            )
        return payload

    # -------------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        params = parse_qs(parsed.query)
        user = self._user()

        if not parts:
            self._send_html(200, index_page(user, self._cards(user), store.list_items()))
            return
        if parts == ["health"]:
            enabled = registry.enabled_ids()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": SERVICE_NAME,
                    "uptime_s": round(time.time() - _started_at, 3),
                    "providers_configured": len(registry.all()),
                    "providers_enabled": len(enabled),
                    "providers_web": sum(1 for pid in enabled if registry.kind(pid) == "web"),
                    "offers": sum(store.offer_count(pid) for pid in enabled),
                    "tracked_items": len(store.list_items()),
                },
            )
            return
        if parts == ["login"]:
            self._send_html(200, login_page())
            return
        if parts == ["logout"]:
            store.close_session(self._token())
            self._redirect("/", cookie=f"{COOKIE_NAME}=; Path=/; Max-Age=0")
            return
        if parts == ["search"]:
            self._handle_search(user, (params.get("q") or [""])[0])
            return
        if len(parts) == 3 and parts[0] == "providers" and parts[2] == "frame":
            self._handle_frame(parts[1])
            return
        if len(parts) == 3 and parts[0] == "providers" and parts[2] == "render":
            self._handle_render_page(user, parts[1], (params.get("q") or [""])[0])
            return
        if len(parts) == 2 and parts[0] == "orders":
            self._handle_order_page(user, parts[1])
            return
        if parts == ["api", "items"]:
            self._send_json(200, {"items": self._items_payload()})
            return
        if len(parts) == 3 and parts[:2] == ["api", "items"] and parts[2].isdigit():
            item = store.get_item(int(parts[2]))
            if item is None:
                self._send_json(404, {"error": f"item {parts[2]} not found"})
                return
            self._send_json(200, {"item": item})
            return
        if parts == ["providers"]:
            self._send_json(200, {"providers": self._cards(user)})
            return
        self._send_json(404, {"error": "not found", "path": parsed.path})

    def _handle_search(self, user: str | None, query: str) -> None:
        if user is None:
            self._redirect("/login")
            return
        query = (query or "").strip()
        if not query:
            self._send_html(400, error_page(400, "Type an item to compare prices.", user))
            return
        connected = sorted(store.connected(user))
        rows, errors = search_all(registry, store, connected, query)
        answered = {row["provider_id"] for row in rows}
        quiet = [
            registry.name(pid)
            for pid in connected
            if registry.is_enabled(pid) and pid not in answered and pid not in errors
        ]
        self._send_html(200, results_page(query, rows, registry, errors, user, quiet))

    def _handle_order_page(self, user: str | None, order_id: str) -> None:
        if user is None:
            self._redirect("/login")
            return
        order = store.get_order(order_id)
        if order is None or order["email"] != user:
            self._send_html(404, error_page(404, f"Order {order_id} was not found.", user))
            return
        self._send_html(200, order_page(order, registry, user))

    # ------------------------------------------------------------- website apps
    def _handle_render_page(self, user: str | None, provider_id: str, query: str) -> None:
        if user is None:
            self._redirect("/login")
            return
        entry = registry.get(provider_id)
        if entry is None:
            self._send_html(
                404, error_page(404, f"{provider_id} is not in the configured allowlist.", user)
            )
            return
        if entry["kind"] != "web" or not entry.get("home_url"):
            self._send_html(
                404,
                error_page(
                    404,
                    f"{registry.name(provider_id)} is a webhook app and has no site to render.",
                    user,
                ),
            )
            return
        frame = f"/providers/{provider_id}/frame"
        query = (query or "").strip()
        if query and entry.get("search_url"):
            frame += "?q=" + quote_plus(query)
        self._send_html(
            200, render_page(entry, frame, bool(entry.get("search_url")), query, user)
        )

    def _handle_frame(self, provider_id: str) -> None:
        """Proxy a real page into the iframe: read-only, no scripts, no cookies."""
        user = self._user()
        if user is None:
            self._send_json(401, {"error": "sign in to view an app"})
            return
        entry = registry.get(provider_id)
        if entry is None or entry["kind"] != "web":
            self._send_json(404, {"error": f"{provider_id} is not a website app"})
            return
        query = (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
        try:
            target = webapp.page_url(entry, query)
            body, final_url, _content_type = webapp.fetch(target)
        except webapp.WebAppError as exc:
            self._send_html(exc.status, error_page(exc.status, exc.message, user))
            return
        self._send(
            200,
            webapp.rendered_html(body, final_url),
            "text/html; charset=utf-8",
            {
                "Content-Security-Policy": (
                    "default-src * data: blob:; script-src 'none'; object-src 'none'; "
                    "style-src * 'unsafe-inline'"
                ),
                "X-Frame-Options": "SAMEORIGIN",
                "Cache-Control": "no-store",
            },
        )

    # ------------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802 - http.server API
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        user = self._user()
        try:
            if parts == ["login"]:
                self._handle_login()
                return
            if parts == ["orders"]:
                self._handle_order_create(user)
                return
            if len(parts) == 3 and parts[0] == "providers" and parts[2] in {"connect", "disconnect"}:
                self._handle_connection(user, parts[1], parts[2])
                return
            if parts == ["api", "items"]:
                self._handle_item_create()
                return
            if len(parts) == 3 and parts[0] == "webhooks" and parts[2] == "prices":
                self._handle_price_webhook(parts[1])
                return
            if len(parts) == 3 and parts[0] == "webhooks" and parts[2] == "orders":
                self._handle_order_webhook(parts[1])
                return
        except webhooks.WebhookError as exc:
            self._send_json(exc.status, {"error": exc.message})
            return
        self._send_json(404, {"error": "not found", "path": parsed.path})

    def _handle_login(self) -> None:
        form = self._form()
        email = (form.get("email") or "").strip().lower()
        password = form.get("password") or ""
        if not store.authenticate(email, password):
            self._send_html(401, login_page("Those credentials do not match a known account."))
            return
        token = store.open_session(email)
        self._redirect("/", cookie=self._set_session_cookie(token))

    def _handle_connection(self, user: str | None, provider_id: str, action: str) -> None:
        if user is None:
            self._redirect("/login")
            return
        provider_id = provider_id.lower()
        if not registry.is_configured(provider_id):
            self._send_html(404, error_page(404, f"{provider_id} is not in the configured allowlist.", user))
            return
        if not registry.is_enabled(provider_id):
            self._send_html(403, error_page(403, f"{registry.name(provider_id)} is disabled in the allowlist.", user))
            return
        if action == "connect":
            store.connect(user, provider_id)
        else:
            store.disconnect(user, provider_id)
        self._redirect("/")

    def _handle_order_create(self, user: str | None) -> None:
        if user is None:
            self._redirect("/login")
            return
        content_type = (self.headers.get("Content-Type") or "").lower()
        data = self._json_body() if "application/json" in content_type else self._form()
        choice = str(data.get("choice") or "")
        provider_id, _, remainder = choice.partition("|")
        sku, _, price = remainder.partition("|")
        if not provider_id or not sku:
            self._send_html(400, error_page(400, "Choose an offer before placing the order.", user))
            return
        try:
            expected = int(price) if price.strip() else None
        except ValueError:
            expected = None
        try:
            order = store.create_order(user, provider_id, sku, expected)
        except StoreError as exc:
            self._send_html(exc.status, error_page(exc.status, exc.message, user))
            return
        self._redirect(f"/orders/{order['id']}")

    def _handle_item_create(self) -> None:
        payload = self._json_body()
        name = str(payload.get("name") or "").strip()
        if not name:
            self._send_json(400, {"error": "name is required and must be a non-empty string"})
            return
        if len(name) > MAX_ITEM_NAME:
            self._send_json(400, {"error": f"name must be at most {MAX_ITEM_NAME} characters"})
            return
        self._send_json(201, {"item": store.create_item(name)})

    def _allowed_provider(self, provider_id: str) -> str | None:
        provider_id = provider_id.lower()
        if not registry.is_configured(provider_id):
            self._send_json(403, {"error": f"{provider_id} is not in the configured allowlist"})
            return None
        if not registry.is_enabled(provider_id):
            self._send_json(403, {"error": f"{registry.name(provider_id)} is disabled in the allowlist"})
            return None
        return provider_id

    def _handle_price_webhook(self, provider_id: str) -> None:
        raw = self._read_body()
        provider_id = self._allowed_provider(provider_id) or ""
        if not provider_id:
            return
        webhooks.verify(
            registry.secret(provider_id),
            raw,
            self.headers.get("X-Signature"),
            self.headers.get("X-Timestamp"),
            registry.tolerance_seconds,
        )
        offers = webhooks.parse_price_snapshot(self._decode_json(raw))
        count = store.replace_catalog(provider_id, offers)
        self._send_json(202, {"accepted": True, "provider": provider_id, "items": count})

    def _handle_order_webhook(self, provider_id: str) -> None:
        raw = self._read_body()
        provider_id = self._allowed_provider(provider_id) or ""
        if not provider_id:
            return
        webhooks.verify(
            registry.secret(provider_id),
            raw,
            self.headers.get("X-Signature"),
            self.headers.get("X-Timestamp"),
            registry.tolerance_seconds,
        )
        order_id, status, eta = webhooks.parse_order_event(self._decode_json(raw))
        order = store.get_order(order_id)
        if order is None:
            self._send_json(404, {"error": f"order {order_id} is not known"})
            return
        if order["provider_id"] != provider_id:
            self._send_json(409, {"error": f"order {order_id} belongs to {order['provider_id']}"})
            return
        updated = store.update_order(order_id, status, eta)
        self._send_json(202, {"accepted": True, "order": updated})

    # ----------------------------------------------------------------- DELETE
    def do_DELETE(self) -> None:  # noqa: N802 - http.server API
        parts = [part for part in urlparse(self.path).path.split("/") if part]
        if len(parts) == 3 and parts[:2] == ["api", "items"] and parts[2].isdigit():
            if store.delete_item(int(parts[2])):
                self._send(204, b"", "application/json")
                return
            self._send_json(404, {"error": f"item {parts[2]} not found"})
            return
        self._send_json(404, {"error": "not found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def create_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), AggregatorHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Run {SERVICE_NAME}")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port)
    print(f"{SERVICE_NAME} listening on http://{args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
