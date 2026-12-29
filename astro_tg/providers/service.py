"""ProviderService: glue between registry presets, stored connections and secrets.

Owns the rule that API keys live ONLY in the SecretStore, under
"provider:{user_id}:{preset_id}" — SQLite keeps just the key name.
"""

from __future__ import annotations

import uuid

from astro_tg.storage.providers import ProviderRecord, ProviderStore
from astro_tg.storage.secrets import SecretStore

from .base import ModelInfo, Provider, ProviderConfig, ProviderError
from .registry import PRESETS, Preset


class ProviderService:
    def __init__(self, secrets: SecretStore, store: ProviderStore) -> None:
        self.secrets = secrets
        self.store = store

    # -- credentials -------------------------------------------------------------

    @staticmethod
    def secret_key(user_id: int, preset_id: str) -> str:
        return f"provider:{user_id}:{preset_id}"

    def _session_header(self, preset: Preset) -> dict[str, str]:
        """Stable UUID in the preset's session header (OpenCode compat)."""
        return {preset.session_header: str(uuid.uuid4())} if preset.session_header else {}

    def build_config(
        self,
        preset: Preset,
        base_url: str,
        api_key: str | None,
        extra_headers: dict[str, str],
    ) -> ProviderConfig:
        return ProviderConfig(
            preset_id=preset.id,
            base_url=base_url,
            api_key=api_key,
            models_path=preset.models_path,
            chat_path=preset.chat_path,
            extra_headers=extra_headers,
            supports_tools=preset.supports_tools,
        )

    def build_from_preset(
        self, preset: Preset, base_url: str, api_key: str | None
    ) -> Provider:
        """Fresh, unsaved adapter (for validation before storing anything)."""
        return preset.adapter(self.build_config(preset, base_url, api_key, self._session_header(preset)))

    def build(self, record: ProviderRecord) -> Provider:
        """Adapter for an already-saved connection (key fetched from SecretStore)."""
        preset = PRESETS[record.preset_id]
        api_key = self.secrets.get(record.secret_key)
        return preset.adapter(
            self.build_config(preset, record.base_url, api_key, record.extra_headers)
        )

    def build_for(self, user_id: int, preset_id: str) -> Provider | None:
        """Adapter for the user's saved connection, or None if not connected."""
        record = self.store.get(user_id, preset_id)
        return self.build(record) if record else None

    def save(
        self,
        user_id: int,
        preset: Preset,
        base_url: str,
        api_key: str | None,
    ) -> ProviderRecord:
        """Persist a validated connection: key into SecretStore, metadata into SQLite."""
        record = ProviderRecord(
            telegram_id=user_id,
            preset_id=preset.id,
            display_name=preset.name,
            base_url=base_url,
            secret_key=self.secret_key(user_id, preset.id),
            extra_headers=self._session_header(preset),
            supports_tools=preset.supports_tools,
        )
        if api_key:
            self.secrets.set(record.secret_key, api_key)
        self.store.upsert(record)
        return record

    def delete(self, user_id: int, preset_id: str) -> None:
        record = self.store.get(user_id, preset_id)
        if record is None:
            return
        self.secrets.delete(record.secret_key)
        self.store.delete(user_id, preset_id)

    def list(self, user_id: int) -> list[ProviderRecord]:
        return self.store.list_for_user(user_id)

    # -- models ---------------------------------------------------------------------

    async def fetch_models(
        self, user_id: int, preset_id: str, refresh: bool = False
    ) -> list[ModelInfo]:
        """Model list from cache (10 min) or live fetch; refresh forces refetch."""
        if not refresh:
            cached = self.store.cached_models(user_id, preset_id)
            if cached is not None:
                return cached
        record = self.store.get(user_id, preset_id)
        if record is None:
            raise ProviderError(f"provider {preset_id} is not connected — use /login")
        adapter = self.build(record)
        try:
            models = await adapter.list_models()
        finally:
            await adapter.close()
        self.store.replace_models(user_id, preset_id, models)
        return models
