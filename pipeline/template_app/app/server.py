"""Demo service scaffolded by the Development Agent in offline mode.

Stdlib only, so it builds, tests and deploys with no network access.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

SERVICE_NAME = "__PROJECT_NAME__"
MAX_NAME_LENGTH = 200

_started_at = time.time()
_lock = threading.Lock()
_items: list[dict[str, Any]] = [
    {"id": 1, "name": "First sample item"},
    {"id": 2, "name": "Second sample item"},
]
_next_id = 3


def list_items() -> list[dict[str, Any]]:
    with _lock:
        return [dict(item) for item in _items]


def get_item(item_id: int) -> dict[str, Any] | None:
    with _lock:
        for item in _items:
            if item["id"] == item_id:
                return dict(item)
    return None


def create_item(name: str) -> dict[str, Any]:
    global _next_id
    with _lock:
        item = {"id": _next_id, "name": name}
        _next_id += 1
        _items.append(item)
        return dict(item)


def delete_item(item_id: int) -> bool:
    with _lock:
        for index, item in enumerate(_items):
            if item["id"] == item_id:
                del _items[index]
                return True
    return False


def _index_html() -> str:
    rows = "\n".join(
        f"<tr><td>{item['id']}</td><td>{item['name']}</td></tr>" for item in list_items()
    ) or '<tr><td colspan="2">No items yet.</td></tr>'
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{SERVICE_NAME}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 3rem auto; max-width: 44rem; padding: 0 1rem; }}
    h1 {{ font-size: 1.6rem; }}
    table {{ border-collapse: collapse; width: 100%; margin-top: 1rem; }}
    th, td {{ text-align: left; padding: .5rem; border-bottom: 1px solid #ddd; }}
    code {{ background: #f4f4f4; padding: .1rem .3rem; border-radius: 3px; }}
  </style>
</head>
<body>
  <h1>{SERVICE_NAME}</h1>
  <p>Items served by the MVP API. Try <code>GET /api/items</code> or <code>POST /api/items</code>.</p>
  <table>
    <thead><tr><th>ID</th><th>Name</th></tr></thead>
    <tbody>
      {rows}
    </tbody>
  </table>
</body>
</html>
"""


def _item_id(path: str) -> int | None:
    if not path.startswith("/api/items/"):
        return None
    tail = path.rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "IdeaPipeline/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- responses
    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "invalid Content-Length header"
        if length <= 0:
            return None, "request body is required"
        if length > 1_000_000:
            return None, "request body is too large"
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, "body must be valid JSON"
        if not isinstance(payload, dict):
            return None, "body must be a JSON object"
        return payload, None

    def _path(self) -> str:
        return urlparse(self.path).path

    # ----------------------------------------------------------------- verbs
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self._path().rstrip("/") or "/"
        if path == "/health":
            with _lock:
                count = len(_items)
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": SERVICE_NAME,
                    "uptime_s": round(time.time() - _started_at, 3),
                    "item_count": count,
                },
            )
            return
        if path == "/":
            self._send_html(200, _index_html())
            return
        if path == "/api/items":
            self._send_json(200, {"items": list_items()})
            return
        item_id = _item_id(path)
        if item_id is not None:
            item = get_item(item_id)
            if item is None:
                self._send_json(404, {"error": f"item {item_id} not found"})
                return
            self._send_json(200, {"item": item})
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self._path().rstrip("/")
        if path != "/api/items":
            self._send_json(404, {"error": "not found", "path": path})
            return
        payload, error = self._read_json()
        if error:
            self._send_json(400, {"error": error})
            return
        name = (payload or {}).get("name")
        if not isinstance(name, str) or not name.strip():
            self._send_json(400, {"error": "name is required and must be a non-empty string"})
            return
        name = name.strip()
        if len(name) > MAX_NAME_LENGTH:
            self._send_json(400, {"error": f"name must be at most {MAX_NAME_LENGTH} characters"})
            return
        self._send_json(201, {"item": create_item(name)})

    def do_DELETE(self) -> None:  # noqa: N802 - http.server API
        item_id = _item_id(self._path().rstrip("/"))
        if item_id is None or not delete_item(item_id):
            self._send_json(404, {"error": "item not found"})
            return
        self._send_empty(204)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def create_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), ApiHandler)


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
