"""Native Anthropic Messages API adapter (PLAN §6.2).

x-api-key + mandatory anthropic-version; models via /v1/models with
pagination (has_more / last_id).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Coroutine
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

ANTHROPIC_VERSION = "2023-06-01"

# reasoning effort → extended thinking budget (low = thinking off)
THINKING_BUDGETS = {"medium": 2048, "high": 8192}


class AnthropicProvider(Provider):
    def _headers(self) -> dict[str, str]:
        headers = dict(self.config.extra_headers)
        if self.config.api_key:
            headers["x-api-key"] = self.config.api_key
        headers["anthropic-version"] = ANTHROPIC_VERSION
        return headers

    @staticmethod
    def parse_models(payload: dict[str, Any]) -> list[ModelInfo]:
        """Anthropic format: data[].id + display_name."""
        return [
            ModelInfo(
                id=str(item["id"]),
                display_name=str(item.get("display_name", item["id"])),
                context_window=item.get("context_window"),
            )
            for item in payload.get("data", [])
            if "id" in item
        ]

    async def _get_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            resp = await self.client().get(self.url(path), headers=self._headers(), params=params)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def list_models(self) -> list[ModelInfo]:
        """GET /v1/models, following has_more / last_id pagination."""
        fetch: Callable[[str | None], Coroutine[Any, Any, dict[str, Any]]] = (
            lambda after: self._get_json(
                self.config.models_path,
                params={"limit": 100, **({"after": after} if after else {})},
            )
        )
        return await self.collect_pages(fetch)

    @classmethod
    async def collect_pages(
        cls,
        fetch: Callable[[str | None], Coroutine[Any, Any, dict[str, Any]]],
    ) -> list[ModelInfo]:
        """Follow the has_more/last_id cursor across pages and sort by name."""
        models: list[ModelInfo] = []
        after: str | None = None
        while True:
            payload = await fetch(after)
            page = cls.parse_models(payload)
            models.extend(page)
            if not payload.get("has_more"):
                break
            after = payload.get("last_id") or (page[-1].id if page else None)
            if after is None:  # has_more without a cursor — give up safely
                break
        return sorted(models, key=lambda m: m.display_name.lower())

    async def validate_credentials(self) -> None:
        await self._get_json(self.config.models_path, params={"limit": 1})

    def capabilities(self) -> Capabilities:
        return Capabilities(tools=True, streaming=True, usage=True)

    # -- streaming chat (PLAN §15 Phase 4) ----------------------------------------

    @staticmethod
    def convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Common tool defs → Anthropic tools array."""
        return [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("parameters", {"type": "object", "properties": {}}),
            }
            for t in tools
        ]

    @staticmethod
    def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Internal common format (incl. tool turns) → Messages API format.

        Assistant tool turns become tool_use blocks; tool results become
        tool_result blocks inside a user turn; consecutive same-role turns
        are merged (the API requires strict alternation). Every content is
        normalized to a block list BEFORE merging, so str content (e.g.
        consecutive user turns after /cancel or /retry) can never be
        unpacked character-by-character into a previous list.
        """
        out: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role == "assistant" and m.get("tool_calls"):
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": str(m["content"])})
                for tc in m["tool_calls"]:
                    try:
                        arguments = json.loads(tc["arguments"] or "{}")
                    except ValueError:
                        arguments = {}
                    blocks.append({
                        "type": "tool_use", "id": tc["id"],
                        "name": tc["name"], "input": arguments,
                    })
                entry = {"role": "assistant", "content": blocks}
            elif role == "tool":
                entry = {
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": m.get("tool_call_id", ""),
                        "content": str(m.get("content", "")),
                    }],
                }
            elif role == "assistant":
                entry = {
                    "role": "assistant",
                    "content": [{"type": "text", "text": str(m.get("content", ""))}],
                }
            else:
                entry = {
                    "role": "user",
                    "content": [{"type": "text", "text": str(m.get("content", ""))}],
                }
            if out and out[-1]["role"] == entry["role"]:
                out[-1]["content"].extend(entry["content"])
            else:
                out.append(entry)
        return out

    @staticmethod
    def build_payload(request: ChatRequest, thinking: bool = True) -> dict[str, Any]:
        """Messages API body; system prompt top-level, thinking for medium/high."""
        system_parts = [m["content"] for m in request.messages if m.get("role") == "system"]
        messages = AnthropicProvider.convert_messages(
            [m for m in request.messages if m.get("role") != "system"]
        )
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "max_tokens": request.max_tokens,
            "stream": True,
        }
        if system_parts:
            payload["system"] = "\n\n".join(str(p) for p in system_parts)
        if thinking and THINKING_BUDGETS.get(request.effort):
            budget = THINKING_BUDGETS[request.effort]
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # thinking tokens count against max_tokens: keep room for the answer
            payload["max_tokens"] = max(request.max_tokens, budget + 4096)
        if request.tools:
            payload["tools"] = AnthropicProvider.convert_tools(request.tools)
        return payload

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        payload = self.build_payload(request)
        try:
            usage = Usage()
            async for event in self._stream_events(payload):
                if event.error or event.text or event.done or event.tool_calls:
                    yield event
                elif event.usage:
                    usage.input_tokens = event.usage.input_tokens or usage.input_tokens
                    usage.output_tokens = event.usage.output_tokens or usage.output_tokens
            if usage.input_tokens is not None or usage.output_tokens is not None:
                yield ProviderEvent(usage=usage)
            yield ProviderEvent(done=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 422) and "thinking" in payload:
                # model/endpoint rejects extended thinking — retry once without it
                payload = self.build_payload(request, thinking=False)
                try:
                    async for event in self._stream_events(payload):
                        yield event
                    yield ProviderEvent(done=True)
                except Exception as inner:  # noqa: BLE001 - normalized, no key material
                    raise self._friendly_error(inner) from None
                return
            raise self._friendly_error(exc) from None
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def _stream_events(self, payload: dict[str, Any]) -> AsyncIterator[ProviderEvent]:
        """Parse the Messages API SSE stream into events (raw errors propagate)."""
        pending: dict[int, dict[str, str]] = {}  # block index → tool_use accumulator
        async for obj in self.stream_sse(self.url(self.config.chat_path), payload, self._headers()):
            err = obj.get("error")
            if err or obj.get("type") == "error":
                # mid-stream error chunk: surface it instead of finishing empty
                message = (err or {}).get("message") if isinstance(err, dict) else None
                yield ProviderEvent(error=f"provider error: {message or 'stream aborted'}")
                return
            kind = obj.get("type")
            if kind == "content_block_delta":
                delta = obj.get("delta") or {}
                text = delta.get("text_delta", {}).get("text")
                if text:
                    yield ProviderEvent(text=text)
                if delta.get("type") == "input_json_delta":
                    block = pending.setdefault(obj.get("index", 0), {"id": "", "name": "", "json": ""})
                    block["json"] += delta.get("partial_json", "")
            elif kind == "content_block_start":
                block = obj.get("content_block") or {}
                if block.get("type") == "tool_use":
                    pending[obj.get("index", 0)] = {
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "json": "",
                    }
            elif kind == "content_block_stop":
                block = pending.pop(obj.get("index", 0), None)
                if block:
                    yield ProviderEvent(tool_calls=[
                        ToolCall(id=block["id"], name=block["name"],
                                 arguments=block["json"] or "{}")
                    ])
            elif kind == "message_start":
                start_usage = (obj.get("message") or {}).get("usage") or {}
                yield ProviderEvent(
                    usage=Usage(input_tokens=start_usage.get("input_tokens"))
                )
            elif kind == "message_delta":
                delta_usage = obj.get("usage") or {}
                yield ProviderEvent(
                    usage=Usage(output_tokens=delta_usage.get("output_tokens"))
                )
