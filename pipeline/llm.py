"""LLM backends.

`MockLLM` is deterministic and offline, so the full pipeline can be exercised
without credentials. `OpenAICompatibleLLM` talks to any /chat/completions endpoint
(OpenAI, Azure-compatible gateways, vLLM, Ollama's OpenAI shim, ...).
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from pipeline import config, fixtures


class LLMError(RuntimeError):
    """The model backend could not produce a usable reply."""


class BaseLLM:
    name = "base"
    offline = False

    def complete_json(
        self,
        *,
        agent: str,
        system: str,
        user: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError


class MockLLM(BaseLLM):
    """Deterministic offline backend for demos, tests and CI."""

    name = "mock"
    offline = True

    def complete_json(self, *, agent, system, user, context=None):  # noqa: ARG002 - signature parity
        ctx = context or {}
        return fixtures.mock_response(agent, idea=str(ctx.get("idea", "")), state=ctx.get("state") or {})


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _parse_json_object(text: str) -> dict[str, Any]:
    candidate = text.strip()
    fence = _FENCE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise
        payload = json.loads(candidate[start : end + 1])
    if not isinstance(payload, dict):
        raise json.JSONDecodeError("expected a JSON object", candidate, 0)
    return payload


class OpenAICompatibleLLM(BaseLLM):
    name = "openai"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = config.DEFAULT_BASE_URL,
        temperature: float = 0.2,
        timeout: float = 180,
    ) -> None:
        if not api_key:
            raise LLMError(
                "OPENAI_API_KEY is required for the 'openai' backend. "
                "Use --llm mock to run the pipeline offline."
            )
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.timeout = timeout

    def _post(self, messages: list[dict[str, str]]) -> str:
        body = json.dumps(
            {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise LLMError(f"LLM request failed with HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise LLMError(f"LLM request failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError("LLM endpoint returned a non-JSON envelope") from exc
        try:
            return str(payload["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected LLM response shape: {str(payload)[:500]}") from exc

    def complete_json(self, *, agent, system, user, context=None):  # noqa: ARG002 - signature parity
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        content = self._post(messages)
        try:
            return _parse_json_object(content)
        except json.JSONDecodeError as exc:
            repair = messages + [
                {"role": "assistant", "content": content[:4000]},
                {
                    "role": "user",
                    "content": (
                        "That reply was not a valid JSON object "
                        f"({exc}). Reply again with only the JSON object, no prose and no fences."
                    ),
                },
            ]
            repaired = self._post(repair)
            try:
                return _parse_json_object(repaired)
            except json.JSONDecodeError as second:
                raise LLMError(f"{agent} agent did not return valid JSON: {second}") from second


def build_llm(spec: str | None = None, settings: config.Settings | None = None) -> BaseLLM:
    settings = settings or config.Settings()
    chosen = (spec or settings.llm or "mock").lower()
    if chosen in {"mock", "offline", "none"}:
        return MockLLM()
    if chosen in {"openai", "llm", "api"}:
        return OpenAICompatibleLLM(
            api_key=settings.api_key,
            model=settings.model,
            base_url=settings.base_url,
        )
    raise LLMError(f"unknown LLM backend {chosen!r} (expected 'mock' or 'openai')")
