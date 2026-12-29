"""Provider connections and model-list cache, per user (migration v2).

API keys are NEVER stored here — only the SecretStore key name.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field

from astro_tg.providers.base import ModelInfo

MODEL_CACHE_TTL = 600.0  # 10 minutes (PLAN §6.3)


@dataclass
class ProviderRecord:
    telegram_id: int
    preset_id: str
    display_name: str
    base_url: str
    secret_key: str
    extra_headers: dict[str, str] = field(default_factory=dict)
    supports_tools: bool = True


def _now() -> float:
    return time.time()


class ProviderStore:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    # -- connections -----------------------------------------------------------

    def upsert(self, record: ProviderRecord) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO providers (telegram_id, preset_id, display_name, base_url,"
                " extra_headers, secret_key, supports_tools) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT (telegram_id, preset_id) DO UPDATE SET"
                " display_name=excluded.display_name, base_url=excluded.base_url,"
                " extra_headers=excluded.extra_headers, secret_key=excluded.secret_key,"
                " supports_tools=excluded.supports_tools",
                (
                    record.telegram_id,
                    record.preset_id,
                    record.display_name,
                    record.base_url,
                    json.dumps(record.extra_headers),
                    record.secret_key,
                    int(record.supports_tools),
                ),
            )

    def _row_to_record(self, row: sqlite3.Row) -> ProviderRecord:
        return ProviderRecord(
            telegram_id=row["telegram_id"],
            preset_id=row["preset_id"],
            display_name=row["display_name"],
            base_url=row["base_url"],
            secret_key=row["secret_key"],
            extra_headers=json.loads(row["extra_headers"]),
            supports_tools=bool(row["supports_tools"]),
        )

    def get(self, user_id: int, preset_id: str) -> ProviderRecord | None:
        row = self.db.execute(
            "SELECT * FROM providers WHERE telegram_id=? AND preset_id=?",
            (user_id, preset_id),
        ).fetchone()
        return self._row_to_record(row) if row else None

    def list_for_user(self, user_id: int) -> list[ProviderRecord]:
        rows = self.db.execute(
            "SELECT * FROM providers WHERE telegram_id=? ORDER BY preset_id",
            (user_id,),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def delete(self, user_id: int, preset_id: str) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM providers WHERE telegram_id=? AND preset_id=?",
                (user_id, preset_id),
            )
            self.db.execute(
                "DELETE FROM provider_models WHERE telegram_id=? AND preset_id=?",
                (user_id, preset_id),
            )

    # -- model cache -------------------------------------------------------------

    def replace_models(self, user_id: int, preset_id: str, models: list[ModelInfo]) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM provider_models WHERE telegram_id=? AND preset_id=?",
                (user_id, preset_id),
            )
            self.db.executemany(
                "INSERT INTO provider_models (telegram_id, preset_id, model_id,"
                " display_name, cached_at) VALUES (?,?,?,?,?)",
                [
                    (user_id, preset_id, m.id, m.display_name, int(_now()))
                    for m in models
                ],
            )

    def cached_models(self, user_id: int, preset_id: str) -> list[ModelInfo] | None:
        """Fresh cache entries, or None when absent/stale (>10 minutes old)."""
        rows = self.db.execute(
            "SELECT model_id, display_name, cached_at FROM provider_models"
            " WHERE telegram_id=? AND preset_id=?",
            (user_id, preset_id),
        ).fetchall()
        if not rows:
            return None
        fresh = _now() - MODEL_CACHE_TTL
        models = [
            ModelInfo(id=r["model_id"], display_name=r["display_name"])
            for r in rows
            if r["cached_at"] >= fresh
        ]
        return models if models else None
