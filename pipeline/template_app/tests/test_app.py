"""Automated tests for the __PROJECT_NAME__ service."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from app.server import create_server


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = create_server("127.0.0.1", 0)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def request(self, method: str, path: str, payload: object = None) -> tuple[int, str]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    # -- functional
    def test_health_endpoint_reports_ok(self) -> None:
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertIsInstance(payload["item_count"], int)

    def test_index_renders_html(self) -> None:
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("<html", body.lower())

    def test_list_items_returns_collection(self) -> None:
        status, body = self.request("GET", "/api/items")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body)["items"], list)

    def test_create_read_and_delete_item(self) -> None:
        status, body = self.request("POST", "/api/items", {"name": "integration item"})
        self.assertEqual(status, 201)
        item = json.loads(body)["item"]
        self.assertEqual(item["name"], "integration item")

        status, body = self.request("GET", f"/api/items/{item['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["item"]["id"], item["id"])

        status, _ = self.request("DELETE", f"/api/items/{item['id']}")
        self.assertEqual(status, 204)
        status, _ = self.request("GET", f"/api/items/{item['id']}")
        self.assertEqual(status, 404)

    # -- edge cases and error handling
    def test_create_rejects_missing_name(self) -> None:
        status, body = self.request("POST", "/api/items", {})
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_create_rejects_blank_name(self) -> None:
        status, _ = self.request("POST", "/api/items", {"name": "   "})
        self.assertEqual(status, 400)

    def test_create_rejects_non_json_body(self) -> None:
        request = urllib.request.Request(
            self.base_url + "/api/items",
            data=b"not-json",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as context:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(context.exception.code, 400)

    def test_create_rejects_overlong_name(self) -> None:
        status, _ = self.request("POST", "/api/items", {"name": "x" * 201})
        self.assertEqual(status, 400)

    def test_unknown_route_returns_404(self) -> None:
        status, body = self.request("GET", "/api/does-not-exist")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    def test_missing_item_returns_404(self) -> None:
        status, _ = self.request("GET", "/api/items/999999")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
