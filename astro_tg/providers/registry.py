"""Preset registry for /login (PLAN §6.1).

Each preset fixes the adapter class, default endpoints and which
wizard prompts (if any) it needs.
"""

from __future__ import annotations

from dataclasses import dataclass

from .anthropic import AnthropicProvider
from .base import Provider
from .gemini import GeminiProvider
from .openai_compatible import OpenAICompatibleProvider


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    adapter: type[Provider]
    base_url: str | None = None
    models_path: str = "/models"
    chat_path: str = "/chat/completions"
    requires_api_key: bool = True
    supports_tools: bool = True
    session_header: str | None = None
    asks_base_url: bool = False  # custom: wizard prompts for the base URL


PRESETS: dict[str, Preset] = {
    p.id: p
    for p in [
        Preset(
            id="anthropic",
            name="Anthropic Claude",
            adapter=AnthropicProvider,
            base_url="https://api.anthropic.com",
            models_path="/v1/models",
            chat_path="/v1/messages",
        ),
        Preset(
            id="openai",
            name="OpenAI",
            adapter=OpenAICompatibleProvider,
            base_url="https://api.openai.com/v1",
        ),
        Preset(
            id="gemini",
            name="Google Gemini",
            adapter=GeminiProvider,
            base_url="https://generativelanguage.googleapis.com",
            models_path="/v1beta/models",
            chat_path="/v1beta/models",
        ),
        Preset(
            id="openrouter",
            name="OpenRouter",
            adapter=OpenAICompatibleProvider,
            base_url="https://openrouter.ai/api/v1",
        ),
        Preset(
            id="deepseek",
            name="DeepSeek",
            adapter=OpenAICompatibleProvider,
            base_url="https://api.deepseek.com/v1",
        ),
        Preset(
            id="xai",
            name="xAI (Grok)",
            adapter=OpenAICompatibleProvider,
            base_url="https://api.x.ai/v1",
        ),
        Preset(
            id="llama.cpp",
            name="llama.cpp (local)",
            adapter=OpenAICompatibleProvider,
            base_url="http://localhost:8080/v1",
            requires_api_key=False,
            supports_tools=False,
        ),
        Preset(
            id="opencode",
            name="OpenCode",
            adapter=OpenAICompatibleProvider,
            base_url="https://opencode.ai",
            models_path="/inference/go/v1/models",
            chat_path="/inference/go/openai/v1/chat/completions",
            session_header="x-opencode-session",
        ),
        Preset(
            id="custom",
            name="Custom OpenAI-compatible",
            adapter=OpenAICompatibleProvider,
            base_url=None,
            requires_api_key=False,  # wizard asks; "-" means no key
            asks_base_url=True,
        ),
    ]
}

# Display order for the /login numbered list (PLAN §6.1).
PRESET_ORDER: list[str] = [
    "anthropic",
    "openai",
    "gemini",
    "openrouter",
    "deepseek",
    "xai",
    "llama.cpp",
    "opencode",
    "custom",
]


def ordered_presets() -> list[Preset]:
    return [PRESETS[preset_id] for preset_id in PRESET_ORDER]
