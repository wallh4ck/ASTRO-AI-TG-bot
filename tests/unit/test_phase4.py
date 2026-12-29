"""Phase 4 unit tests: chat agent loop without tools.

Zero network: the provider service is stubbed with FakeProvider objects and
the dispatcher is driven through a fake bot (same style as test_phase3).
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from astro_tg.agent.orchestrator import (
    ALREADY_WORKING,
    NOT_CONNECTED_HINT,
    AgentLoop,
    format_tokens_per_second,
)
from astro_tg.bot.spinner import SPINNER_VERBS, STAR_FRAMES, random_spinner, star_frames
from astro_tg.providers.anthropic import AnthropicProvider
from astro_tg.providers.base import ChatRequest, ProviderConfig, ProviderEvent, Usage
from astro_tg.providers.gemini import GeminiProvider
from astro_tg.providers.openai_compatible import OpenAICompatibleProvider
from astro_tg.providers.registry import PRESETS
from astro_tg.providers.service import ProviderService
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore

# -- spinner ------------------------------------------------------------------------


class TestSpinner:
    def test_verbs_non_empty_and_elliptic(self) -> None:
        assert len(SPINNER_VERBS) >= 20
        assert "Orbiting" in SPINNER_VERBS
        assert "Consulting star charts" in SPINNER_VERBS

    def test_random_spinner_returns_verb_with_ellipsis(self) -> None:
        for _ in range(20):
            verb = random_spinner()
            assert verb.endswith("…")
            assert verb.removesuffix("…") in SPINNER_VERBS

    def test_star_frames_exact_order(self) -> None:
        assert star_frames() == ["·", "✧", "✦", "✧"]
        assert STAR_FRAMES == ["·", "✧", "✦", "✧"]


class TestTokensPerSecond:
    def test_decimal_below_10(self) -> None:
        assert format_tokens_per_second(Usage(output_tokens=5), 1.0) == "5.0"
        assert format_tokens_per_second(Usage(output_tokens=9), 2.0) == "4.5"

    def test_integer_at_10_and_above(self) -> None:
        assert format_tokens_per_second(Usage(output_tokens=100), 5.0) == "20"
        assert format_tokens_per_second(Usage(output_tokens=10), 1.0) == "10"

    def test_missing_usage_or_duration(self) -> None:
        assert format_tokens_per_second(None, 1.0) is None
        assert format_tokens_per_second(Usage(output_tokens=None), 1.0) is None
        assert format_tokens_per_second(Usage(output_tokens=5), 0.0) is None


# -- effort mapping per adapter (payload construction, zero network) -----------------


class TestEffortMapping:
    REQ = ChatRequest(
        model="m",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
    )

    def test_openai_reasoning_effort(self) -> None:
        for effort in ("medium", "high"):
            payload = OpenAICompatibleProvider.build_payload(
                ChatRequest(model="m", effort=effort)
            )
            assert payload["reasoning_effort"] == effort
            assert payload["stream"] is True
            assert payload["stream_options"] == {"include_usage": True}
        # "low" is the API default: omitted so strict endpoints accept the body
        low = OpenAICompatibleProvider.build_payload(ChatRequest(model="m", effort="low"))
        assert "reasoning_effort" not in low
        no_usage = OpenAICompatibleProvider.build_payload(self.REQ, include_usage=False)
        assert "stream_options" not in no_usage

    def test_anthropic_thinking_budgets(self) -> None:
        low = AnthropicProvider.build_payload(ChatRequest(model="m", effort="low", messages=self.REQ.messages))
        assert "thinking" not in low
        medium = AnthropicProvider.build_payload(ChatRequest(model="m", effort="medium", messages=self.REQ.messages))
        assert medium["thinking"] == {"type": "enabled", "budget_tokens": 2048}
        high = AnthropicProvider.build_payload(ChatRequest(model="m", effort="high", messages=self.REQ.messages))
        assert high["thinking"]["budget_tokens"] == 8192
        # system prompt moves to the top level, not into messages
        assert medium["system"] == "sys"
        assert all(m["role"] in ("user", "assistant") for m in medium["messages"])

    def test_gemini_thinking_budgets(self) -> None:
        low = GeminiProvider.build_payload(ChatRequest(model="m", effort="low", messages=self.REQ.messages))
        assert low["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
        medium = GeminiProvider.build_payload(ChatRequest(model="m", effort="medium", messages=self.REQ.messages))
        assert medium["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 2048}
        high = GeminiProvider.build_payload(ChatRequest(model="m", effort="high", messages=self.REQ.messages))
        assert high["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 8192}
        # system prompt → systemInstruction; assistant → model role
        assert low["systemInstruction"]["parts"][0]["text"] == "sys"
        assert low["contents"][0]["role"] == "user"

    def test_gemini_chat_url(self) -> None:
        provider = GeminiProvider(
            ProviderConfig(preset_id="gemini", base_url="https://x", chat_path="/v1beta/models")
        )
        assert provider.chat_url("gemini-pro").endswith(
            "/v1beta/models/gemini-pro:streamGenerateContent"
        )


# -- fake provider and bot -------------------------------------------------------------


class FakeProvider:
    """Records requests; replays canned events, optionally gated/slowed."""

    def __init__(
        self,
        events: list[ProviderEvent] | None = None,
        first_chunk_gate: asyncio.Event | None = None,
        chunk_delay: float = 0.0,
    ) -> None:
        self.events = events or []
        self.gate = first_chunk_gate
        self.chunk_delay = chunk_delay
        self.requests: list[ChatRequest] = []

    async def stream_chat(self, request: ChatRequest):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        seen_text = False
        for event in self.events:
            if event.text and not seen_text:
                if self.gate is not None:
                    await self.gate.wait()
                seen_text = True
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            yield event

    async def close(self) -> None:
        return None


class FakeBot:
    """Just enough Bot: send + delete + edit_message_text."""

    id = 999  # aiogram FSM middleware reads bot.id

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.deleted: list[int] = []
        self.edited: list[str] = []

    async def send_message(self, chat_id: int, text: str, parse_mode: object = None) -> object:
        self.sent.append(text)
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append(message_id)

    async def edit_message_text(
        self, text: str, chat_id: int | None = None, message_id: int | None = None
    ) -> None:
        self.edited.append(text)


def _update(text: str, chat_id: int = 1, user_id: int = 1) -> object:
    from datetime import UTC, datetime

    from aiogram.types import Chat, Message, Update, User

    msg = Message.model_construct(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat.model_construct(id=chat_id, type="private"),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="T"),
        text=text,
    )
    return Update.model_construct(update_id=1, message=msg)


PLAIN_EVENTS: ClassVar[list[ProviderEvent]] = [
    ProviderEvent(text="Hello "),
    ProviderEvent(text="world"),
    ProviderEvent(usage=Usage(input_tokens=10, output_tokens=5)),
    ProviderEvent(done=True),
]


@pytest.fixture()
async def app(dp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for script in MIGRATIONS:
        conn.executescript(script)
    store = SessionStore(conn)
    secrets = SecretStore(tmp_path / "secrets.json")
    providers = ProviderService(secrets, ProviderStore(conn))
    from astro_tg.bot.wizard import WizardManager

    wizards = WizardManager()
    agent = AgentLoop(store, providers)
    bot = FakeBot()

    async def send(text: str, chat_id: int = 1) -> str:
        seen = len(bot.sent)
        await dp.feed_update(
            bot, _update(text, chat_id=chat_id), store=store, secrets=secrets,
            providers=providers, wizards=wizards, agent=agent,
        )
        return "\n".join(bot.sent[seen:])

    def connect(provider_id: str = "anthropic", model: str = "fake-model") -> None:
        preset = PRESETS[provider_id]
        providers.save(1, preset, preset.base_url or "", "test-key")
        session = store.get_active(1) or store.create(1)
        store.set_model(session.id, provider_id, model)

    def use_fake(fake: FakeProvider) -> None:
        monkeypatch.setattr(providers, "build_for", lambda user_id, preset_id: fake)

    return SimpleNamespace(
        bot=bot, store=store, secrets=secrets, providers=providers, wizards=wizards,
        agent=agent, send=send, connect=connect, use_fake=use_fake,
    )


# -- answer flow -----------------------------------------------------------------------


class TestAnswerFlow:
    async def test_placeholder_deleted_and_footer(
        self, app, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from astro_tg.agent import orchestrator

        monkeypatch.setattr(orchestrator, "ANIMATION_PERIOD", 0.01)
        app.connect()
        fake = FakeProvider(list(PLAIN_EVENTS))
        app.use_fake(fake)

        await app.send("hello")
        await app.agent.wait(1)
        assert re.match(r"^[·✧✦] .*…$", app.bot.sent[0])  # placeholder was sent first

        assert 1001 in app.bot.deleted  # placeholder deleted
        final = app.bot.sent[-1]
        assert "Hello world" in final
        assert re.search(
            r"<blockquote>Astro RnD / fake-model / [\d.]+ t/s</blockquote>$", final
        )
        # messages saved to history
        session = app.store.get_active(1)
        assert session is not None
        assert app.store.history(session.id) == [
            ("user", "hello"),
            ("assistant", "Hello world"),
        ]
        # the request carried system identity + context-active history
        request = fake.requests[0]
        assert request.messages[0]["role"] == "system"
        assert request.messages[-1] == {"role": "user", "content": "hello"}
        assert request.model == "fake-model"
        # placeholder is no longer tracked for wipe, the answer is
        assert 1001 not in app.store.tracked_messages(1)
        assert 1002 in app.store.tracked_messages(1)

    async def test_model_output_html_escaped(self, app) -> None:
        app.connect()
        events = [
            ProviderEvent(text="<script>alert(1)</script> & <b>bold</b>"),
            ProviderEvent(done=True),
        ]
        app.use_fake(FakeProvider(events))
        await app.send("hi")
        await app.agent.wait(1)
        final = app.bot.sent[-1]
        assert "<script>" not in final
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in final
        assert "&amp; &lt;b&gt;bold&lt;/b&gt;" in final

    async def test_footer_without_usage(self, app) -> None:
        app.connect()
        app.use_fake(FakeProvider([ProviderEvent(text="ok"), ProviderEvent(done=True)]))
        await app.send("hi")
        await app.agent.wait(1)
        assert app.bot.sent[-1].endswith("<blockquote>Astro RnD / fake-model</blockquote>")

    async def test_not_connected_hint(self, app) -> None:
        app.store.create(1)  # session without provider/model
        reply = await app.send("hi")
        assert NOT_CONNECTED_HINT in reply
        assert len(app.bot.sent) == 1  # no placeholder, no answer

    async def test_second_message_while_generating(self, app) -> None:
        app.connect()
        gate = asyncio.Event()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS), first_chunk_gate=gate))
        await app.send("first")
        reply = await app.send("second")
        assert ALREADY_WORKING in reply
        gate.set()
        await app.agent.wait(1)
        session = app.store.get_active(1)
        assert session is not None
        roles = [role for role, _ in app.store.history(session.id)]
        assert roles == ["user", "assistant"]  # "second" never entered history

    async def test_placeholder_animates_while_thinking(
        self, app, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from astro_tg.agent import orchestrator

        monkeypatch.setattr(orchestrator, "ANIMATION_PERIOD", 0.01)
        app.connect()
        gate = asyncio.Event()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS), first_chunk_gate=gate))
        await app.send("slow question")
        await asyncio.sleep(0.2)  # several animation frames while gated
        assert len(app.bot.edited) >= 3
        assert app.bot.edited[0].startswith("✧ ")  # next frame after the initial ·
        for text in app.bot.edited:
            frame, _, verb = text.partition(" ")
            assert frame in ("·", "✧", "✦")
            assert verb in {f"{v}…" for v in SPINNER_VERBS}
        gate.set()
        await app.agent.wait(1)
        edits_after = len(app.bot.edited)
        await asyncio.sleep(0.05)
        assert len(app.bot.edited) == edits_after  # animation stopped on first chunk


# -- /cancel and /retry -----------------------------------------------------------------


class TestCancelRetry:
    async def test_cancel_aborts_generation(self, app) -> None:
        app.connect()
        gate = asyncio.Event()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS), first_chunk_gate=gate))
        await app.send("long question")
        await asyncio.sleep(0.05)

        reply = await app.send("/cancel")
        assert "cancelled" in reply
        await app.agent.wait(1)
        gate.set()  # release even though the task was cancelled
        await asyncio.sleep(0.05)

        assert 1001 in app.bot.deleted  # placeholder deleted
        assert not any("<blockquote>" in t for t in app.bot.sent)  # no answer sent
        session = app.store.get_active(1)
        assert session is not None
        assert app.store.history(session.id) == [("user", "long question")]

    async def test_cancel_without_generation_cancels_wizard(self, app) -> None:
        await app.send("/login")
        reply = await app.send("/cancel")
        assert "wizard cancelled" in reply

    async def test_retry_reuses_stored_user_message(self, app) -> None:
        app.connect()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS)))
        await app.send("original question")
        await app.agent.wait(1)

        fake2 = FakeProvider([ProviderEvent(text="second answer"), ProviderEvent(done=True)])
        app.use_fake(fake2)
        await app.send("/retry")
        await app.agent.wait(1)

        session = app.store.get_active(1)
        assert session is not None
        assert app.store.history(session.id) == [
            ("user", "original question"),
            ("assistant", "Hello world"),
            ("assistant", "second answer"),
        ]
        # the retried request reused the stored user message (not duplicated)
        assert fake2.requests[0].messages.count(
            {"role": "user", "content": "original question"}
        ) == 1
        assert {"role": "user", "content": "original question"} in fake2.requests[0].messages

    async def test_retry_nothing_to_retry(self, app) -> None:
        app.store.create(1)
        reply = await app.send("/retry")
        assert "nothing to retry" in reply


# -- /usage and /status -------------------------------------------------------------------


class TestUsageStatus:
    async def test_usage_sums_tokens(self, app) -> None:
        app.connect()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS)))
        await app.send("one")
        await app.agent.wait(1)
        await app.send("two")
        await app.agent.wait(1)

        reply = await app.send("/usage")
        assert "session" in reply
        assert "20 in / 10 out tokens (2 replies)" in reply  # per-session sums
        assert "total (this chat): 20 in / 10 out tokens (2 replies)" in reply

    async def test_status_shows_generating(self, app) -> None:
        app.connect()
        reply = await app.send("/status")
        assert "generating: no" in reply
        gate = asyncio.Event()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS), first_chunk_gate=gate))
        await app.send("busy question")
        reply = await app.send("/status")
        assert "generating: yes" in reply
        gate.set()
        await app.agent.wait(1)


# -- /compact -----------------------------------------------------------------------------


class TestCompact:
    async def test_compact_full_flow(self, app) -> None:
        app.connect()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS)))
        await app.send("important fact: answer is 42")
        await app.agent.wait(1)
        app.use_fake(
            FakeProvider([ProviderEvent(text="User asked; answer is 42."), ProviderEvent(done=True)])
        )
        before_ids = set(app.store.tracked_messages(1))

        seen = len(app.bot.sent)
        await app.send("/compact")
        await app.agent.wait(1)  # /compact runs as a managed task now
        reply = "\n".join(app.bot.sent[seen:])
        assert reply.split("\n")[0].startswith("· ")  # compaction placeholder

        session = app.store.get_active(1)
        assert session is not None
        history = app.store.history(session.id)
        assert history[-1] == ("summary", "User asked; answer is 42.")
        # old messages inactive for context, summary active
        assert app.store.history(session.id, active_only=True) == [
            ("summary", "User asked; answer is 42.")
        ]
        # chat wiped: old tracked ids deleted, new card + note tracked
        assert before_ids <= set(app.bot.deleted)
        assert "session compacted" in app.bot.sent[-1]
        assert "ASTRO TG" in app.bot.sent[-2]  # mascot session card

    async def test_compact_needs_provider(self, app) -> None:
        session = app.store.create(1)
        app.store.add_message(session.id, "user", "hello")
        seen = len(app.bot.sent)
        await app.send("/compact")
        await app.agent.wait(1)
        assert "compaction needs a connected provider" in "\n".join(app.bot.sent[seen:])

    async def test_compact_empty_session(self, app) -> None:
        app.connect()
        seen = len(app.bot.sent)
        await app.send("/compact")
        await app.agent.wait(1)
        assert "nothing to compact" in "\n".join(app.bot.sent[seen:])


# -- wizard interaction ---------------------------------------------------------------------


class TestWizardGuard:
    async def test_chat_handler_ignores_text_while_wizard_active(self, app) -> None:
        app.connect()
        app.use_fake(FakeProvider(list(PLAIN_EVENTS)))
        await app.send("/login")
        reply = await app.send("1")  # wizard answer, not an agent question
        assert "NEXT message" in reply  # login wizard consumed it
        await asyncio.sleep(0.05)
        assert not any(re.match(r"^[·✧✦] .*…$", t) for t in app.bot.sent)  # no placeholder
        assert app.agent.is_running(1) is False
