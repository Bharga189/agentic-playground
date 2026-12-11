"""Agent 6 - Live Validation: probe the deployed URL, run a synthetic journey.

Everything here is measured from the running deployment: HTTP status codes,
latency, a create/read/delete round trip, and the server's own log file. A
failure returns control to the Deployment Agent for a rollback and redeploy.
"""

from __future__ import annotations

import re
import socket
import ssl
from datetime import datetime, timezone
from typing import Any

from pipeline.agents.base import PipelineContext
from pipeline.state import PipelineState
from pipeline.tools import http_request, tail_file


def _check(method: str, url: str, payload: Any = None) -> dict[str, Any]:
    result = http_request(method, url, payload=payload, timeout=10)
    entry: dict[str, Any] = {
        "method": method,
        "url": url,
        "http_status": result.status,
        "latency_ms": result.latency_ms,
        "critical": False,
    }
    if result.error:
        entry["error"] = result.error
    return entry


def _tls_check(url: str) -> dict[str, Any]:
    if not url.startswith("https://"):
        return {"checked": False, "note": "plain HTTP deployment (no TLS to inspect)"}
    host = url.split("://", 1)[1].split("/")[0].split(":")[0]
    try:
        context = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=10) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert() or {}
                expiry = cert.get("notAfter", "")
                days_left = None
                if expiry:
                    expires = datetime.strptime(expiry, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
                    days_left = (expires - datetime.now(timezone.utc)).days
                return {"checked": True, "ok": True, "expires_in_days": days_left, "tls_version": tls.version()}
    except (ssl.SSLError, OSError, ValueError) as exc:
        return {"checked": True, "ok": False, "error": str(exc)}


def run(state: PipelineState, ctx: PipelineContext) -> dict[str, Any]:
    base = (state.deployment_metadata.get("live_url") or "").rstrip("/")
    errors: list[str] = []
    checks: list[dict[str, Any]] = []
    journey: list[dict[str, Any]] = []

    if not base:
        state.live_validation_report = {
            "validation_status": "FAILED",
            "checked_endpoints": [],
            "ui_smoke_test_result": "FAIL",
            "live_errors_detected": ["no live_url was produced by the deployment agent"],
            "handoff_to": "Deployment_Agent",
        }
        state.record("live_validation", "FAILED: no live URL to validate")
        ctx.log("live_validation", "FAILED - no live URL")
        return {"validation_status": "FAILED", "handoff_to": "Deployment_Agent"}

    health = _check("GET", f"{base}/health")
    health["critical"] = True
    checks.append(health)
    if health["http_status"] != 200:
        errors.append(f"health endpoint returned {health['http_status']}")

    index = _check("GET", f"{base}/")
    checks.append(index)

    listing = _check("GET", f"{base}/api/items")
    checks.append(listing)
    if listing["http_status"] not in (200,):
        errors.append(f"collection endpoint returned {listing['http_status']}")

    # Synthetic journey: create -> read -> delete, cleaning up after itself.
    created = http_request("POST", f"{base}/api/items", payload={"name": "live validation probe"}, timeout=10)
    journey.append(
        {
            "step": "create",
            "method": "POST",
            "url": f"{base}/api/items",
            "http_status": created.status,
            "latency_ms": created.latency_ms,
        }
    )
    if created.status == 201 and isinstance(created.json, dict):
        item_id = (created.json.get("item") or {}).get("id")
        if item_id is not None:
            read = _check("GET", f"{base}/api/items/{item_id}")
            checks.append(read)
            journey.append({"step": "read", "http_status": read["http_status"], "url": f"{base}/api/items/{item_id}"})
            if read["http_status"] != 200:
                errors.append(f"created item was not readable ({read['http_status']})")
            deleted = _check("DELETE", f"{base}/api/items/{item_id}")
            journey.append({"step": "cleanup", "http_status": deleted["http_status"]})
            if deleted["http_status"] not in (200, 204):
                errors.append(f"cleanup delete returned {deleted['http_status']}")
    elif created.status in (404, 405):
        journey.append({"step": "create", "note": "write endpoint not present; journey skipped"})
    else:
        errors.append(f"synthetic create returned {created.status}")

    # Server-side signals: uncaught exceptions or 5xx responses in the deployment log.
    log_path = state.deployment_metadata.get("logs_path", "")
    log_tail = tail_file(log_path, 200) if log_path else ""
    log_errors = [
        line
        for line in log_tail.splitlines()
        if "Traceback (most recent call last)" in line or re.search(r'"\s+5\d\d\s', line) or " 500 -" in line
    ]

    tls = _tls_check(base)
    if tls.get("checked") and not tls.get("ok"):
        errors.append(f"TLS check failed: {tls.get('error')}")

    latencies = [entry["latency_ms"] for entry in checks if entry.get("latency_ms")]
    avg_latency = round(sum(latencies) / len(latencies)) if latencies else 0
    slow_threshold = int(ctx.options.get("max_latency_ms", 2000))
    if avg_latency > slow_threshold:
        errors.append(f"average latency {avg_latency}ms exceeds {slow_threshold}ms budget")

    ui_result = "PASS" if index["http_status"] == 200 and "text/html" in _content_type(base) else "FAIL"
    status = "PASSED" if not errors and not log_errors else "FAILED"

    state.live_validation_report = {
        "validation_status": status,
        "checked_endpoints": checks,
        "ui_smoke_test_result": ui_result,
        "live_errors_detected": errors + log_errors,
        "synthetic_journey": journey,
        "latency_avg_ms": avg_latency,
        "tls": tls,
        "log_inspected": log_path,
        "handoff_to": "Documentation_Agent" if status == "PASSED" else "Deployment_Agent",
    }
    state.record(
        "live_validation",
        f"{status}; {len(checks)} endpoints; avg latency {avg_latency}ms; {len(errors) + len(log_errors)} issues",
    )
    ctx.log(
        "live_validation",
        f"{status} {base} ({len(checks)} endpoints, {avg_latency}ms avg)"
        + (f" - {errors[0]}" if errors else ""),
    )
    return {
        "validation_status": status,
        "handoff_to": state.live_validation_report["handoff_to"],
        "errors": len(errors) + len(log_errors),
    }


def _content_type(base: str) -> str:
    result = http_request("GET", f"{base}/", timeout=10)
    return result.headers.get("Content-Type", "")
