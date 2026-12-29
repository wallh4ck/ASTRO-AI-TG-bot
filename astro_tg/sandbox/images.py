"""Base image management: download + SHA256 verify into state/images (PLAN §5.5).

Called by the installer (Phase 8); the qemu backend refuses to start when
the verified image is missing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

import httpx

from astro_tg.config import SandboxConfig

from .base import SandboxError

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024


def image_path(config: SandboxConfig) -> Path:
    """Read-only location of the base image under state_dir/images."""
    url = config.base_image_url
    name = url.rsplit("/", 1)[-1] or "base.qcow2"
    return Path(config.state_dir) / "images" / name


def verify_sha256(path: Path, expected: str) -> bool:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest() == expected.strip().lower()


async def download_base_image(
    config: SandboxConfig, client: httpx.AsyncClient | None = None
) -> Path:
    """Download the configured cloud image, verify SHA256, store read-only."""
    target = image_path(config)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=15.0))
    try:
        partial = target.with_suffix(target.suffix + ".part")
        digest = hashlib.sha256()
        try:
            async with client.stream("GET", config.base_image_url) as resp:
                resp.raise_for_status()
                f = await asyncio.to_thread(open, partial, "wb")
                try:
                    async for block in resp.aiter_bytes(CHUNK):
                        await asyncio.to_thread(f.write, block)
                        digest.update(block)
                finally:
                    await asyncio.to_thread(f.close)
        except httpx.HTTPError as exc:
            raise SandboxError(f"cannot download base image: {exc.__class__.__name__}") from None
        if digest.hexdigest() != config.base_image_sha256.strip().lower():
            partial.unlink(missing_ok=True)
            raise SandboxError(
                "base image SHA256 mismatch — check sandbox.base_image_sha256"
            )
        partial.replace(target)
        try:
            target.chmod(0o444)  # read-only backing image
        except OSError:
            pass
    finally:
        if own_client:
            await client.aclose()
    log.info("base image ready: %s", target.name)
    return target
