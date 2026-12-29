"""Native Google Gemini adapter (PLAN §6.2).

Key in the x-goog-api-key header (never the query string); models via
GET /v1beta/models, filtered to generateContent support.
"""

from __future__ import annotations

import json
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

GENERATE_METHOD = "generateContent"

# reasoning effort → thinkingBudget (low = thinking off)
THINKING_BUDGETS = {"low": 0, "medium": 2048, "high": 8192}


class GeminiProvider(Provider):
    def _headers(self) -> dict[str, str]:
        headers = dict(self.config.extra_headers)
        if self.config.api_key:
            headers["x-goog-api-key"] = self.config.api_key
        return headers

    @staticmethod
    def parse_models(payload: dict[str, Any]) -> list[ModelInfo]:
        """Gemini format: models[].name (+ models/ prefix), displayName, methods."""
        models: list[ModelInfo] = []
        for item in payload.get("models", []):
            methods = item.get("supportedGenerationMethods") or []
            if GENERATE_METHOD not in methods:
                continue  # exclude non-text models (embeddings, ...)
            name = str(item.get("name", "")).removeprefix("models/")
            if not name:
                continue
            models.append(
                ModelInfo(
                    id=name,
                    display_name=str(item.get("displayName", name)),
                    context_window=item.get("inputTokenLimit"),
                )
            )
        return models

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
        models: list[ModelInfo] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if token:
                params["pageToken"] = token
            payload = await self._get_json(self.config.models_path, params=params)
            models.extend(self.parse_models(payload))
            token = payload.get("nextPageToken")
            if not token:
                break
        return sorted(models, key=lambda m: m.display_name.lower())

    async def validate_credentials(self) -> None:
        await self._get_json(self.config.models_path, params={"pageSize": 1})

    def capabilities(self) -> Capabilities:
        return Capabilities(tools=True, streaming=True, usage=True)

    # -- streaming chat (PLAN §15 Phase 4) ----------------------------------------

    def chat_url(self, model: str) -> str:
        """streamGenerateContent endpoint for one model (SSE via alt=sse)."""
        return self.url(f"{self.config.chat_path}/{model}:streamGenerateContent")

    @staticmethod
    def convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Common tool defs → Gemini functionDeclarations."""
        return [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            }
            for t in tools
        ]

    @staticmethod
    def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Internal common format (incl. tool turns) → Gemini contents.

        Consecutive same-role turns (e.g. two user turns after /cancel or
        /retry) are merged into one content list — Gemini rejects repeated
        roles in sequence.
        """
        contents: list[dict[str, Any]] = []

        def _add(role: str, parts: list[dict[str, Any]]) -> None:
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})

        for m in messages:
            role = m.get("role")
            if role == "system":
                continue  # handled separately via systemInstruction
            parts: list[dict[str, Any]] = []
            if role == "assistant" and m.get("tool_calls"):
                for tc in m["tool_calls"]:
                    try:
                        args = json.loads(tc["arguments"] or "{}")
                    except ValueError:
                        args = {}
                    parts.append({"functionCall": {"name": tc["name"], "args": args}})
                if m.get("content"):
                    parts.append({"text": str(m["content"])})
                _add("model", parts)
            elif role == "tool":
                _add("user", [{
                    "functionResponse": {
                        "name": m.get("name", ""),
                        "response": {"result": str(m.get("content", ""))},
                    }
                }])
            elif role == "assistant":
                _add("model", [{"text": str(m.get("content", ""))}])
            else:
                _add("user", [{"text": str(m.get("content", ""))}])
        return contents

    @staticmethod
    def build_payload(request: ChatRequest, thinking: bool = True) -> dict[str, Any]:
        """generateContent body; system prompt → systemInstruction, Gemini roles."""
        contents = GeminiProvider.convert_messages(request.messages)
        system_parts = [str(m["content"]) for m in request.messages if m.get("role") == "system"]
        generation_config: dict[str, Any] = {"maxOutputTokens": request.max_tokens}
        if thinking and request.effort in THINKING_BUDGETS:
            generation_config["thinkingConfig"] = {
                "thinkingBudget": THINKING_BUDGETS[request.effort]
            }
        payload: dict[str, Any] = {"contents": contents, "generationConfig": generation_config}
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if request.tools:
            payload["tools"] = [{
                "functionDeclarations": GeminiProvider.convert_tools(request.tools)
            }]
        return payload

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        payload = self.build_payload(request)
        params = {"alt": "sse"}
        try:
            async for event in self._stream_events(request.model, payload, params):
                yield event
            yield ProviderEvent(done=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 422) and "thinkingConfig" in str(payload):
                # thinkingBudget unsupported for this model — retry once without it
                payload = self.build_payload(request, thinking=False)
                try:
                    async for event in self._stream_events(request.model, payload, params):
                        yield event
                    yield ProviderEvent(done=True)
                except Exception as inner:  # noqa: BLE001 - normalized, no key material
                    raise self._friendly_error(inner) from None
                return
            raise self._friendly_error(exc) from None
        except Exception as exc:  # noqa: BLE001 - normalized below, no key material in exc
            raise self._friendly_error(exc) from None

    async def _stream_events(
        self, model: str, payload: dict[str, Any], params: dict[str, Any]
    ) -> AsyncIterator[ProviderEvent]:
        """Parse streamGenerateContent SSE chunks (raw errors propagate)."""
        async for obj in self.stream_sse(self.chat_url(model), payload, self._headers(), params):
            err = obj.get("error")
            if err:
                # mid-stream error chunk: surface it instead of finishing empty
                message = err.get("message") if isinstance(err, dict) else None
                yield ProviderEvent(error=f"provider error: {message or 'stream aborted'}")
                return
            for candidate in obj.get("candidates", []):
                for part in (candidate.get("content") or {}).get("parts", []):
                    if part.get("text"):
                        yield ProviderEvent(text=part["text"])
                    call = part.get("functionCall")
                    if call:
                        yield ProviderEvent(tool_calls=[
                            ToolCall(
                                id=f"call_{call.get('name', 'tool')}",
                                name=str(call.get("name", "")),
                                arguments=json.dumps(call.get("args") or {}),
                            )
                        ])
            meta = obj.get("usageMetadata")
            if meta:
                yield ProviderEvent(
                    usage=Usage(
                        input_tokens=meta.get("promptTokenCount"),
                        output_tokens=meta.get("candidatesTokenCount"),
                    )
                )
