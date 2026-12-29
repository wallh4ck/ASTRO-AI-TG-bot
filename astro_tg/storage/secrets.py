"""Secrets store: JSON file with 0600 permissions, atomic writes.

Not encryption — a deliberate MVP compromise for headless services.
The SecretStore interface stays stable so an encrypted backend
(systemd credentials, age, keyring) can replace it later.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class SecretStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._data = {}
            return
        mode = self.path.stat().st_mode & 0o777
        if mode != 0o600:
            raise PermissionError(
                f"secrets file {self.path} has unsafe permissions {oct(mode)}; expected 0600"
            )
        with open(self.path, encoding="utf-8") as f:
            self._data = json.load(f)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".secrets.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._data.get(key, default)

    def require(self, key: str) -> str:
        value = self._data.get(key)
        if not value:
            raise KeyError(f"missing required secret: {key}")
        return value

    def set(self, key: str, value: str) -> None:
        self._data[key] = value
        self._save()

    def delete(self, key: str) -> None:
        self._data.pop(key, None)
        self._save()

    def keys(self) -> list[str]:
        return sorted(self._data.keys())
