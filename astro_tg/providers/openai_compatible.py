"""OpenAI-compatible adapter: OpenAI, OpenRouter, DeepSeek, xAI, llama.cpp,
OpenCode and custom endpoints (PLAN §6.2).

Chat Completions-compatible API; optional per-chat session header
(OpenCode compat) passed via extra_headers.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .base import (
    Capabilities,
    ChatRequest,
    ModelInfo,
    Provider,
    ProviderEvent,
    ToolCall,
    Usage,
)


class OpenAICompatibleProvider(Provider):
    """One adapter for every service that speaks the OpenAI REST dialect."""

    def _headers(self) -> dict[str, str]:
        headers = dict(self.config.extra_headers)
        if self.config.api_key:
            headers["Authorization"] = f"{self.config.auth_scheme} {self.config.api_key}"
        return headers

    @staticmethod
    def parse_models(payload: dict[str, Any]) -> list[ModelInfo]:
        """OpenAI format: data[].id."""
        return [
            ModelInfo(id=str(item["id"]), display_name=str(item.get("id", item["id"])))
            for item in payload.get("data", [])
            if "id" in item
        ]

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            resp = await self.client().get(self.url(path), headers=self._headers(), params=params)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def list_models(self) -> list[ModelInfo]:
        payload = await self._get_json(self.config.models_path)
        models = self.parse_models(payload)
        return sorted(models, key=lambda m: m.display_name.lower())

    async def validate_credentials(self) -> None:
        await self._get_json(self.config.models_path)

    def capabilities(self) -> Capabilities:
        return Capabilities(tools=self.config.supports_tools, streaming=True, usage=True)

    # -- streaming chat (PLAN §15 Phase 4) ----------------------------------------

    @staticmethod
    def convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Common {name, description, parameters} defs → OpenAI tools array."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                },
            }
            for t in tools
        ]

    @staticmethod
    def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Internal common format (incl. tool turns) → Chat Completions format."""
        converted: list[dict[str, Any]] = []
        for m in messages:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                converted.append({
                    "role": "assistant",
                    "content": m.get("content") or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": tc["arguments"]},
                        }
                        for tc in m["tool_calls"]
                    ],
                })
            elif m.get("role") == "tool":
                converted.append({
                    "role": "tool",
                    "tool_call_id": m.get("tool_call_id", ""),
                    "content": m.get("content", ""),
                })
            else:
                converted.append({"role": m.get("role", "user"), "content": m.get("content", "")})
        return converted

    @staticmethod
    def build_payload(
        request: ChatRequest, include_usage: bool = True, include_reasoning: bool = True
    ) -> dict[str, Any]:
        """Chat Completions body; reasoning effort via reasoning_effort."""
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": OpenAICompatibleProvider.convert_messages(request.messages),
            "max_tokens": request.max_tokens,
            "stream": True,
        }
        if include_usage:
            # some servers ignore or reject this — retry without it on HTTP 400
            payload["stream_options"] = {"include_usage": True}
        if include_reasoning and request.effort in ("medium", "high"):
            # "low" is the API default — omit it so strict endpoints accept us
            payload["reasoning_effort"] = request.effort
        if request.tools:
            payload["tools"] = OpenAICompatibleProvider.convert_tools(request.tools)
        return payload

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        payload = self.build_payload(request)
        try:
            async for event in self._stream_events(payload, want_usage=True):
                yield event
            yield ProviderEvent(done=True)
        except httpx.HTTPStatusError as exc:
            retryable = "stream_options" in payload or "reasoning_effort" in payload
            if exc.response.status_code == 400 and retryable:
                # endpoint rejects stream_options / reasoning_effort — retry
                # once without whichever optional fields we sent
                async for event in self.stream_chat_retry(request):
                    yield event
                return
            raise self._friendly_error(exc) from None
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def stream_chat_retry(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        """Second attempt without stream_options/reasoning_effort (degradation)."""
        payload = self.build_payload(request, include_usage=False, include_reasoning=False)
        try:
            async for event in self._stream_events(payload, want_usage=False):
                yield event
            yield ProviderEvent(done=True)
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def _stream_events(
        self, payload: dict[str, Any], want_usage: bool
    ) -> AsyncIterator[ProviderEvent]:
        """SSE → events: text deltas, aggregated tool_calls, usage."""
        usage: Usage | None = None
        fragments: list[list[dict[str, Any]]] = []
        async for obj in self.stream_sse(
            self.url(self.config.chat_path), payload, self._headers()
        ):
            err = obj.get("error")
            if err:
                # mid-stream error chunk: surface it instead of finishing empty
                message = err.get("message") if isinstance(err, dict) else None
                yield ProviderEvent(error=f"provider error: {message or 'stream aborted'}")
                return
            for choice in obj.get("choices", []):
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text:
                    yield ProviderEvent(text=text)
                if delta.get("tool_calls"):
                    fragments.append(delta["tool_calls"])
            if want_usage and obj.get("usage"):
                usage = Usage(
                    input_tokens=obj["usage"].get("prompt_tokens"),
                    output_tokens=obj["usage"].get("completion_tokens"),
                )
        if fragments:
            yield ProviderEvent(tool_calls=self.parse_tool_call_stream(fragments))
        if usage:
            yield ProviderEvent(usage=usage)

    @staticmethod
    def parse_tool_call_stream(deltas: list[list[dict[str, Any]]]) -> list[ToolCall]:
        """Aggregate delta.tool_calls fragments (unit-tested helper)."""
        acc: dict[int, dict[str, str]] = {}
        for fragments in deltas:
            for tc in fragments:
                index = tc.get("index", 0)
                slot = acc.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
        return [
            ToolCall(
                id=slot.get("id") or f"call_{index}",
                name=slot["name"],
                arguments=slot["arguments"] or "{}",
            )
            for index, slot in sorted(acc.items())
        ]
