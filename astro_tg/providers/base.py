"""Provider abstraction: shared dataclasses and the adapter interface (PLAN §4.2).

Adapters talk HTTP only — never to Telegram, SQLite or the VM.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx


class ProviderError(Exception):
    """Human-readable provider failure (bad key, unreachable endpoint, ...)."""


# Streaming chat: generous read timeout for long generations, fast connect.
STREAM_TIMEOUT = httpx.Timeout(300.0, connect=15.0)


@dataclass
class ProviderConfig:
    """Everything an adapter needs to reach one provider endpoint."""

    preset_id: str
    base_url: str
    api_key: str | None = None
    models_path: str = "/models"
    chat_path: str = "/chat/completions"
    extra_headers: dict[str, str] = field(default_factory=dict)
    supports_tools: bool = True
    auth_scheme: str = "Bearer"


@dataclass
class ModelInfo:
    """Normalized model entry (PLAN §6.3)."""

    id: str
    display_name: str
    context_window: int | None = None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON


@dataclass
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatRequest:
    """One generation request from the agent loop."""

    model: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] | None = None
    max_tokens: int = 4096
    session_id: str | None = None
    effort: str = "low"  # reasoning depth: low | medium | high


@dataclass
class ProviderEvent:
    """A single streamed event: text fragment, tool calls, usage, done or error."""

    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage | None = None
    done: bool = False
    error: str | None = None


@dataclass
class Capabilities:
    tools: bool
    streaming: bool
    usage: bool


class Provider(ABC):
    """Abstract adapter interface (validate / list models / stream chat)."""

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config
        self._client: httpx.AsyncClient | None = None

    # -- lifecycle ------------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- helpers ---------------------------------------------------------------

    def url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    @staticmethod
    def _friendly_error(exc: Exception) -> ProviderError:
        """Map transport errors to a message safe to show the end user."""
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            hint = {401: "invalid API key", 403: "access denied for this key"}.get(status)
            return ProviderError(f"endpoint returned HTTP {status}" + (f" ({hint})" if hint else ""))
        if isinstance(exc, httpx.HTTPError):
            return ProviderError(f"cannot reach endpoint: {exc.__class__.__name__}")
        return ProviderError(str(exc))

    # -- interface (PLAN §4.2) --------------------------------------------------

    @abstractmethod
    async def validate_credentials(self) -> None:
        """Check the key and base URL; raise ProviderError on failure."""

    @abstractmethod
    async def list_models(self) -> list[ModelInfo]:
        """Fetch and normalize the model list, sorted by display name."""

    @abstractmethod
    def capabilities(self) -> Capabilities:
        """Report tool calling, streaming and usage support."""

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        """Streamed generation — implemented by concrete adapters (Phase 4)."""
        raise NotImplementedError("stream_chat is implemented per adapter")
        yield  # pragma: no cover - makes this an async generator

    # -- shared SSE plumbing ------------------------------------------------------

    async def stream_sse(
        self,
        url: str,
        json_body: dict[str, Any],
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """POST *json_body* and yield parsed SSE ``data:`` payloads.

        Raw exceptions propagate (callers map/retry), ``[DONE]`` is skipped,
        non-JSON payloads are ignored.
        """
        async with self.client().stream(
            "POST", url, json=json_body, headers=headers, params=params,
            timeout=STREAM_TIMEOUT,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    yield payload
