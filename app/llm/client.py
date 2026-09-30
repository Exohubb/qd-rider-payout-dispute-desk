"""
app.llm.client
==============

A small, provider-agnostic chat client speaking the OpenAI-compatible
`/chat/completions` API, with an ordered fallback chain so a single provider
hiccup never breaks a turn:

    Groq gpt-oss-120b  ->  Groq gpt-oss-20b  ->  Gemini flash-lite

Both Groq and Gemini expose OpenAI-compatible endpoints, so one code path covers
both (only the base URL + key differ). Each provider is tried in order until one
returns; if all fail (or none is configured) the caller falls back to the
deterministic agent.

Design choices:
  - Short per-request timeout (a turn must finish within the vendor's ~10s), and
    temperature 0 for repeatable extraction.
  - JSON-object responses are requested where supported; callers validate the
    shape and treat anything malformed as a failure (-> fallback).
  - Providers/models come from app.config, so the chain is configurable and the
    whole layer no-ops when no key is set.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import settings

GROQ_BASE = "https://api.groq.com/openai/v1"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


@dataclass(frozen=True, slots=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str


class AllProvidersFailed(RuntimeError):
    """Raised when every configured provider errored; caller falls back."""


def build_chain() -> list[Provider]:
    """The ordered provider list, filtered to those with a key configured."""
    chain: list[Provider] = []
    if settings.groq_api_key:
        chain.append(Provider("groq-primary", GROQ_BASE, settings.groq_api_key,
                              settings.groq_model_primary))
        chain.append(Provider("groq-secondary", GROQ_BASE, settings.groq_api_key,
                              settings.groq_model_secondary))
    if settings.gemini_api_key:
        chain.append(Provider("gemini", GEMINI_BASE, settings.gemini_api_key,
                             settings.gemini_model_fallback))
    return chain


class LLMClient:
    """OpenAI-compatible chat client with provider fallback."""

    def __init__(self, chain: list[Provider] | None = None, timeout_seconds: float = 6.0) -> None:
        self._chain = chain if chain is not None else build_chain()
        self._timeout = httpx.Timeout(timeout_seconds, connect=3.0)

    @property
    def available(self) -> bool:
        return bool(self._chain)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        json_object: bool = False,
        tools: list[dict] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> dict[str, Any]:
        """Send a chat request, returning the first provider's `message` object.

        Raises AllProvidersFailed if every provider errors, so the agent can
        fall back to the deterministic path.
        """
        last_error: Exception | None = None
        for provider in self._chain:
            payload: dict[str, Any] = {
                "model": provider.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if json_object:
                payload["response_format"] = {"type": "json_object"}
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            try:
                resp = httpx.post(
                    f"{provider.base_url}/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {provider.api_key}"},
                    timeout=self._timeout,
                )
                if resp.status_code != 200:
                    last_error = RuntimeError(f"{provider.name}: HTTP {resp.status_code}")
                    continue
                message = resp.json()["choices"][0]["message"]
                return dict(message)
            except Exception as exc:  # network error, timeout, bad JSON
                last_error = exc
                continue
        raise AllProvidersFailed(str(last_error) if last_error else "no providers configured")

    def classify_guard(self, text: str) -> float | None:
        """Prompt-guard score in [0,1] (higher = more likely injection).

        Uses Groq's llama-prompt-guard model, which returns a probability as the
        message content. Returns None if unavailable so the caller ignores it.
        """
        if not settings.groq_api_key:
            return None
        try:
            resp = httpx.post(
                f"{GROQ_BASE}/chat/completions",
                json={
                    "model": settings.groq_prompt_guard_model,
                    "messages": [{"role": "user", "content": text}],
                },
                headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                timeout=httpx.Timeout(3.0, connect=2.0),
            )
            if resp.status_code != 200:
                return None
            content = resp.json()["choices"][0]["message"]["content"]
            return float(json.loads(content) if content.strip().startswith("{") else content)
        except Exception:
            return None
