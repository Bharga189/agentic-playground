"""Tool layer for the agents: filesystem sandbox, shell, HTTP client, web search.

Everything is standard library only. Live services (search, LLM) are optional and
degrade to explicit "no evidence" results instead of fabricating data.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

IGNORED_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache", ".mypy_cache"}


class ToolError(RuntimeError):
    """A tool action failed in a way the agent must handle."""


# --------------------------------------------------------------------- filesystem
class Workspace:
    """Path-sandboxed view of the generated project directory."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, rel: str) -> Path:
        candidate = (self.root / rel).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolError(f"path escapes the workspace: {rel}")
        return candidate

    def write(self, rel: str, content: str) -> str:
        target = self.path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return str(target.relative_to(self.root))

    def read(self, rel: str) -> str:
        return self.path(rel).read_text(encoding="utf-8")

    def exists(self, rel: str) -> bool:
        return self.path(rel).exists()

    def list_files(self) -> list[str]:
        out = []
        for item in sorted(self.root.rglob("*")):
            if not item.is_file() or any(part in IGNORED_DIRS for part in item.parts):
                continue
            out.append(str(item.relative_to(self.root)))
        return out

    def copy_tree(self, source: str | Path, replacements: dict[str, str] | None = None) -> list[str]:
        """Copy a template directory into the workspace, applying text substitutions."""
        src = Path(source)
        if not src.is_dir():
            raise ToolError(f"template directory not found: {src}")
        written: list[str] = []
        for item in sorted(src.rglob("*")):
            if not item.is_file():
                continue
            rel = str(item.relative_to(src))
            if any(part in IGNORED_DIRS for part in item.parts):
                continue
            content = item.read_text(encoding="utf-8")
            for old, new in (replacements or {}).items():
                content = content.replace(old, new)
            self.write(rel, content)
            written.append(rel)
        return written


@dataclass
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def tail(self, lines: int = 40) -> str:
        text = (self.stdout + "\n" + self.stderr).strip().splitlines()
        return "\n".join(text[-lines:])

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 2),
            "timed_out": self.timed_out,
            "output_tail": self.tail(25),
        }


def run_command(
    command: str | list[str],
    cwd: str | Path,
    timeout: float = 600,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Run a command in `cwd`, capturing output. Never raises on non-zero exit."""
    rendered = command if isinstance(command, str) else " ".join(command)
    started = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    merged_env.setdefault("PYTHONUNBUFFERED", "1")
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            shell=isinstance(command, str),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=merged_env,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            command=rendered,
            exit_code=124,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
            duration_s=time.monotonic() - started,
            timed_out=True,
        )
    except OSError as exc:
        return CommandResult(rendered, 127, "", str(exc), time.monotonic() - started)
    return CommandResult(
        command=rendered,
        exit_code=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        duration_s=time.monotonic() - started,
    )


# ---------------------------------------------------------------------- networking
def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@dataclass
class HttpResult:
    url: str
    method: str
    status: int
    latency_ms: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)
    error: str = ""

    @property
    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except (json.JSONDecodeError, TypeError):
            return None

    def as_dict(self) -> dict[str, Any]:
        return {"url": self.url, "http_status": self.status, "latency_ms": self.latency_ms}


def http_request(
    method: str,
    url: str,
    payload: Any = None,
    timeout: float = 10,
    headers: dict[str, str] | None = None,
) -> HttpResult:
    """Perform one HTTP request and time it. Never raises on HTTP error status."""
    data = None
    request_headers = {"Accept": "*/*", "User-Agent": "idea-pipeline/1.0"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=data, method=method.upper(), headers=request_headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            latency = int((time.monotonic() - started) * 1000)
            return HttpResult(url, method.upper(), response.status, latency, body, dict(response.headers))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        latency = int((time.monotonic() - started) * 1000)
        return HttpResult(url, method.upper(), exc.code, latency, body, dict(exc.headers or {}))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        latency = int((time.monotonic() - started) * 1000)
        return HttpResult(url, method.upper(), 0, latency, "", {}, error=str(exc))


def wait_for_http(url: str, timeout_s: float = 20, interval: float = 0.25) -> tuple[bool, int]:
    """Poll `url` until it answers with any HTTP status, or the deadline passes."""
    deadline = time.monotonic() + timeout_s
    last_status = 0
    while time.monotonic() < deadline:
        result = http_request("GET", url, timeout=3)
        if result.status:
            return True, result.status
        last_status = result.status
        time.sleep(interval)
    return False, last_status


def tail_file(path: str | Path, lines: int = 60) -> str:
    target = Path(path)
    if not target.is_file():
        return ""
    content = target.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


# --------------------------------------------------------------------- web search
class SearchProvider(Protocol):
    name: str

    def search(self, query: str, max_results: int = 3) -> list[dict[str, str]]: ...


class TavilySearch:
    """Tavily search API (optional; set TAVILY_API_KEY)."""

    name = "tavily"
    endpoint = "https://api.tavily.com/search"

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ToolError("TAVILY_API_KEY is not set")
        self.api_key = api_key

    def search(self, query: str, max_results: int = 3) -> list[dict[str, str]]:
        result = http_request(
            "POST",
            self.endpoint,
            payload={
                "api_key": self.api_key,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
                "include_answer": False,
            },
            timeout=20,
        )
        if result.status != 200:
            raise ToolError(f"search failed with HTTP {result.status}: {result.body[:200]}")
        payload = result.json or {}
        out = []
        for item in payload.get("results", [])[:max_results]:
            if not isinstance(item, dict):
                continue
            out.append(
                {
                    "query": query,
                    "title": str(item.get("title", "")),
                    "url": str(item.get("url", "")),
                    "snippet": str(item.get("content", ""))[:800],
                }
            )
        return out


def build_search_provider(api_key: str) -> SearchProvider | None:
    if not api_key:
        return None
    try:
        return TavilySearch(api_key)
    except ToolError:
        return None


def collect_evidence(
    provider: SearchProvider | None,
    directives: list[dict[str, Any]],
    max_queries: int = 6,
) -> tuple[list[dict[str, str]], list[str]]:
    """Run the analysis directives; return (evidence, errors)."""
    evidence: list[dict[str, str]] = []
    errors: list[str] = []
    if provider is None:
        return evidence, errors
    seen: set[str] = set()
    for directive in directives:
        for query in directive.get("search_queries", []):
            if len(seen) >= max_queries:
                return evidence, errors
            if query in seen:
                continue
            seen.add(query)
            try:
                evidence.extend(provider.search(query))
            except (ToolError, OSError) as exc:
                errors.append(f"{query}: {exc}")
    return evidence, errors


def remove_tree(path: str | Path) -> None:
    target = Path(path)
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
