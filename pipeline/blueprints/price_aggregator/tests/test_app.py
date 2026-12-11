"""End-to-end tests: real HTTP against a live server, signed webhooks included."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

from app import webapp, webhooks
from app.server import create_server, registry, store

DEMO_EMAIL = "demo@shop.test"
DEMO_PASSWORD = "hunter2!"
MILK = {"sku": "MILK-1L", "name": "Whole Milk 1L", "price_cents": 420}
BREAD = {"sku": "BREAD-400", "name": "Sourdough Bread 400g", "price_cents": 310}

FAKE_SITE_HTML = """<!doctype html>
<html><head><title>FakeMart search</title></head>
<body>
  <div class="filter">Price: Min $1</div>
  <div class="result"><a href="/milk">Whole Milk 1L</a><span class="price">$3.75</span></div>
  <div class="result"><a href="/bread">Sourdough Bread 400g</a><span class="price">$2.95</span></div>
</body></html>"""


class FakeSite:
    """A local stand-in for a real storefront so web-app tests never touch the internet."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            body = FAKE_SITE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


# The interstitial Amazon's bot management serves: the client must POST the token
# back together with the arithmetic proof of work it asks for (500 + 127 here).
CHALLENGE_HTML = """<!doctype html>
<html><head><title>&nbsp;</title>
<script> var i = 500; var j = i + Number("12" + "7"); </script></head>
<body><script>
function triggerInterstitialChallenge() {
  var data = JSON.parse('{"reload": true}');
  xhr.send(JSON.stringify({"bm-verify": "tok-1", "pow": j}));
}
</script></body></html>"""


