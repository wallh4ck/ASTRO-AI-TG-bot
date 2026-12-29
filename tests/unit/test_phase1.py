"""Phase 1 unit tests: config, secrets store, redaction, access control."""

import pathlib
import tempfile

import pytest

from astro_tg.config import Config, SecurityConfig, load_config
from astro_tg.logging import redact
from astro_tg.storage.secrets import SecretStore

BOT_TOKEN = "bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


@pytest.fixture()
def example_config() -> Config:
    return load_config(pathlib.Path(__file__).parents[2] / "config.example.toml")


class TestConfig:
    def test_example_loads(self, example_config: Config) -> None:
        assert example_config.security.admin_ids == [123456789]
        assert example_config.validate() == []

    def test_access_control(self) -> None:
        sec = SecurityConfig(admin_ids=[1], allowed_user_ids=[2])
        assert sec.is_allowed(1) and sec.is_allowed(2) and sec.is_admin(1)
        assert not sec.is_allowed(3) and not sec.is_admin(2)

    def test_missing_admin_is_invalid(self) -> None:
        assert any("admin" in e for e in Config().validate())


class TestSecretStore:
    def test_create_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "secrets.json"
            SecretStore(p).set("telegram_bot_token", BOT_TOKEN)
            assert oct(p.stat().st_mode & 0o777) == "0o600"

    def test_roundtrip_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "secrets.json"
            s = SecretStore(p)
            s.set("k", "v")
            assert SecretStore(p).require("k") == "v"
            SecretStore(p).delete("k")
            assert SecretStore(p).keys() == []

    def test_unsafe_permissions_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "secrets.json"
            p.write_text("{}")
            p.chmod(0o644)
            with pytest.raises(PermissionError):
                SecretStore(p)


class TestRedaction:
    def test_bot_token(self) -> None:
        assert "AAAA" not in redact(f"t={BOT_TOKEN}")

    def test_api_keys(self) -> None:
        r = redact("k=sk-abcdefabcdefabcdefabcdef1234 h=Bearer abcdefabcdefabcdefabcdef123")
        assert "sk-abcde" not in r and "Bearer abcdef" not in r

    def test_private_key_block(self) -> None:
        r = redact("-----BEGIN OPENSSH PRIVATE KEY-----\nxyz\n-----END OPENSSH PRIVATE KEY-----")
        assert "xyz" not in r

    def test_plain_text_untouched(self) -> None:
        assert redact("hello world") == "hello world"
