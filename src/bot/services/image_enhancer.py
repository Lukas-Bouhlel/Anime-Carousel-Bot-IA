"""Local GPU-accelerated HD image upscaler (Real-ESRGAN Vulkan) with graceful fallback."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Final, Literal

from PIL import Image

logger = logging.getLogger(__name__)

EnhancerMode = Literal["anime", "photo"]

_MODEL_BY_MODE: Final[dict[EnhancerMode, str]] = {
    "anime": "realesrgan-x4plus-anime",
    "photo": "realesrgan-x4plus",
}
_DEFAULT_MIN_WIDTH: Final[dict[EnhancerMode, int]] = {
    "anime": 1080,
    "photo": 1000,
}
_MAX_OUTPUT_DIM: Final[int] = 2400
_DEFAULT_TIMEOUT_S: Final[float] = 90.0

# Thread lock (not loop-bound Semaphore) safely serializes Vulkan GPU calls across event loops.
_GPU_LOCK: Final[threading.Lock] = threading.Lock()


def resolve_realesrgan_bin() -> tuple[Path, Path] | None:
    """Locate `(realesrgan_exe, models_dir)` on PATH or in `data/tools/realesrgan/`."""
    found = shutil.which("realesrgan-ncnn-vulkan")
    if found:
        exe = Path(found).resolve()
        models = exe.parent / "models"
        if models.is_dir():
            return exe, models

    repo_root = Path(__file__).resolve().parents[3]
    for base in (Path.cwd(), repo_root):
        candidate = base / "data" / "tools" / "realesrgan" / "realesrgan-ncnn-vulkan.exe"
        models = candidate.parent / "models"
        if candidate.is_file() and models.is_dir():
            return candidate.resolve(), models.resolve()
    return None


def _needs_upscale(image_bytes: bytes, min_width: int) -> tuple[bool, tuple[int, int]]:
    """Return `(should_upscale, (width, height))` for valid image bytes."""
    if not image_bytes:
        return False, (0, 0)
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return False, (0, 0)
            return w < min_width, (w, h)
    except OSError:
        return False, (0, 0)


def _cap_dimensions(png_bytes: bytes, max_dim: int = _MAX_OUTPUT_DIM) -> bytes:
    """Keep super-sampled HD PNG within `max_dim` on the longest side to save RAM/disk."""
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            w, h = img.size
            if max(w, h) <= max_dim:
                return png_bytes
            rgb = img.convert("RGB")
            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            return buf.getvalue()
    except OSError:
        return png_bytes


def _run_upscale_sync(
    image_bytes: bytes,
    *,
    mode: EnhancerMode,
    exe: Path,
    models_dir: Path,
    timeout_s: float,
) -> bytes | None:
    model_name = _MODEL_BY_MODE[mode]
    with _GPU_LOCK, tempfile.TemporaryDirectory(prefix="esrgan_") as tmp_dir:
        tmp = Path(tmp_dir)
        in_path = tmp / "input.png"
        out_path = tmp / "output.png"
        try:
            with Image.open(io.BytesIO(image_bytes)) as raw:
                raw.convert("RGB").save(in_path, format="PNG")
        except OSError:
            return None

        cmd = [
            str(exe),
            "-i",
            str(in_path),
            "-o",
            str(out_path),
            "-m",
            str(models_dir),
            "-n",
            model_name,
            "-s",
            "4",
            "-f",
            "png",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Real-ESRGAN upscale timed out or failed (%s); keeping original.", exc)
            return None

        if proc.returncode != 0 or not out_path.is_file():
            detail = (proc.stderr or proc.stdout or "unknown error").strip()[:200]
            logger.warning("Real-ESRGAN exited %s: %s", proc.returncode, detail)
            return None
        return _cap_dimensions(out_path.read_bytes())


async def enhance_image_bytes(
    image_bytes: bytes,
    *,
    mode: EnhancerMode = "anime",
    min_width: int | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[bytes, str | None]:
    """Upscale low-res image bytes via local Real-ESRGAN Vulkan when smaller than `min_width`.

    Returns `(result_bytes, new_mime_or_none)`:
    - When upscaled successfully: `(png_bytes, "image/png")`
    - When skipped or binary unavailable/failed: `(original_bytes, None)`
    """
    threshold = min_width if min_width is not None else _DEFAULT_MIN_WIDTH[mode]
    should_upscale, size = _needs_upscale(image_bytes, threshold)
    if not should_upscale:
        return image_bytes, None

    resolved = resolve_realesrgan_bin()
    if resolved is None:
        logger.debug("Real-ESRGAN binary not installed; skipping local upscale.")
        return image_bytes, None

    exe, models_dir = resolved
    upscaled = await asyncio.to_thread(
        _run_upscale_sync,
        image_bytes,
        mode=mode,
        exe=exe,
        models_dir=models_dir,
        timeout_s=timeout_s,
    )
    if upscaled is None:
        return image_bytes, None

    try:
        with Image.open(io.BytesIO(upscaled)) as im:
            logger.info("Upscaled %s image %sx%s -> %sx%s (%s)", mode, size[0], size[1], im.size[0], im.size[1], _MODEL_BY_MODE[mode])
    except OSError:
        pass
    return upscaled, "image/png"