class ChallengeSite:
    """A storefront that gates its results behind a bot challenge, like Amazon does."""

    def __init__(self) -> None:
        site = self
        self.gets = 0
        self.posts = 0
        self.last_cookie = ""

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                site.gets += 1
                site.last_cookie = self.headers.get("Cookie", "")
                body = FAKE_SITE_HTML if "bv=1" in site.last_cookie else CHALLENGE_HTML
                payload = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                site.posts += 1
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    verdict = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    verdict = {}
                if verdict.get("bm-verify") != "tok-1" or verdict.get("pow") != 627:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = json.dumps({"reload": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Set-Cookie", "bv=1; Path=/")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class Client:
    """Minimal cookie-aware HTTP client."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.cookie = ""
        self.last_headers: dict[str, str] = {}

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        request_headers = dict(headers or {})
        payload = raw
        if payload is None and body is not None:
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        if self.cookie:
            request_headers["Cookie"] = self.cookie
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        data = response.read().decode("utf-8", errors="replace")
        self.last_headers = {name.lower(): value for name, value in response.getheaders()}
        for name, value in response.getheaders():
            if name.lower() == "set-cookie":
                self.cookie = value.split(";", 1)[0]
        status = response.status
        connection.close()
        return status, data

    def form(self, path: str, data: dict[str, str]) -> tuple[int, str]:
        return self.request(
            "POST",
            path,
            raw=urlencode(data).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )


class ServerTest(unittest.TestCase):
    """Shared live server plus cookie-aware client and webhook helpers."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = create_server("127.0.0.1", 0)
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        store.reset()
        self.client = Client(self.port)

    # ------------------------------------------------------------------ helpers
    def sign_in(self) -> None:
        status, _ = self.client.form("/login", {"email": DEMO_EMAIL, "password": DEMO_PASSWORD})
        self.assertEqual(status, 303, "demo credentials should sign in")

    def connect(self, *provider_ids: str) -> None:
        for provider_id in provider_ids:
            status, _ = self.client.form(f"/providers/{provider_id}/connect", {})
            self.assertEqual(status, 303)

    def push_prices(
        self,
        provider_id: str,
        items: list[dict],
        timestamp: int | None = None,
        secret: str | None = None,
        client: Client | None = None,
    ) -> tuple[int, str]:
        sender = client or Client(self.port)
        raw = json.dumps({"items": items}).encode("utf-8")
        stamp = str(int(time.time() if timestamp is None else timestamp))
        key = registry.secret(provider_id) if secret is None else secret
        return sender.request(
            "POST",
            f"/webhooks/{provider_id}/prices",
            raw=raw,
            headers={
                "Content-Type": "application/json",
                "X-Timestamp": stamp,
                "X-Signature": "sha256=" + webhooks.sign(key, raw, stamp),
            },
        )

    def place_order(self, provider_id: str, sku: str, price_cents: int) -> tuple[int, str]:
        return self.client.form("/orders", {"choice": f"{provider_id}|{sku}|{price_cents}"})


class AggregatorTest(ServerTest):
    """Webhook apps, sessions, orders and the JSON API."""

    # -------------------------------------------------------------------- tests
    def test_health_reports_allowlist(self) -> None:
        status, body = self.client.request("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["providers_configured"], 5)
        self.assertEqual(payload["providers_enabled"], 4)
        self.assertEqual(payload["providers_web"], 2, "Amazon and Flipkart are website apps")

    def test_index_renders_html_and_every_configured_app(self) -> None:
        status, body = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", self.client.last_headers["content-type"])
        for name in ("ZipDash", "QuickCart", "FreshNow", "Amazon", "Flipkart"):
            self.assertIn(name, body)

    def test_search_requires_sign_in(self) -> None:
        status, _ = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 303)
        self.assertEqual(self.client.last_headers["location"], "/login")

    def test_login_rejects_wrong_password(self) -> None:
        status, _ = self.client.form("/login", {"email": DEMO_EMAIL, "password": "wrong"})
        self.assertEqual(status, 401)
        status, _ = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 303, "a failed login must not create a session")

    def test_sign_in_then_sign_out(self) -> None:
        self.sign_in()
        status, _ = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 200)
        status, _ = self.client.request("GET", "/logout")
        self.assertEqual(status, 303)
        status, _ = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 303)

    def test_webhook_accepts_signed_snapshot(self) -> None:
        status, body = self.push_prices("zipdash", [MILK, BREAD])
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body)["items"], 2)
        self.assertEqual(store.offer_count("zipdash"), 2)

    def test_webhook_rejects_bad_signature(self) -> None:
        status, _ = self.push_prices("zipdash", [MILK], secret="not-the-secret")
        self.assertEqual(status, 401)
        self.assertEqual(store.offer_count("zipdash"), 0)

    def test_webhook_rejects_replayed_timestamp(self) -> None:
        status, _ = self.push_prices("zipdash", [MILK], timestamp=int(time.time()) - 3600)
        self.assertEqual(status, 401)
        self.assertEqual(store.offer_count("zipdash"), 0)

    def test_webhook_rejects_disabled_and_unknown_apps(self) -> None:
        disabled, _ = self.push_prices("freshnow", [MILK])
        self.assertEqual(disabled, 403, "a disabled app must never inject prices")
        unknown, _ = self.push_prices("ghostmart", [MILK])
        self.assertEqual(unknown, 403)

    def test_webhook_rejects_malformed_payload(self) -> None:
        status, _ = self.push_prices("zipdash", [{"sku": "X"}])
        self.assertEqual(status, 400)

    def test_search_returns_every_connected_app_on_one_page(self) -> None:
        self.sign_in()
        self.connect("zipdash", "quickcart")
        self.push_prices("zipdash", [MILK])
        self.push_prices("quickcart", [{**MILK, "price_cents": 399}])

        status, body = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 200)
        self.assertIn("ZipDash", body)
        self.assertIn("QuickCart", body)
        self.assertIn("$3.99", body)
        self.assertIn("$4.20", body)
        self.assertLess(body.index("$3.99"), body.index("$4.20"), "offers must be ranked by price")

    def test_search_skips_apps_the_user_has_not_connected(self) -> None:
        self.sign_in()
        self.connect("zipdash")
        self.push_prices("zipdash", [MILK])
        self.push_prices("quickcart", [{**MILK, "price_cents": 399}])

        status, body = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 200)
        self.assertIn("ZipDash", body)
        self.assertNotIn("QuickCart", body)

    def test_search_without_query_is_rejected(self) -> None:
        self.sign_in()
        status, _ = self.client.request("GET", "/search?q=")
        self.assertEqual(status, 400)

    def test_disabled_app_cannot_be_connected(self) -> None:
        self.sign_in()
        status, _ = self.client.form("/providers/freshnow/connect", {})
        self.assertEqual(status, 403)

    def test_connect_and_disconnect(self) -> None:
        self.sign_in()
        self.connect("zipdash")
        status, body = self.client.request("GET", "/providers")
        self.assertEqual(status, 200)
        by_id = {entry["id"]: entry for entry in json.loads(body)["providers"]}
        self.assertTrue(by_id["zipdash"]["connected"])

        status, _ = self.client.form("/providers/zipdash/disconnect", {})
        self.assertEqual(status, 303)
        _, body = self.client.request("GET", "/providers")
        by_id = {entry["id"]: entry for entry in json.loads(body)["providers"]}
        self.assertFalse(by_id["zipdash"]["connected"])

    def test_order_is_placed_with_the_chosen_app(self) -> None:
        self.sign_in()
        self.connect("zipdash")
        self.push_prices("zipdash", [MILK])

        status, _ = self.place_order("zipdash", "MILK-1L", 420)
        self.assertEqual(status, 303)
        location = self.client.last_headers["location"]
        self.assertRegex(location, r"^/orders/ORD-[0-9A-F]{8}$")

        status, page = self.client.request("GET", location)
        self.assertEqual(status, 200)
        self.assertIn("PLACED", page)
        self.assertIn("ZipDash", page)
        self.assertIn("$4.20", page)

    def test_order_is_rejected_for_an_unconnected_app(self) -> None:
        self.sign_in()
        self.push_prices("zipdash", [MILK])
        status, _ = self.place_order("zipdash", "MILK-1L", 420)
        self.assertEqual(status, 403)

    def test_order_is_rejected_when_the_price_changed(self) -> None:
        self.sign_in()
        self.connect("zipdash")
        self.push_prices("zipdash", [MILK])
        status, page = self.place_order("zipdash", "MILK-1L", 100)
        self.assertEqual(status, 409)
        self.assertIn("price changed", page)

    def test_order_event_webhook_updates_status(self) -> None:
        self.sign_in()
        self.connect("zipdash")
        self.push_prices("zipdash", [MILK])
        self.place_order("zipdash", "MILK-1L", 420)
        order_id = next(iter(store.orders))

        raw = json.dumps({"order_id": order_id, "status": "OUT_FOR_DELIVERY", "eta_minutes": 6}).encode()
        stamp = str(int(time.time()))
        status, body = Client(self.port).request(
            "POST",
            "/webhooks/zipdash/orders",
            raw=raw,
            headers={
                "Content-Type": "application/json",
                "X-Timestamp": stamp,
                "X-Signature": "sha256=" + webhooks.sign(registry.secret("zipdash"), raw, stamp),
            },
        )
        self.assertEqual(status, 202, body)

        status, page = self.client.request("GET", f"/orders/{order_id}")
        self.assertEqual(status, 200)
        self.assertIn("OUT_FOR_DELIVERY", page)
        self.assertIn("~6 minutes", page)

    def test_order_event_from_the_wrong_app_is_rejected(self) -> None:
        self.sign_in()
        self.connect("zipdash", "quickcart")
        self.push_prices("zipdash", [MILK])
        self.place_order("zipdash", "MILK-1L", 420)
        order_id = next(iter(store.orders))

        raw = json.dumps({"order_id": order_id, "status": "DELIVERED"}).encode()
        stamp = str(int(time.time()))
        status, _ = Client(self.port).request(
            "POST",
            "/webhooks/quickcart/orders",
            raw=raw,
            headers={
                "Content-Type": "application/json",
                "X-Timestamp": stamp,
                "X-Signature": "sha256=" + webhooks.sign(registry.secret("quickcart"), raw, stamp),
            },
        )
        self.assertEqual(status, 409)

    def test_tracked_items_api_round_trip(self) -> None:
        status, body = self.client.request("POST", "/api/items", body={"name": "Whole Milk 1L"})
        self.assertEqual(status, 201)
        item = json.loads(body)["item"]
        self.assertEqual(item["name"], "Whole Milk 1L")

        status, body = self.client.request("GET", "/api/items")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["items"]), 1)

        status, body = self.client.request("GET", f"/api/items/{item['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["item"]["id"], item["id"])

        status, _ = self.client.request("DELETE", f"/api/items/{item['id']}")
        self.assertEqual(status, 204)
        status, _ = self.client.request("GET", f"/api/items/{item['id']}")
        self.assertEqual(status, 404)

    def test_items_api_reports_the_best_offer(self) -> None:
        self.push_prices("zipdash", [MILK])
        self.push_prices("quickcart", [{**MILK, "price_cents": 399}])
        self.client.request("POST", "/api/items", body={"name": "Whole Milk 1L"})
        status, body = self.client.request("GET", "/api/items")
        self.assertEqual(status, 200)
        best = json.loads(body)["items"][0]["best_offer"]
        self.assertEqual(best["provider_id"], "quickcart")
        self.assertEqual(best["price_cents"], 399)


class WebsiteAppTest(ServerTest):
    """Website apps: rendered inside the app and searched together with webhook apps."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
        self.addCleanup(os.environ.pop, "ALLOW_PRIVATE_HOSTS", None)
        self.addCleanup(webapp.clear_cache)
        self.site = FakeSite()
        self.addCleanup(self.site.close)

    def register_web_app(self, provider_id: str = "fakemart", base_url: str | None = None) -> str:
        base = base_url or self.site.base_url
        registry._providers[provider_id] = {
            "id": provider_id,
            "name": "FakeMart",
            "kind": "web",
            "enabled": True,
            "webhook_secret": "",
            "delivery_eta_minutes": 30,
            "home_url": base + "/",
            "search_url": base + "/search?q={query}",
            "price_pattern": r"\$([0-9][0-9,]*\.[0-9]{2})",
            "currency": "$",
        }
        self.addCleanup(registry._providers.pop, provider_id, None)
        return provider_id

    def test_website_app_is_searched_together_with_webhook_apps(self) -> None:
        provider_id = self.register_web_app()
        self.sign_in()
        self.connect(provider_id, "zipdash")
        self.push_prices("zipdash", [MILK])

        status, body = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 200)
        self.assertIn("FakeMart", body)
        self.assertIn("ZipDash", body)
        self.assertIn("$3.75", body, "the live site's price should be extracted")
        self.assertIn("$4.20", body)
        self.assertLess(body.index("$3.75"), body.index("$4.20"), "all apps are ranked together")
        self.assertNotIn("$2.95", body, "results that do not match the query are dropped")
        self.assertIn(f'href="{self.site.base_url}/search?q=milk"', body, "web offers link to the real page")

    def test_website_app_renders_inside_the_app(self) -> None:
        provider_id = self.register_web_app()
        self.sign_in()

        status, page = self.client.request("GET", f"/providers/{provider_id}/render")
        self.assertEqual(status, 200)
        self.assertIn(f"/providers/{provider_id}/frame", page)
        self.assertIn("<iframe", page)
        self.assertIn('sandbox="allow-forms allow-popups"', page)

        status, frame = self.client.request("GET", f"/providers/{provider_id}/frame")
        self.assertEqual(status, 200)
        self.assertIn("text/html", self.client.last_headers["content-type"])
        self.assertIn("FakeMart search", frame)
        self.assertIn(f'<base href="{self.site.base_url}/"', frame)
        self.assertIn("script-src 'none'", self.client.last_headers["content-security-policy"])

    def test_frame_requires_sign_in(self) -> None:
        provider_id = self.register_web_app()
        status, _ = self.client.request("GET", f"/providers/{provider_id}/frame")
        self.assertEqual(status, 401)

    def test_only_website_apps_can_be_rendered(self) -> None:
        self.sign_in()
        status, _ = self.client.request("GET", "/providers/zipdash/render")
        self.assertEqual(status, 404)

    def test_apps_with_no_matching_offer_are_named(self) -> None:
        provider_id = self.register_web_app()
        self.sign_in()
        self.connect(provider_id)

        status, body = self.client.request("GET", "/search?q=bananas")
        self.assertEqual(status, 200)
        self.assertIn("No matching offer came back from FakeMart", body)

    def test_unreachable_site_is_reported_without_failing_the_search(self) -> None:
        provider_id = self.register_web_app("deadshop", "http://127.0.0.1:9")
        self.sign_in()
        self.connect(provider_id, "zipdash")
        self.push_prices("zipdash", [MILK])

        status, body = self.client.request("GET", "/search?q=milk")
        self.assertEqual(status, 200)
        self.assertIn("could not be searched", body)
        self.assertIn("$4.20", body, "the other apps must still answer")


class BotChallengeTest(unittest.TestCase):
    """A shop that gates results behind a proof-of-work interstitial still answers."""

    def setUp(self) -> None:
        os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
        self.addCleanup(os.environ.pop, "ALLOW_PRIVATE_HOSTS", None)
        self.addCleanup(webapp.clear_cache)
        self.site = ChallengeSite()
        self.addCleanup(self.site.close)
        self.entry = {
            "id": "guarded",
            "name": "Guarded",
            "kind": "web",
            "enabled": True,
            "home_url": self.site.base_url + "/",
            "search_url": self.site.base_url + "/search?q={query}",
            "price_pattern": r"\$([0-9][0-9,]*\.[0-9]{2})",
            "currency": "$",
            "cookies": {"i18n-prefs": "USD"},
        }

    def test_challenge_is_answered_and_the_page_is_fetched_again(self) -> None:
        offers = webapp.search(self.entry, "milk")

        self.assertEqual(self.site.posts, 1, "the bot challenge should be answered exactly once")
        self.assertGreaterEqual(self.site.gets, 2, "the page is fetched again after verifying")
        self.assertEqual([offer["name"] for offer in offers], ["Whole Milk 1L"])
        self.assertEqual(offers[0]["price_cents"], 375)

    def test_allowlist_cookies_are_sent_so_prices_come_in_the_right_currency(self) -> None:
        webapp.search(self.entry, "milk")
        self.assertIn("i18n-prefs=USD", self.site.last_cookie)


if __name__ == "__main__":
    unittest.main()
