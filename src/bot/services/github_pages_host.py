"""Publish rendered carousel PNG slides to GitHub Pages for TikTok PULL_FROM_URL."""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path

import httpx
from PIL import Image


class MediaHostError(RuntimeError):
    """Raised when publishing or verifying hosted slide URLs fails."""


class GitHubPagesHost:
    """Copies slide PNGs into `docs/slides/<batch_id>/`, pushes to `main`, and returns public URLs."""

    def __init__(
        self,
        *,
        base_url: str,
        repo_root: str | Path = ".",
        docs_subdir: str = "docs/slides",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("GITHUB_PAGES_BASE_URL must be a valid http(s) URL.")
        self._base_url = cleaned
        self._repo_root = Path(repo_root)
        self._docs_subdir = docs_subdir.strip("/")
        self._external_client = http_client

    def _git_publish(self, rel_dir: str, batch_id: str) -> None:
        def _run(args: list[str]) -> None:
            proc = subprocess.run(
                ["git", *args],
                cwd=self._repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "git error").strip()
                raise MediaHostError(f"git {' '.join(args)} failed: {detail}")

        _run(["add", rel_dir])
        _run(["commit", "-m", f"chore(media): publish carousel {batch_id}"])
        _run(["push", "origin", "main"])

    async def _wait_until_live(self, url: str, timeout_s: float = 150.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            try:
                if self._external_client is not None:
                    resp = await self._external_client.head(url, timeout=10.0)
                else:
                    async with httpx.AsyncClient(follow_redirects=True) as client:
                        resp = await client.head(url, timeout=10.0)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(5.0)
        raise MediaHostError(
            f"GitHub Pages did not serve {url} within {int(timeout_s)}s. "
            "Verify Settings -> Pages -> Branch: main /docs."
        )

    async def publish_slides(
        self,
        slide_paths: Sequence[str | Path],
        *,
        wait_for_live: bool = True,
    ) -> list[str]:
        """Copy slide PNGs to `docs/slides/<batch_id>/`, push to GitHub, and return public URLs."""
        sources = [Path(p) for p in slide_paths]
        if not sources:
            raise MediaHostError("No slides provided to publish.")
        missing = [str(p) for p in sources if not p.is_file()]
        if missing:
            raise MediaHostError(f"Missing slide file(s): {', '.join(missing)}")

        batch_id = uuid.uuid4().hex[:10]
        rel_dir = f"{self._docs_subdir}/{batch_id}"
        target_dir = self._repo_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        urls: list[str] = []
        for idx, src in enumerate(sources, start=1):
            # TikTok Photo Carousel API accepts JPEG/WebP only (PNG fails file_format_check_failed)
            filename = f"slide_{idx}.jpg"
            dest = target_dir / filename
            with Image.open(src) as img:
                # Max HD JPEG for TikTok Photo Carousel (4:4:4 chroma, no text artifacts)
                img.convert("RGB").save(dest, format="JPEG", quality=98, subsampling=0, optimize=True)
            urls.append(f"{self._base_url}/slides/{batch_id}/{filename}")

        await asyncio.to_thread(self._git_publish, rel_dir, batch_id)
        if wait_for_live:
            await self._wait_until_live(urls[0])
            if len(urls) > 1:
                await self._wait_until_live(urls[-1])
        return urls
