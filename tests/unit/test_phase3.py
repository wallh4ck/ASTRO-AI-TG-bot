"""Phase 3 unit tests: provider adapters, registry, storage, wizards, pagination.

No network: adapter parse functions are tested directly; HTTP-touching code
paths are exercised through stubbed single-request helpers.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import ClassVar

import pytest

from astro_tg.bot.commands.models import PAGE_SIZE, paginate, render_page, total_pages
from astro_tg.bot.wizard import WizardManager, parse_choice
from astro_tg.providers.anthropic import AnthropicProvider
from astro_tg.providers.base import ModelInfo, ProviderConfig, ProviderError
from astro_tg.providers.gemini import GeminiProvider
from astro_tg.providers.openai_compatible import OpenAICompatibleProvider
from astro_tg.providers.registry import PRESET_ORDER, PRESETS, ordered_presets
from astro_tg.providers.service import ProviderService
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore

FIXTURES = Path(__file__).parents[1] / "fixtures" / "providers"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture()
def provider_store() -> ProviderStore:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for script in MIGRATIONS:
        conn.executescript(script)
    return ProviderStore(conn)


@pytest.fixture()
def secrets(tmp_path: Path) -> SecretStore:
    return SecretStore(tmp_path / "secrets.json")


# -- model list parsing (PLAN §6.3) --------------------------------------------


class TestOpenAIParsing:
    def test_parse(self) -> None:
        models = OpenAICompatibleProvider.parse_models(load_fixture("openai_models.json"))
        assert [m.id for m in models] == ["gpt-4o", "gpt-4o-mini", "o3-mini"]
        assert models[0].display_name == "gpt-4o"

    async def test_list_models_sorted_by_display_name(self) -> None:
        provider = OpenAICompatibleProvider(_cfg("http://x/v1"))

        async def fake_get(path: str, params: dict | None = None) -> dict:
            return load_fixture("openai_models.json")

        provider._get_json = fake_get  # type: ignore[method-assign]
        models = await provider.list_models()
        assert [m.id for m in models] == ["gpt-4o", "gpt-4o-mini", "o3-mini"]

    def test_empty_payload(self) -> None:
        assert OpenAICompatibleProvider.parse_models({}) == []


class TestAnthropicParsing:
    def test_parse_uses_display_name(self) -> None:
        models = AnthropicProvider.parse_models(load_fixture("anthropic_models.json"))
        assert {m.id: m.display_name for m in models} == {
            "claude-sonnet-4-5": "Claude Sonnet 4.5",
            "claude-haiku-4-5": "Claude Haiku 4.5",
        }

    async def test_pagination_follows_last_id(self) -> None:
        pages = [
            {
                "data": [{"id": "m1", "display_name": "B One"}],
                "has_more": True,
                "last_id": "m1",
            },
            {
                "data": [{"id": "m2", "display_name": "A Two"}],
                "has_more": False,
            },
        ]
        calls: list[str | None] = []

        async def fetch(after: str | None) -> dict:
            calls.append(after)
            return pages[len(calls) - 1]

        models = await AnthropicProvider.collect_pages(fetch)
        assert calls == [None, "m1"]
        # sorted by display name across pages
        assert [m.id for m in models] == ["m2", "m1"]


class TestGeminiParsing:
    def test_parse_filters_and_strips_prefix(self) -> None:
        models = GeminiProvider.parse_models(load_fixture("gemini_models.json"))
        ids = [m.id for m in models]
        assert ids == ["gemini-2.5-pro", "gemini-2.5-flash"]  # embedding model excluded
        assert not any("/" in i for i in ids)
        assert models[0].display_name == "Gemini 2.5 Pro"


def _cfg(base_url: str, **kw: object) -> ProviderConfig:
    return ProviderConfig(preset_id="test", base_url=base_url, **kw)  # type: ignore[arg-type]


# -- registry (PLAN §6.1) -------------------------------------------------------


class TestRegistry:
    def test_all_presets_present(self) -> None:
        assert set(PRESET_ORDER) == set(PRESETS)
        assert PRESET_ORDER == [
            "anthropic", "openai", "gemini", "openrouter", "deepseek",
            "xai", "llama.cpp", "opencode", "custom",
        ]

    def test_ordered_presets_matches_order(self) -> None:
        assert [p.id for p in ordered_presets()] == PRESET_ORDER

    def test_llama_cpp_local_no_key(self) -> None:
        p = PRESETS["llama.cpp"]
        assert p.base_url == "http://localhost:8080/v1"
        assert p.requires_api_key is False
        assert p.supports_tools is False

    def test_opencode_paths_and_session_header(self) -> None:
        p = PRESETS["opencode"]
        assert p.base_url == "https://opencode.ai"
        assert p.models_path == "/inference/go/v1/models"
        assert p.chat_path == "/inference/go/openai/v1/chat/completions"
        assert p.session_header == "x-opencode-session"

    def test_custom_asks_base_url(self) -> None:
        assert PRESETS["custom"].asks_base_url is True
        assert PRESETS["custom"].base_url is None


# -- credential storage roundtrip -------------------------------------------------


class TestCredentialStorage:
    def test_roundtrip_key_in_secretstore_not_sqlite(
        self, provider_store: ProviderStore, secrets: SecretStore, tmp_path: Path
    ) -> None:
        service = ProviderService(secrets, provider_store)
        preset = PRESETS["openai"]
        record = service.save(42, preset, preset.base_url or "", "sk-secret-value-123")

        assert provider_store.get(42, "openai") is not None
        assert secrets.require("provider:42:openai") == "sk-secret-value-123"
        assert record.secret_key == "provider:42:openai"

        # the API key must not appear anywhere in the SQLite tables
        db_text = "\n".join(
            str(tuple(r))
            for r in provider_store.db.execute("SELECT * FROM providers")
        ) + "\n".join(
            str(tuple(r)) for r in provider_store.db.execute("SELECT * FROM provider_models")
        )
        assert "sk-secret-value-123" not in db_text

    def test_opencode_save_injects_session_header(
        self, provider_store: ProviderStore, secrets: SecretStore
    ) -> None:
        service = ProviderService(secrets, provider_store)
        preset = PRESETS["opencode"]
        record = service.save(7, preset, preset.base_url or "", None)
        header = record.extra_headers["x-opencode-session"]
        assert len(header) == 36 and header.count("-") == 4  # uuid4 shape

    def test_build_uses_stored_key(self, provider_store: ProviderStore, secrets: SecretStore) -> None:
        service = ProviderService(secrets, provider_store)
        preset = PRESETS["anthropic"]
        service.save(1, preset, preset.base_url or "", "ant-key-xyz")
        adapter = service.build(provider_store.get(1, "anthropic"))  # type: ignore[arg-type]
        assert adapter.config.api_key == "ant-key-xyz"
        assert adapter._headers()["anthropic-version"] == "2023-06-01"
        assert adapter._headers()["x-api-key"] == "ant-key-xyz"

    def test_delete_removes_secret_and_row(
        self, provider_store: ProviderStore, secrets: SecretStore
    ) -> None:
        service = ProviderService(secrets, provider_store)
        preset = PRESETS["openai"]
        service.save(5, preset, preset.base_url or "", "k")
        service.delete(5, "openai")
        assert provider_store.get(5, "openai") is None
        assert secrets.get("provider:5:openai") is None

    def test_gemini_key_in_header_not_query(
        self, provider_store: ProviderStore, secrets: SecretStore
    ) -> None:
        service = ProviderService(secrets, provider_store)
        preset = PRESETS["gemini"]
        service.save(9, preset, preset.base_url or "", "goog-key")
        adapter = service.build(provider_store.get(9, "gemini"))  # type: ignore[arg-type]
        headers = adapter._headers()
        assert headers["x-goog-api-key"] == "goog-key"
        assert all("key" not in k.lower() for k in headers if k != "x-goog-api-key")


# -- model cache -------------------------------------------------------------------


class TestModelCache:
    def test_cache_roundtrip_and_ttl(self, provider_store: ProviderStore) -> None:
        models = [ModelInfo(id="m1", display_name="M1"), ModelInfo(id="m2", display_name="M2")]
        provider_store.replace_models(3, "openai", models)
        assert [m.id for m in provider_store.cached_models(3, "openai") or []] == ["m1", "m2"]

        provider_store.db.execute(
            "UPDATE provider_models SET cached_at = cached_at - 3600 WHERE telegram_id=3"
        )
        provider_store.db.commit()
        assert provider_store.cached_models(3, "openai") is None

    def test_replace_overwrites(self, provider_store: ProviderStore) -> None:
        provider_store.replace_models(3, "openai", [ModelInfo(id="a", display_name="a")])
        provider_store.replace_models(3, "openai", [ModelInfo(id="b", display_name="b")])
        cached = provider_store.cached_models(3, "openai") or []
        assert [m.id for m in cached] == ["b"]

    async def test_fetch_models_uses_cache(self, provider_store: ProviderStore,
                                           secrets: SecretStore) -> None:
        service = ProviderService(secrets, provider_store)
        service.save(11, PRESETS["openai"], PRESETS["openai"].base_url or "", "k")
        provider_store.replace_models(
            11, "openai", [ModelInfo(id="cached-model", display_name="Cached")]
        )
        result = await service.fetch_models(11, "openai")  # no network: cache hit
        assert [m.id for m in result] == ["cached-model"]

    async def test_fetch_models_unconnected_raises(self, provider_store: ProviderStore,
                                                   secrets: SecretStore) -> None:
        service = ProviderService(secrets, provider_store)
        with pytest.raises(ProviderError):
            await service.fetch_models(99, "openai", refresh=True)


# -- wizard state machine -------------------------------------------------------------


class TestWizardManager:
    def test_start_get_advance(self) -> None:
        mgr = WizardManager()
        w = mgr.start(1, "login", "provider")
        assert mgr.get(1) is w
        w.state = "key"
        assert mgr.get(1, "login").state == "key"
        assert mgr.get(1, "models") is None  # wrong kind

    def test_cancel(self) -> None:
        mgr = WizardManager()
        mgr.start(1, "login", "provider")
        assert mgr.cancel(1) is not None
        assert mgr.get(1) is None
        assert mgr.cancel(1) is None

    def test_timeout_expires_wizard(self) -> None:
        clock = {"t": 0.0}
        mgr = WizardManager(now=lambda: clock["t"])
        mgr.start(1, "login", "provider")
        clock["t"] = 599.0
        assert mgr.get(1) is not None
        clock["t"] = 601.0
        assert mgr.get(1) is None

    def test_touch_resets_deadline(self) -> None:
        clock = {"t": 0.0}
        mgr = WizardManager(now=lambda: clock["t"])
        w = mgr.start(1, "login", "provider")
        clock["t"] = 500.0
        mgr.touch(w)
        clock["t"] = 1000.0
        assert mgr.get(1) is not None

    def test_parse_choice(self) -> None:
        assert parse_choice(" 3 ") == 3
        assert parse_choice("12") == 12
        assert parse_choice("abc") is None
        assert parse_choice("-") is None
        assert parse_choice("") is None


# -- pagination -----------------------------------------------------------------------


class TestPagination:
    MODELS: ClassVar[list[ModelInfo]] = [
        ModelInfo(id=f"m{i}", display_name=f"Model {i}") for i in range(25)
    ]

    def test_page_size_is_10(self) -> None:
        assert PAGE_SIZE == 10

    def test_total_pages(self) -> None:
        assert total_pages([]) == 1
        assert total_pages(self.MODELS[:10]) == 1
        assert total_pages(self.MODELS[:11]) == 2
        assert total_pages(self.MODELS) == 3

    def test_paginate_slices(self) -> None:
        assert len(paginate(self.MODELS, 0)) == 10
        assert len(paginate(self.MODELS, 1)) == 10
        assert len(paginate(self.MODELS, 2)) == 5
        assert paginate(self.MODELS, 3) == []
        assert paginate(self.MODELS, 0)[0].id == "m0"
        assert paginate(self.MODELS, 2)[0].id == "m20"

    def test_render_page_numbers_are_global(self) -> None:
        text = render_page(self.MODELS, 1, "Test")
        assert "page 2/3" in text
        assert "  11. Model 10" in text
        assert "/models next" in text
        assert "/model &lt;id&gt;" in text


# -- dispatcher wiring smoke test (no network, fake bot) ---------------------------


class FakeBot:
    """Just enough Bot for the command handlers: send + delete."""

    id = 999  # aiogram FSM middleware reads bot.id

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.deleted: list[int] = []

    async def send_message(self, chat_id: int, text: str, parse_mode: object = None) -> object:
        from types import SimpleNamespace

        self.sent.append(text)
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append(message_id)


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


class TestDispatcherSmoke:
    """End-to-end wiring check with a fake bot; no network, no real Telegram.

    The dispatcher comes from the session-scoped `dp` fixture in conftest.py
    (module-level aiogram Routers attach to only one Dispatcher per process);
    per-test state (stores, wizards) is injected as workflow data on each
    feed_update call.
    """

    @pytest.fixture()
    async def app(self, dp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from types import SimpleNamespace

        from astro_tg.storage.sessions import SessionStore

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        secrets = SecretStore(tmp_path / "secrets.json")
        providers = ProviderService(secrets, ProviderStore(conn))
        wizards = WizardManager()

        # stub the only network touchpoints of the anthropic adapter
        async def fake_validate(self: AnthropicProvider) -> None:
            return None

        async def fake_models(self: AnthropicProvider) -> list[ModelInfo]:
            return AnthropicProvider.parse_models(load_fixture("anthropic_models.json"))

        monkeypatch.setattr(AnthropicProvider, "validate_credentials", fake_validate)
        monkeypatch.setattr(AnthropicProvider, "list_models", fake_models)

        bot = FakeBot()

        async def send(text: str) -> str:
            seen = len(bot.sent)
            await dp.feed_update(
                bot, _update(text), store=store, secrets=secrets,
                providers=providers, wizards=wizards,
            )
            return "\n".join(bot.sent[seen:])

        return SimpleNamespace(
            bot=bot, store=store, secrets=secrets, providers=providers, send=send
        )

    async def test_login_full_wizard(self, app) -> None:
        reply = await app.send("/login")
        assert "connect a provider" in reply

        reply = await app.send("1")  # Anthropic
        assert "NEXT message" in reply

        reply = await app.send("sk-ant-test-key-000000000000")
        assert app.bot.deleted == [10]  # key message deleted first
        assert "connected Anthropic Claude" in reply
        assert app.secrets.require("provider:1:anthropic") == "sk-ant-test-key-000000000000"

    async def test_models_and_selection(self, app) -> None:
        await app.send("/login")
        await app.send("1")
        await app.send("sk-ant-test-key-000000000000")

        reply = await app.send("/models")
        assert "models for Anthropic Claude" in reply
        assert "Claude Sonnet 4.5" in reply

        reply = await app.send("1")
        assert "model set: <code>claude-haiku-4-5</code>" in reply
        session = app.store.get_active(1)
        assert session is not None
        assert session.provider == "anthropic"
        assert session.model == "claude-haiku-4-5"

    async def test_logout_confirm_flow(self, app) -> None:
        await app.send("/login")
        await app.send("1")
        await app.send("sk-ant-test-key-000000000000")

        reply = await app.send("/logout")
        assert "disconnect which provider" in reply
        reply = await app.send("1")
        assert "reply 1 again to confirm" in reply
        reply = await app.send("1")
        assert "disconnected Anthropic Claude" in reply
        assert app.providers.list(1) == []
        assert app.secrets.get("provider:1:anthropic") is None

    async def test_cancel_aborts_wizard(self, app) -> None:
        await app.send("/login")
        reply = await app.send("/cancel")
        assert "wizard cancelled" in reply
        reply = await app.send("1")  # no wizard active: number is ignored
        assert "connect a provider" not in reply

    async def test_login_bad_number_keeps_wizard(self, app) -> None:
        await app.send("/login")
        reply = await app.send("99")
        assert "reply with a number from the list" in reply
        reply = await app.send("1")  # wizard still alive: proceeds to key prompt
        assert "NEXT message" in reply
