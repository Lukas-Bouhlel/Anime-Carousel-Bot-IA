"""Animated character sprite sheets & gothic courtroom compositor for 'Le Procès d'anime'.

Handles:
1. Auto-discovery & alpha-aware slicing of horizontal character sprite sheets (`assets/stripe/`).
2. Automatic Gemini (`gemini-3.1-flash-image` / `gemini-2.5-flash-image`) sprite-sheet generation
   for characters without local sprites, with edge-connected flood-fill transparency cleanup.
3. Multi-layer gothic courtroom compositing using `assets/level_design/` (`chambre.jpeg`,
   `bureau.png`, `accuser.png`, `chaine.png`, `balance.png`, `hamer.png`) and smooth 30 FPS
   FFmpeg scene clip rendering (sprite animations, audio-reactive lip/gesture sync, swaying
   scales of justice, and dramatic gavel slam).
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import re
import struct
import subprocess
import unicodedata
import wave
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from bot.services.ai_generator import GEMINI_API_BASE, GeminiCarouselGenerator
from bot.services.video_builder import VIDEO_HEIGHT, VIDEO_WIDTH

logger = logging.getLogger(__name__)

DEFAULT_LEVEL_DESIGN_DIR: Final[Path] = Path("assets/level_design")
DEFAULT_SPRITES_DIR: Final[Path] = Path("assets/stripe")
DEFAULT_SFX_DIR: Final[Path] = Path("assets/sfx")
_SPRITE_PREFIXES: Final[tuple[str, ...]] = ("stripe_", "sprite_")
_SPRITE_EXTS: Final[tuple[str, ...]] = (".webp", ".png")
_SFX_EXTS: Final[tuple[str, ...]] = (".mp3", ".wav", ".ogg", ".m4a")
_IMAGE_GEN_MODELS: Final[tuple[str, ...]] = (
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
    "gemini-3-pro-image",
)

# Normalized slug aliases for spelling variants (e.g. Eren Yeager / Eren Yaeger / Eren Jäger)
_SLUG_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "light_yagami": ("light", "yagami", "kira"),
    "eren_jager": ("eren_yaeger", "eren_yeager", "eren_jaeger", "eren"),
    "eren_yeager": ("eren_yaeger", "eren_jager", "eren_jaeger", "eren"),
    "eren_yaeger": ("eren_jager", "eren_yeager", "eren_jaeger", "eren"),
    "eren_jaeger": ("eren_yaeger", "eren_jager", "eren_yeager", "eren"),
    "itachi_uchiha": ("itachi", "itachi_uchiwa"),
}


@dataclass(frozen=True, slots=True)
class TrialThemePalette:
    """Color theme for a character's courtroom lighting, flashes, UI badges, and subtitles."""

    name: str
    primary_rgb: tuple[int, int, int]
    bright_rgb: tuple[int, int, int]
    glow_rgb: tuple[int, int, int]
    ambient_rgba: tuple[int, int, int, int]
    flash_hex: str
    bar_hex: str
    ass_highlight_bgr: str  # ASS &H00BBGGRR& format
    badge_fg_rgba: tuple[int, int, int, int] = (255, 255, 255, 255)


_THEMES: Final[dict[str, TrialThemePalette]] = {
    "crimson": TrialThemePalette(
        name="crimson",
        primary_rgb=(229, 25, 35),
        bright_rgb=(255, 42, 42),
        glow_rgb=(225, 22, 34),
        ambient_rgba=(42, 6, 10, 40),
        flash_hex="#FF2028",
        bar_hex="#FF2A2A",
        ass_highlight_bgr="&H002A2AFF&",
    ),
    "emerald": TrialThemePalette(
        name="emerald",
        primary_rgb=(20, 168, 76),
        bright_rgb=(46, 230, 108),
        glow_rgb=(32, 210, 96),
        ambient_rgba=(8, 56, 24, 68),
        flash_hex="#2CE870",
        bar_hex="#2EE66C",
        ass_highlight_bgr="&H006CE62E&",
        badge_fg_rgba=(10, 18, 12, 255),
    ),
    "violet": TrialThemePalette(
        name="violet",
        primary_rgb=(138, 46, 226),
        bright_rgb=(176, 86, 255),
        glow_rgb=(150, 56, 240),
        ambient_rgba=(28, 10, 52, 56),
        flash_hex="#A855FF",
        bar_hex="#B056FF",
        ass_highlight_bgr="&H00FF56B0&",
    ),
    "cyan": TrialThemePalette(
        name="cyan",
        primary_rgb=(14, 165, 220),
        bright_rgb=(56, 212, 255),
        glow_rgb=(28, 190, 245),
        ambient_rgba=(6, 36, 54, 58),
        flash_hex="#38D4FF",
        bar_hex="#38D4FF",
        ass_highlight_bgr="&H00FFD438&",
        badge_fg_rgba=(8, 16, 22, 255),
    ),
}


def get_trial_theme(theme_name: str = "crimson") -> TrialThemePalette:
    """Return the courtroom color palette for `theme_name` (defaults to crimson)."""
    return _THEMES.get(theme_name.strip().lower(), _THEMES["crimson"])


@dataclass(frozen=True, slots=True)
class CharacterSpriteSet:
    """Paths to a character's local dramatic/action and talking/voice sprite sheets."""

    slug: str
    action_path: Path | None = None
    voice_path: Path | None = None

    @property
    def has_any(self) -> bool:
        return self.action_path is not None or self.voice_path is not None

    @property
    def has_both(self) -> bool:
        return self.action_path is not None and self.voice_path is not None


@dataclass(frozen=True, slots=True)
class CourtroomLevelAssets:
    """Loaded 1080×1920 layers from `assets/level_design/`."""

    chambre: Image.Image  # RGB 1080×1920 background cathedral courtroom
    bureau: Image.Image | None = None  # RGBA 1080×1920 judge bench
    accuser: Image.Image | None = None  # RGBA 1080×1920 defendant dock (grounded at bottom)
    chaine: Image.Image | None = None  # RGBA 1080×1920 hanging iron chains
    balance: Image.Image | None = None  # RGBA 1080×1920 golden scales of justice
    hamer: Image.Image | None = None  # RGBA 1080×1920 judge gavel & sound block


def character_slug(name: str) -> str:
    """Convert a character name like 'Eren Jäger' into a clean filesystem slug 'eren_jager'."""
    decomposed = unicodedata.normalize("NFKD", name.strip())
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_only.lower()).strip("_")
    return slug or "character"


def _candidate_slugs(name: str) -> list[str]:
    base = character_slug(name)
    out = [base]
    for alias in _SLUG_ALIASES.get(base, ()):
        if alias not in out:
            out.append(alias)
    first_tok = base.split("_", 1)[0]
    if first_tok and first_tok not in out:
        out.append(first_tok)
    return out


def find_character_sprites(
    character: str,
    sprites_dir: str | Path = DEFAULT_SPRITES_DIR,
) -> CharacterSpriteSet:
    """Locate existing `stripe_<slug>.webp` and `stripe_<slug>_voice.webp` files on disk."""
    base_slug = character_slug(character)
    folder = Path(sprites_dir)
    if not folder.is_dir():
        return CharacterSpriteSet(slug=base_slug)

    action_path: Path | None = None
    voice_path: Path | None = None

    for cand in _candidate_slugs(character):
        for prefix in _SPRITE_PREFIXES:
            for ext in _SPRITE_EXTS:
                if action_path is None:
                    p = folder / f"{prefix}{cand}{ext}"
                    if p.is_file():
                        action_path = p
                if voice_path is None:
                    pv = folder / f"{prefix}{cand}_voice{ext}"
                    if pv.is_file():
                        voice_path = pv
            if action_path is not None and voice_path is not None:
                break
        if action_path is not None and voice_path is not None:
            break

    # Prefix match fallback (e.g. "Light" -> "stripe_light_yagami.webp" or "sprite_eren_yaeger.png")
    if action_path is None or voice_path is None:
        first_tok = base_slug.split("_", 1)[0]
        if len(first_tok) >= 3:
            for fp in sorted(folder.iterdir()):
                if not fp.is_file() or fp.suffix.lower() not in _SPRITE_EXTS:
                    continue
                stem = fp.stem.lower()
                if not any(stem.startswith(f"{pfx}{first_tok}") for pfx in _SPRITE_PREFIXES):
                    continue
                if stem.endswith("_voice"):
                    if voice_path is None:
                        voice_path = fp
                else:
                    if action_path is None:
                        action_path = fp

    return CharacterSpriteSet(slug=base_slug, action_path=action_path, voice_path=voice_path)


def find_character_signature_sfx(
    character: str,
    sfx_dir: str | Path = DEFAULT_SFX_DIR,
) -> Path | None:
    """Locate a character's local cult signature audio clip (`assets/sfx/signature_<slug>.mp3`)."""
    base_slug = character_slug(character)
    folder = Path(sfx_dir)
    if not folder.is_dir():
        return None

    for cand in _candidate_slugs(character):
        for ext in _SFX_EXTS:
            p = folder / f"signature_{cand}{ext}"
            if p.is_file() and p.stat().st_size > 1024:
                return p

    first_tok = base_slug.split("_", 1)[0]
    if len(first_tok) >= 3:
        for fp in sorted(folder.iterdir()):
            if not fp.is_file() or fp.suffix.lower() not in _SFX_EXTS:
                continue
            if fp.stem.lower().startswith(f"signature_{first_tok}") and fp.stat().st_size > 1024:
                return fp
    return None


def _pick_peak_window_start(wav_path: Path, window_s: float) -> float:
    """Find the loudest `window_s` climax window inside a WAV file."""
    energies = _sample_wav_rms_bins(wav_path, bin_s=0.25)
    if not energies:
        return 0.0
    win_bins = max(1, round(window_s / 0.25))
    if len(energies) <= win_bins:
        return 0.0
    best_i = 0
    best_score = -1.0
    for i in range(len(energies) - win_bins + 1):
        score = sum(energies[i : i + win_bins])
        if score > best_score:
            best_score = score
            best_i = i
    return best_i * 0.25


def fetch_character_signature_sfx(
    character: str,
    yt_query: str,
    *,
    ffmpeg_bin: str,
    sfx_dir: str | Path = DEFAULT_SFX_DIR,
    clip_duration_s: float = 3.5,
) -> Path | None:
    """Resolve local signature SFX or auto-extract & cache the peak cult sound via `yt-dlp`."""
    existing = find_character_signature_sfx(character, sfx_dir=sfx_dir)
    if existing is not None:
        return existing
    query = yt_query.strip()
    if not query:
        return None

    import shutil
    import sys
    import tempfile

    yt_dlp_bin = shutil.which("yt-dlp")
    if not yt_dlp_bin:
        cand = Path(sys.executable).parent / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")
        if cand.is_file():
            yt_dlp_bin = str(cand)
    if not yt_dlp_bin:
        return None

    folder = Path(sfx_dir)
    folder.mkdir(parents=True, exist_ok=True)
    out_mp3 = folder / f"signature_{character_slug(character)}.mp3"

    try:
        with tempfile.TemporaryDirectory(prefix="sig_sfx_") as td:
            tmp = Path(td)
            raw_tpl = tmp / "raw.%(ext)s"
            proc = subprocess.run(
                [
                    yt_dlp_bin,
                    "--no-playlist",
                    "--match-filter",
                    "duration <= 60",
                    "-f",
                    "bestaudio/best",
                    "-o",
                    str(raw_tpl),
                    f"ytsearch1:{query}",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=35,
            )
            raws = [p for p in tmp.glob("raw.*") if p.suffix != ".part"]
            if proc.returncode != 0 or not raws:
                return None
            wav_full = tmp / "full.wav"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(raws[0]),
                    "-vn",
                    "-ar",
                    "22050",
                    "-ac",
                    "1",
                    str(wav_full),
                ],
                check=True,
                timeout=25,
            )
            peak_start = _pick_peak_window_start(wav_full, clip_duration_s)
            fade_out_st = max(0.2, clip_duration_s - 0.35)
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{peak_start:.2f}",
                    "-t",
                    f"{clip_duration_s:.2f}",
                    "-i",
                    str(raws[0]),
                    "-vn",
                    "-af",
                    f"afade=t=in:st=0:d=0.10,afade=t=out:st={fade_out_st:.2f}:d=0.35,loudnorm=I=-14:TP=-1.5:LRA=11",
                    "-acodec",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    str(out_mp3),
                ],
                check=True,
                timeout=25,
            )
        if out_mp3.is_file() and out_mp3.stat().st_size > 1024:
            logger.info("Cached auto-extracted cult signature SFX: %s", out_mp3)
            return out_mp3
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Auto signature SFX extraction failed for %s: %s", character, exc)
    return None


def _color_dist(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    return math.sqrt(
        (c1[0] - c2[0]) ** 2 + (c1[1] - c2[1]) ** 2 + (c1[2] - c2[2]) ** 2
    )


def remove_solid_background(img: Image.Image, *, tolerance: float = 46.0) -> Image.Image:
    """Convert a solid-background sprite sheet into clean transparent RGBA via edge flood-fill.

    If the image already has transparent corners, it is returned as RGBA untouched.
    Because flood-fill starts exclusively from image borders, interior colors matching the
    background (like white shirt collars or eyes enclosed by dark anime outlines) are preserved.
    """
    rgba = img.convert("RGBA")
    w, h = rgba.size
    if w < 4 or h < 4:
        return rgba

    raw = bytearray(rgba.tobytes())

    def _px_at(x: int, y: int) -> tuple[int, int, int, int]:
        off = (y * w + x) * 4
        return (raw[off], raw[off + 1], raw[off + 2], raw[off + 3])

    corners = (
        _px_at(0, 0),
        _px_at(w - 1, 0),
        _px_at(0, h - 1),
        _px_at(w - 1, h - 1),
    )
    if sum(1 for c in corners if c[3] < 30) >= 3:
        return rgba

    # Estimate dominant background RGB from border samples
    samples: list[tuple[int, int, int]] = []
    step_x = max(1, w // 32)
    step_y = max(1, h // 16)
    for x in range(0, w, step_x):
        c_top = _px_at(x, 0)
        c_bot = _px_at(x, h - 1)
        if c_top[3] >= 200:
            samples.append((c_top[0], c_top[1], c_top[2]))
        if c_bot[3] >= 200:
            samples.append((c_bot[0], c_bot[1], c_bot[2]))
    for y in range(0, h, step_y):
        c_l = _px_at(0, y)
        c_r = _px_at(w - 1, y)
        if c_l[3] >= 200:
            samples.append((c_l[0], c_l[1], c_l[2]))
        if c_r[3] >= 200:
            samples.append((c_r[0], c_r[1], c_r[2]))
    if not samples:
        return rgba

    bg_r = sorted(s[0] for s in samples)[len(samples) // 2]
    bg_g = sorted(s[1] for s in samples)[len(samples) // 2]
    bg_b = sorted(s[2] for s in samples)[len(samples) // 2]
    bg_rgb = (bg_r, bg_g, bg_b)
    is_chroma_green = bg_g > 170 and (bg_g - max(bg_r, bg_b)) > 65

    visited = bytearray(w * h)
    bg_mask = bytearray(w * h)
    q: deque[int] = deque()

    def _matches_bg(idx: int) -> bool:
        off = idx * 4
        r, g, b, a = raw[off], raw[off + 1], raw[off + 2], raw[off + 3]
        if a < 25:
            return True
        if is_chroma_green:
            return g > 120 and (g - max(r, b)) > 35 and _color_dist((r, g, b), bg_rgb) < tolerance * 2.4
        return _color_dist((r, g, b), bg_rgb) <= tolerance

    for x in range(w):
        for y in (0, h - 1):
            idx = y * w + x
            if not visited[idx] and _matches_bg(idx):
                visited[idx] = 1
                q.append(idx)
    for y in range(1, h - 1):
        for x in (0, w - 1):
            idx = y * w + x
            if not visited[idx] and _matches_bg(idx):
                visited[idx] = 1
                q.append(idx)

    while q:
        idx = q.popleft()
        bg_mask[idx] = 1
        x = idx % w
        y = idx // w
        if x > 0:
            n = idx - 1
            if not visited[n] and _matches_bg(n):
                visited[n] = 1
                q.append(n)
        if x + 1 < w:
            n = idx + 1
            if not visited[n] and _matches_bg(n):
                visited[n] = 1
                q.append(n)
        if y > 0:
            n = idx - w
            if not visited[n] and _matches_bg(n):
                visited[n] = 1
                q.append(n)
        if y + 1 < h:
            n = idx + w
            if not visited[n] and _matches_bg(n):
                visited[n] = 1
                q.append(n)

    # Zero out background pixels
    for idx in range(w * h):
        if bg_mask[idx]:
            raw[idx * 4 + 3] = 0

    # Soft 1-pixel fringe cleanup / despill on pixels touching background
    soft_tol = tolerance * (2.6 if is_chroma_green else 1.75)
    for y in range(1, h - 1):
        row = y * w
        for x in range(1, w - 1):
            idx = row + x
            if bg_mask[idx]:
                continue
            if bg_mask[idx - 1] or bg_mask[idx + 1] or bg_mask[idx - w] or bg_mask[idx + w]:
                off = idx * 4
                r, g, b, a = raw[off], raw[off + 1], raw[off + 2], raw[off + 3]
                dist = _color_dist((r, g, b), bg_rgb)
                if dist < soft_tol:
                    ratio = max(0.0, min(1.0, (dist - tolerance * 0.5) / max(1.0, soft_tol - tolerance * 0.5)))
                    raw[off + 3] = int(a * ratio)
                if is_chroma_green and g > max(r, b):
                    raw[off + 1] = max(r, b)

    return Image.frombytes("RGBA", (w, h), bytes(raw))


def _split_wide_segment(
    col_counts: list[int],
    x0: int,
    x1: int,
    max_seg_w: float,
) -> list[tuple[int, int]]:
    seg_w = x1 - x0
    if seg_w <= max_seg_w or seg_w < 60:
        return [(x0, x1)]
    # Search middle 40% for the lowest alpha density valley
    mid_lo = x0 + int(seg_w * 0.30)
    mid_hi = x0 + int(seg_w * 0.70)
    best_x = min(range(mid_lo, mid_hi + 1), key=lambda x: col_counts[x])
    left = _split_wide_segment(col_counts, x0, best_x, max_seg_w)
    right = _split_wide_segment(col_counts, best_x + 1, x1, max_seg_w)
    return left + right


def _torso_center_x(frame: Image.Image) -> float:
    """Compute horizontal center-of-mass of the lower 55% (torso) so hand gestures don't jitter X."""
    w, h = frame.size
    alpha = frame.getchannel("A")
    y_start = int(h * 0.45)
    raw = alpha.tobytes()
    total_w = 0.0
    weighted_x = 0.0
    for y in range(y_start, h, 2):
        row_off = y * w
        for x in range(0, w, 2):
            a = raw[row_off + x]
            if a > 24:
                total_w += a
                weighted_x += a * x
    if total_w <= 0.0:
        return w / 2.0
    return weighted_x / total_w


def _clean_glow_tile_edges(tile: Image.Image) -> Image.Image:
    """Remove rectangular white-haze seams on lightning/steam frames touching tile boundaries."""
    rgba = tile.convert("RGBA")
    w, h = rgba.size
    if w < 24 or h < 24:
        return rgba

    raw = bytearray(rgba.tobytes())
    # Detect whether opaque pixels touch the left/right/top tile boundaries (rectangular lightning/steam box)
    left_hits = sum(1 for y in range(0, h, 4) if raw[(y * w + 2) * 4 + 3] > 30)
    right_hits = sum(1 for y in range(0, h, 4) if raw[(y * w + (w - 3)) * 4 + 3] > 30)
    top_hits = sum(1 for x in range(0, w, 4) if raw[(2 * w + x) * 4 + 3] > 30)
    h_samples = max(1, h // 4)
    w_samples = max(1, w // 4)
    touches_left = (left_hits / h_samples) > 0.22
    touches_right = (right_hits / h_samples) > 0.22
    touches_top = (top_hits / w_samples) > 0.22

    if not (touches_left or touches_right or touches_top):
        return rgba

    # 1. Remove flat bright white/cream hazy background around lightning/steam while keeping vivid gold bolts & character
    for idx in range(w * h):
        off = idx * 4
        a = raw[off + 3]
        if a < 10:
            continue
        r, g, b = raw[off], raw[off + 1], raw[off + 2]
        hi = max(r, g, b)
        lo = min(r, g, b)
        sat = hi - lo
        # Pure pale white/grey haze (background left behind lightning/steam) -> soften alpha dramatically
        if lo > 218 and sat < 34:
            # Keep soft translucent steam wisps at low alpha instead of opaque white blocks
            haze_keep = max(0.0, min(0.32, (252 - lo) / 38.0))
            raw[off + 3] = int(a * haze_keep)
        elif lo > 195 and sat < 22:
            raw[off + 3] = int(a * 0.55)

    # 2. Smooth cosine alpha feather along any touching tile border so zero hard rectangular seam ever shows!
    mx = max(12, int(w * 0.14))
    my = max(12, int(h * 0.12))
    for y in range(h):
        fy = 1.0
        if touches_top and y < my:
            fy = 0.5 - 0.5 * math.cos(math.pi * (y / float(my)))
        row = y * w
        for x in range(w):
            fx = 1.0
            if touches_left and x < mx:
                fx = min(fx, 0.5 - 0.5 * math.cos(math.pi * (x / float(mx))))
            if touches_right and (w - 1 - x) < mx:
                fx = min(fx, 0.5 - 0.5 * math.cos(math.pi * ((w - 1 - x) / float(mx))))
            f = fx * fy
            if f < 0.999:
                off = (row + x) * 4 + 3
                raw[off] = int(raw[off] * f)

    return Image.frombytes("RGBA", (w, h), bytes(raw))


def slice_sprite_sheet(
    sheet: Image.Image | Path,
    *,
    expected_frames: int = 6,
) -> list[Image.Image]:
    """Slice a horizontal sprite sheet into uniform, torso-aligned RGBA pose frames."""
    if isinstance(sheet, Path):
        with Image.open(sheet) as loaded:
            rgba = remove_solid_background(loaded.copy())
    else:
        rgba = remove_solid_background(sheet)

    w, h = rgba.size
    alpha_bytes = rgba.getchannel("A").tobytes()
    col_counts = [0] * w
    for y in range(0, h, 2):
        row_off = y * w
        for x in range(w):
            if alpha_bytes[row_off + x] > 24:
                col_counts[x] += 1

    min_col_px = max(2, h // 120)
    raw_runs: list[tuple[int, int]] = []
    in_run = False
    run_start = 0
    for x, cnt in enumerate(col_counts):
        if cnt >= min_col_px and not in_run:
            in_run = True
            run_start = x
        elif cnt < min_col_px and in_run:
            in_run = False
            raw_runs.append((run_start, x))
    if in_run:
        raw_runs.append((run_start, w))

    # Merge tiny intra-pose gaps (e.g., fingers or floating hair strands)
    merge_gap = max(6, w // 140)
    merged: list[tuple[int, int]] = []
    for x0, x1 in raw_runs:
        if merged and (x0 - merged[-1][1]) <= merge_gap:
            merged[-1] = (merged[-1][0], x1)
        else:
            merged.append((x0, x1))

    min_seg_w = max(20, w // 32)
    segments = [(x0, x1) for x0, x1 in merged if (x1 - x0) >= min_seg_w]

    # If adjacent poses touch via lightning/steam glow on a standard 16:9 N-tile strip, use exact tile columns!
    is_standard_strip = (
        expected_frames >= 2
        and (w % expected_frames == 0)
        and (1.65 <= (w / float(max(1, h))) <= 1.90)
    )
    if is_standard_strip and len(segments) < expected_frames:
        tile_w = w // expected_frames
        segments = [(i * tile_w, (i + 1) * tile_w) for i in range(expected_frames)]
    elif segments:
        target_max_w = max(w / max(2, expected_frames) * 1.42, min_seg_w * 2)
        refined: list[tuple[int, int]] = []
        for x0, x1 in segments:
            refined.extend(_split_wide_segment(col_counts, x0, x1, target_max_w))
        segments = [(x0, x1) for x0, x1 in refined if (x1 - x0) >= min_seg_w]

    # Fallback to clean equal slicing if segmentation failed
    if len(segments) < 2:
        step = w / float(max(1, expected_frames))
        segments = [(round(i * step), round((i + 1) * step)) for i in range(expected_frames)]

    crops: list[tuple[Image.Image, float]] = []
    for x0, x1 in segments:
        strip = rgba.crop((max(0, x0), 0, min(w, x1), h))
        # Ignore faint alpha<=28 dust specks so every pose locks to its true silhouette baseline
        solid_mask = strip.getchannel("A").point(lambda a: 255 if a > 28 else 0)
        bbox = solid_mask.getbbox()
        if bbox is None:
            continue
        cropped = _clean_glow_tile_edges(strip.crop(bbox))
        cx = _torso_center_x(cropped)
        crops.append((cropped, cx))

    if not crops:
        return [rgba]

    max_left = max(math.ceil(cx) for _, cx in crops)
    max_right = max(math.ceil(im.width - cx) for im, cx in crops)
    canvas_w = max(2, max_left + max_right)
    canvas_h = max(im.height for im, _ in crops)

    aligned: list[Image.Image] = []
    for im, cx in crops:
        canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        paste_x = max(0, min(canvas_w - im.width, round(max_left - cx)))
        paste_y = canvas_h - im.height
        canvas.alpha_composite(im, (paste_x, paste_y))
        aligned.append(canvas)
    return aligned


def _build_sprite_generation_prompt(character: str, anime: str, *, mode: str) -> str:
    anime_ctx = f" from the anime '{anime}'" if anime and anime.lower() != character.lower() else ""
    if mode == "voice":
        poses = (
            "6 distinct upper-body/thigh-up poses in a single horizontal row from left to right showing "
            "the character speaking and debating passionately in a dark courtroom: "
            "Pose 1: calm composed stance, mouth closed; "
            "Pose 2: starting to speak, mouth slightly open, one hand raised near chest; "
            "Pose 3: talking firmly, mouth open, hand gesturing forward palm up; "
            "Pose 4: speaking intensely, open mouth, hand open explaining; "
            "Pose 5: accusing strongly, shouting/speaking with finger pointing forward; "
            "Pose 6: finishing sentence with confident smirk, hand lowering."
        )
    else:
        poses = (
            "6 distinct upper-body/thigh-up poses in a single horizontal row from left to right showing "
            "an escalating dramatic courtroom reaction: "
            "Pose 1: calm cold composed stare facing forward; "
            "Pose 2: shadowed eyes with sinister smirk, hand near collar/chin; "
            "Pose 3: head tilting back slightly, dark intense grin; "
            "Pose 4: hand on chest, head back laughing with subtle crimson rim light; "
            "Pose 5: head thrown far back in unhinged dramatic laugh/roar with strong red-crimson glow; "
            "Pose 6: peak intense crimson-lit laugh/climax (slight motion variation of pose 5)."
        )
    return (
        f"Create a clean 2D anime character sprite sheet of {character}{anime_ctx} in a 16:9 wide horizontal strip.\n"
        f"{poses}\n\n"
        "STRICT VISUAL RULES:\n"
        "- Stay 100% faithful to the character's official anime face, hairstyle, eye color, and iconic outfit from the character reference image.\n"
        "- Match the exact layout, spacing, vertical framing (head to upper-thighs, aligned along the bottom edge), and crisp dark-outline cel-shaded anime art style of the sprite sheet layout reference.\n"
        "- Do NOT draw any text, labels, numbers, grid lines, dividers, floor shadows, or background scenery.\n"
        "- Place all 6 poses on a 100% PURE SOLID FLAT WHITE (#FFFFFF) background with clean empty white gaps separating each pose so each pose can be cleanly extracted.\n"
        "- Never overlap adjacent poses; keep identical character height and proportions across all 6 poses."
    )


async def _call_gemini_image_generate(
    *,
    api_key: str,
    prompt: str,
    ref_images: Sequence[tuple[bytes, str]],
    image_model: str = "gemini-3.1-flash-image",
    http_client: httpx.AsyncClient | None = None,
) -> bytes | None:
    """Call Gemini native image generation (`:generateContent` with `responseModalities=['IMAGE']`)."""
    models_to_try: list[str] = []
    if image_model and image_model.strip():
        models_to_try.append(image_model.strip())
    for fallback in _IMAGE_GEN_MODELS:
        if fallback not in models_to_try:
            models_to_try.append(fallback)

    parts: list[dict[str, Any]] = [{"text": prompt}]
    for img_bytes, mime_type in ref_images:
        parts.append(
            {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                }
            }
        )

    body: dict[str, Any] = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": "16:9"},
        },
    }
    headers = {"x-goog-api-key": api_key.strip(), "Content-Type": "application/json"}

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=90.0)
    try:
        for model in models_to_try:
            url = f"{GEMINI_API_BASE}/{model}:generateContent"
            try:
                resp = await client.post(url, json=body, headers=headers, timeout=90.0)
                if resp.status_code != 200:
                    logger.warning(
                        "Gemini sprite image model %s returned HTTP %s: %s",
                        model,
                        resp.status_code,
                        resp.text[:180],
                    )
                    continue
                data = resp.json()
                candidates = data.get("candidates") or []
                for cand in candidates:
                    c_parts = (cand.get("content") or {}).get("parts") or []
                    for part in c_parts:
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and inline.get("data"):
                            return base64.b64decode(str(inline["data"]))
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning("Gemini sprite generation failed on %s: %s", model, exc)
                continue
        return None
    finally:
        if owns_client:
            await client.aclose()


def _detect_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw.startswith(b"RIFF") and b"WEBP" in raw[:16]:
        return "image/webp"
    return "image/jpeg"


def _flatten_ref_sprite_on_white(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    try:
        with Image.open(path) as raw:
            rgba = raw.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            white.alpha_composite(rgba)
            buf = io.BytesIO()
            white.convert("RGB").save(buf, format="PNG")
            return buf.getvalue()
    except OSError:
        return None


async def generate_character_sprite_sheet(
    character: str,
    anime: str = "",
    *,
    mode: str = "action",  # "action" | "voice"
    portrait_bytes: bytes | None = None,
    api_key: str | None = None,
    image_model: str = "gemini-3.1-flash-image",
    sprites_dir: str | Path = DEFAULT_SPRITES_DIR,
    http_client: httpx.AsyncClient | None = None,
) -> Path | None:
    """Generate and save a clean transparent 6-frame WebP sprite sheet for `character`."""
    if not api_key or not api_key.strip():
        return None

    folder = Path(sprites_dir)
    folder.mkdir(parents=True, exist_ok=True)
    slug = character_slug(character)
    suffix = "_voice" if mode == "voice" else ""
    out_path = folder / f"stripe_{slug}{suffix}.webp"

    refs: list[tuple[bytes, str]] = []
    if portrait_bytes:
        refs.append((portrait_bytes, _detect_mime(portrait_bytes)))

    # Attach Light Yagami sprite sheet as composition/layout guide when available
    ref_template = folder / (
        "stripe_light_yagami_voice.webp" if mode == "voice" else "stripe_light_yagami.webp"
    )
    ref_png = _flatten_ref_sprite_on_white(ref_template)
    if ref_png is not None:
        refs.append((ref_png, "image/png"))

    prompt = _build_sprite_generation_prompt(character, anime, mode=mode)
    raw_img = await _call_gemini_image_generate(
        api_key=api_key,
        prompt=prompt,
        ref_images=refs,
        image_model=image_model,
        http_client=http_client,
    )
    if raw_img is None:
        return None

    try:
        with Image.open(io.BytesIO(raw_img)) as loaded:
            cleaned = remove_solid_background(loaded)
        frames = slice_sprite_sheet(cleaned, expected_frames=6)
        if len(frames) < 3:
            logger.warning("Generated sprite sheet for %s (%s) had only %d frames; keeping cleaned sheet.", character, mode, len(frames))
        cleaned.save(out_path, format="WEBP", lossless=False, quality=92, method=4)
        logger.info("Saved generated character sprite sheet: %s (%d frames)", out_path, len(frames))
        return out_path
    except OSError as exc:
        logger.warning("Failed to post-process generated sprite sheet for %s: %s", character, exc)
        return None


async def ensure_character_sprites(
    character: str,
    anime: str = "",
    *,
    portrait_bytes: bytes | None = None,
    generator: GeminiCarouselGenerator | None = None,
    api_key: str | None = None,
    image_model: str = "gemini-3.1-flash-image",
    sprites_dir: str | Path = DEFAULT_SPRITES_DIR,
    auto_generate: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> CharacterSpriteSet:
    """Return local sprites for `character`, auto-generating any missing sheet when enabled."""
    existing = find_character_sprites(character, sprites_dir=sprites_dir)
    if existing.has_both or not auto_generate:
        return existing

    resolved_key = (api_key or "").strip()
    resolved_model = image_model
    if not resolved_key and generator is not None:
        resolved_key = getattr(generator, "_api_key", "") or ""
        resolved_model = getattr(generator, "_image_model", image_model) or image_model
    if not resolved_key:
        return existing

    action_path = existing.action_path
    voice_path = existing.voice_path

    tasks: list[tuple[str, Any]] = []
    if action_path is None:
        tasks.append(
            (
                "action",
                generate_character_sprite_sheet(
                    character,
                    anime,
                    mode="action",
                    portrait_bytes=portrait_bytes,
                    api_key=resolved_key,
                    image_model=resolved_model,
                    sprites_dir=sprites_dir,
                    http_client=http_client,
                ),
            )
        )
    if voice_path is None:
        tasks.append(
            (
                "voice",
                generate_character_sprite_sheet(
                    character,
                    anime,
                    mode="voice",
                    portrait_bytes=portrait_bytes,
                    api_key=resolved_key,
                    image_model=resolved_model,
                    sprites_dir=sprites_dir,
                    http_client=http_client,
                ),
            )
        )

    if tasks:
        results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)
        for (mode, _), res in zip(tasks, results, strict=True):
            if isinstance(res, Path):
                if mode == "action":
                    action_path = res
                else:
                    voice_path = res

    return CharacterSpriteSet(slug=existing.slug, action_path=action_path, voice_path=voice_path)


def _load_scaled_layer(path: Path, *, mode: str = "RGBA", shift_y: int = 0) -> Image.Image | None:
    if not path.is_file():
        return None
    try:
        with Image.open(path) as raw:
            if mode == "RGB":
                return ImageOps.fit(
                    raw.convert("RGB"),
                    (VIDEO_WIDTH, VIDEO_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                )
            scaled = raw.convert("RGBA").resize((VIDEO_WIDTH, VIDEO_HEIGHT), Image.Resampling.LANCZOS)
            if shift_y == 0:
                return scaled
            shifted = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
            shifted.alpha_composite(scaled, (0, shift_y))
            return shifted
    except OSError:
        return None


def load_courtroom_level_assets(
    level_design_dir: str | Path = DEFAULT_LEVEL_DESIGN_DIR,
) -> CourtroomLevelAssets | None:
    """Load the handcrafted gothic courtroom layers from `assets/level_design/`."""
    folder = Path(level_design_dir)
    chambre_path = folder / "chambre.jpeg"
    if not chambre_path.is_file():
        chambre_path = folder / "chambre.png"
    chambre = _load_scaled_layer(chambre_path, mode="RGB")
    if chambre is None:
        return None
    return CourtroomLevelAssets(
        chambre=chambre,
        # Ground the judge's podium/stairs firmly on the cathedral floor (+400px)
        bureau=_load_scaled_layer(folder / "bureau.png", mode="RGBA", shift_y=400),
        # Ground the defendant dock flush with the bottom of the 1080×1920 frame (+74px)
        accuser=_load_scaled_layer(folder / "accuser.png", mode="RGBA", shift_y=74),
        chaine=_load_scaled_layer(folder / "chaine.png", mode="RGBA"),
        balance=_load_scaled_layer(folder / "balance.png", mode="RGBA"),
        hamer=_load_scaled_layer(folder / "hamer.png", mode="RGBA"),
    )


def _apply_bottom_fade(rgba: Image.Image, fade_fraction: float = 0.14) -> Image.Image:
    """Softly fade the bottom edge of a character sprite so it blends seamlessly behind the dock."""
    out = rgba.copy()
    w, h = out.size
    fade_h = max(8, int(h * fade_fraction))
    alpha_buf = bytearray(out.getchannel("A").tobytes())
    y_start = h - fade_h
    for y in range(y_start, h):
        factor = max(0.0, 1.0 - ((y - y_start) / float(fade_h)))
        row_off = y * w
        for x in range(w):
            v = alpha_buf[row_off + x]
            if v > 0:
                alpha_buf[row_off + x] = int(v * factor)
    out.putalpha(Image.frombytes("L", (w, h), bytes(alpha_buf)))
    return out


def _compose_courtroom_stage_bg(
    assets: CourtroomLevelAssets,
    *,
    role: str,
    intensity: float = 0.0,
    include_bureau: bool = True,
    theme_color: str = "crimson",
) -> Image.Image:
    """Build the gothic courtroom background (`chambre` + optional `bureau` + character-themed lighting)."""
    theme = get_trial_theme(theme_color)
    bg = assets.chambre.copy()
    bg = ImageEnhance.Contrast(bg).enhance(1.12)
    bg = ImageEnhance.Brightness(bg).enhance(0.84 if role in {"exhibit", "cta"} else 0.90)
    rgba = bg.convert("RGBA")

    if include_bureau and assets.bureau is not None:
        # Slightly darken bureau behind the defendant so the character pops forward with depth
        bureau_layer = assets.bureau.copy()
        if role in {"hook", "exhibit", "fact", "cta", "signature"}:
            rgb_b = ImageEnhance.Brightness(bureau_layer.convert("RGB")).enhance(0.68)
            bureau_layer = Image.merge("RGBA", (*rgb_b.split(), bureau_layer.getchannel("A")))
        rgba.alpha_composite(bureau_layer)

    # Full-room subtle ambient tint (e.g. Attack Titan deep emerald green vs Death Note crimson)
    if role != "defense":
        rgba = Image.alpha_composite(rgba, Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), theme.ambient_rgba))

    # Mood lighting wash (amber for defense, character theme spotlight for accusation/verdict/climax)
    glow = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx = VIDEO_WIDTH // 2
    if role == "defense":
        for r in range(620, 60, -40):
            a = int(max(4, 62 * (1.0 - r / 620.0) ** 1.6))
            gd.ellipse([cx - r, 860 - r, cx + r, 860 + r], fill=(255, 185, 50, a))
    else:
        peak = int(76 + 70 * max(0.0, min(1.0, intensity)))
        cy = 760 if role != "verdict" else 860
        gr, gg, gb = theme.glow_rgb
        for r in range(660, 60, -40):
            a = int(max(4, peak * (1.0 - r / 660.0) ** 1.45))
            gd.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(gr, gg, gb, a))
    rgba = Image.alpha_composite(rgba, glow)

    # Subtle radial vignette so focus stays dead-center
    if role == "cta":
        rgba = Image.alpha_composite(rgba, Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (8, 4, 8, 95)))
    return rgba


def compose_character_in_dock_frame(
    assets: CourtroomLevelAssets,
    pose_rgba: Image.Image,
    *,
    role: str,
    intensity: float = 0.0,
    include_chains: bool = True,
    theme_color: str = "crimson",
    scale_boost: float = 1.0,
) -> Image.Image:
    """Place one character sprite pose inside the wooden defendant dock (`accuser.png`) in the courtroom."""
    stage = _compose_courtroom_stage_bg(
        assets,
        role=role,
        intensity=intensity,
        include_bureau=True,
        theme_color=theme_color,
    )

    # Scale sprite pose so head sits cleanly around y=460..500 and torso/waist drops behind accuser dock
    target_h = round((840 if role != "exhibit" else 810) * scale_boost)
    max_w = round(720 * scale_boost)
    scale = min(target_h / max(1, pose_rgba.height), max_w / max(1, pose_rgba.width))
    new_w = max(2, round(pose_rgba.width * scale))
    new_h = max(2, round(pose_rgba.height * scale))
    scaled_pose = pose_rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)
    scaled_pose = _apply_bottom_fade(scaled_pose, fade_fraction=0.14)

    # Anchor bottom of character sprite at y=1325 (behind accuser wooden rail at y~1115 and lectern at y~1175)
    dock_anchor_y = 1325 if role != "exhibit" else 1300
    paste_x = (VIDEO_WIDTH - new_w) // 2
    paste_y = max(260, dock_anchor_y - new_h)

    # Subtle dark contact shadow inside the dock behind the character
    shadow = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).ellipse(
        [paste_x - 30, paste_y + int(new_h * 0.15), paste_x + new_w + 30, paste_y + new_h],
        fill=(0, 0, 0, 95),
    )
    stage = Image.alpha_composite(stage, shadow.filter(ImageFilter.GaussianBlur(radius=32)))

    # Character stands IN FRONT OF chambre + bureau, BEHIND accuser.png!
    stage.alpha_composite(scaled_pose, (paste_x, paste_y))

    if assets.accuser is not None:
        stage.alpha_composite(assets.accuser)
    if include_chains and assets.chaine is not None:
        stage.alpha_composite(assets.chaine)

    return stage.convert("RGB")


def compose_portrait_in_dock_frame(
    assets: CourtroomLevelAssets,
    portrait_bytes: bytes | None,
    *,
    role: str,
    theme_color: str = "crimson",
) -> Image.Image:
    """Fallback when no sprite sheet exists: frame the official AniList portrait cleanly above the dock."""
    theme = get_trial_theme(theme_color)
    stage = _compose_courtroom_stage_bg(
        assets,
        role=role,
        intensity=0.35,
        include_bureau=True,
        theme_color=theme_color,
    )
    if portrait_bytes is not None:
        try:
            with Image.open(io.BytesIO(portrait_bytes)) as raw_p:
                card_w, card_h = 580, 740
                framed = ImageOps.fit(
                    raw_p.convert("RGB"),
                    (card_w, card_h),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.2),
                )
                card_x = (VIDEO_WIDTH - card_w) // 2
                card_y = 430
                glow = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
                ImageDraw.Draw(glow).rounded_rectangle(
                    [card_x - 14, card_y - 14, card_x + card_w + 14, card_y + card_h + 14],
                    radius=26,
                    fill=(*theme.glow_rgb, 140),
                )
                stage = Image.alpha_composite(stage, glow.filter(ImageFilter.GaussianBlur(radius=22)))
                mask = Image.new("L", (card_w, card_h), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, card_w, card_h], radius=22, fill=255)
                stage.paste(framed, (card_x, card_y), mask)
                ImageDraw.Draw(stage, "RGBA").rounded_rectangle(
                    [card_x, card_y, card_x + card_w, card_y + card_h],
                    radius=22,
                    outline=(*theme.bright_rgb, 240),
                    width=5,
                )
        except OSError:
            pass

    if assets.accuser is not None:
        stage.alpha_composite(assets.accuser)
    if assets.chaine is not None:
        stage.alpha_composite(assets.chaine)
    return stage.convert("RGB")


def _sample_wav_rms_bins(wav_path: Path | None, *, bin_s: float = 0.15) -> list[float]:
    """Compute normalized per-window audio RMS energy [0..1] from a PCM WAV file for talking sync."""
    if wav_path is None or not wav_path.is_file():
        return []
    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            if sw != 2 or sr <= 0 or n_ch <= 0:
                return []
            frames_per_bin = max(1, round(sr * bin_s))
            energies: list[float] = []
            while True:
                raw = wf.readframes(frames_per_bin)
                if not raw:
                    break
                n_samples = len(raw) // 2
                if n_samples == 0:
                    break
                # Downsample stride for speed while preserving RMS envelope
                stride = max(1, n_samples // 160)
                acc = 0.0
                cnt = 0
                for idx in range(0, n_samples, stride):
                    sample = struct.unpack_from("<h", raw, idx * 2)[0]
                    acc += float(sample * sample)
                    cnt += 1
                rms = math.sqrt(acc / max(1, cnt))
                energies.append(rms)
            if not energies:
                return []
            peak = max(energies)
            if peak <= 1.0:
                return [0.0] * len(energies)
            return [min(1.0, e / peak) for e in energies]
    except (OSError, wave.Error, struct.error):
        return []


def build_sprite_animation_timeline(
    role: str,
    duration_s: float,
    num_frames: int,
    *,
    audio_wav: Path | None = None,
) -> list[tuple[int, float]]:
    """Return a list of `(frame_index, hold_seconds)` beats summing to `duration_s`."""
    if num_frames <= 1:
        return [(0, max(0.1, duration_s))]

    last = num_frames - 1
    timeline: list[tuple[int, float]] = []

    if role == "hook":
        # AI narrator speaks: 1 deliberate shift only (calm cold stare -> sinister shadowed smirk)
        if last == 0 or duration_s < 1.2:
            return [(0, duration_s)]
        t1 = round(duration_s * 0.56, 3)
        return [(0, t1), (1, max(0.1, duration_s - t1))]

    if role == "fact":
        # AI narrator exposes the evidence: at most 1-2 slow deliberate shifts (never fidgety!)
        if last == 0 or duration_s < 1.5:
            return [(0, duration_s)]
        if duration_s < 5.0:
            t1 = round(duration_s * 0.55, 3)
            return [(0, t1), (1, max(0.1, duration_s - t1))]
        t1 = round(duration_s * 0.38, 3)
        t2 = round(duration_s * 0.36, 3)
        t3 = max(0.1, duration_s - t1 - t2)
        return [(0, t1), (1, t2), (0, t3)]

    if role == "cta":
        # AI narrator outro ("J'ai tort ?"): 1 deliberate shift (smirk -> cold direct stare)
        if last == 0 or duration_s < 1.2:
            return [(min(1, last), duration_s)]
        t1 = round(duration_s * 0.45, 3)
        return [(1, t1), (0, max(0.1, duration_s - t1))]

    if role == "signature":
        # Cult antagonist climax (e.g. Light's maniacal Kira laugh!): rapid buildup -> audio-reactive crimson peak!
        intro_steps = [
            (min(1, last), min(0.28, duration_s * 0.08)),
            (min(2, last), min(0.32, duration_s * 0.10)),
            (min(3, last), min(0.34, duration_s * 0.11)),
        ]
        elapsed = 0.0
        for fi, dt in intro_steps:
            if elapsed >= duration_s:
                break
            step_d = min(dt, duration_s - elapsed)
            timeline.append((fi, step_d))
            elapsed += step_d
        peak_pair = (max(0, last - 1), last)
        energies = _sample_wav_rms_bins(audio_wav, bin_s=0.14)
        toggle = 0
        while elapsed < duration_s - 1e-3:
            bin_idx = int(elapsed / 0.14)
            energy = energies[bin_idx] if bin_idx < len(energies) else 0.75
            # Faster manic shaking on loudest laugh peaks!
            step_d = min(0.12 if energy > 0.45 else 0.20, duration_s - elapsed)
            fi = peak_pair[toggle % 2] if energy > 0.18 else min(3, last)
            timeline.append((fi, step_d))
            elapsed += step_d
            toggle += 1
        return timeline

    # Real VO exhibit scene ("exhibit"): audio-reactive talking & gesturing synced ONLY to the character's voice!
    bin_s = 0.16
    energies = _sample_wav_rms_bins(audio_wav, bin_s=bin_s)
    talk_frames = [i for i in range(1, max(2, last))] if num_frames >= 4 else list(range(1, num_frames))
    if not talk_frames:
        talk_frames = [0]
    strong_frame = max(talk_frames)
    rest_frames = (0, last)

    elapsed = 0.0
    step_idx = 0
    while elapsed < duration_s - 1e-3:
        dt = min(bin_s, duration_s - elapsed)
        energy = energies[step_idx] if step_idx < len(energies) else 0.55
        if energy < 0.10:
            fi = rest_frames[0] if step_idx < 2 else rest_frames[(step_idx // 3) % len(rest_frames)]
        elif energy > 0.68:
            fi = strong_frame if (step_idx % 2 == 0) else talk_frames[step_idx % len(talk_frames)]
        else:
            fi = talk_frames[step_idx % len(talk_frames)]
        timeline.append((fi, dt))
        elapsed += dt
        step_idx += 1

    # Merge consecutive identical frame indices to keep concat list compact
    merged: list[tuple[int, float]] = []
    for fi, dt in timeline:
        if merged and merged[-1][0] == fi:
            merged[-1] = (fi, merged[-1][1] + dt)
        else:
            merged.append((fi, dt))
    return merged


def _draw_lightning_overlay(
    seed: int,
    *,
    bolt_count: int = 5,
    glow_rgb: tuple[int, int, int] = (255, 224, 92),
    accent_rgb: tuple[int, int, int] = (60, 245, 130),
) -> Image.Image:
    """Draw dramatic jagged anime transformation lightning forks with soft outer glow."""
    import random

    rng = random.Random(seed)
    glow_layer = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
    core_layer = Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    cd = ImageDraw.Draw(core_layer)
    cx, cy = VIDEO_WIDTH // 2, 860

    for b_idx in range(bolt_count):
        # Frame the transformation from left/right outer sky toward the shoulders & dock (keep face unobstructed!)
        side = -1 if (b_idx % 2 == 0) else 1
        sx = cx + side * rng.randint(180, 460)
        sy = rng.randint(110, 420) if b_idx < 3 else rng.randint(480, 820)
        ex = cx + side * rng.randint(110, 340)
        ey = cy + rng.randint(20, 320)
        steps = rng.randint(7, 11)
        pts: list[tuple[int, int]] = [(sx, sy)]
        for s in range(1, steps):
            frac = s / float(steps)
            px = round(sx + (ex - sx) * frac + rng.randint(-46, 46))
            py = round(sy + (ey - sy) * frac + rng.randint(-26, 26))
            pts.append((px, py))
        pts.append((ex, ey))

        outer_col = glow_rgb if b_idx % 3 != 2 else accent_rgb
        gd.line(pts, fill=(*outer_col, 210), width=rng.randint(16, 26), joint="curve")
        cd.line(pts, fill=(255, 255, 232, 245), width=rng.randint(4, 7), joint="curve")

        # Add a side branch halfway down
        mid_i = len(pts) // 2
        bx, by = pts[mid_i]
        branch = [(bx, by)]
        for k in range(1, 4):
            bx += rng.randint(-95, 95)
            by += rng.randint(35, 95)
            branch.append((bx, by))
        gd.line(branch, fill=(*outer_col, 165), width=11, joint="curve")
        cd.line(branch, fill=(255, 255, 225, 215), width=3, joint="curve")

    blurred = glow_layer.filter(ImageFilter.GaussianBlur(radius=14))
    return Image.alpha_composite(blurred, core_layer)


def render_transformation_scene_mp4(
    ffmpeg_bin: str,
    *,
    assets: CourtroomLevelAssets,
    sprite_frames: Sequence[Image.Image],
    duration_s: float,
    output_mp4: Path,
    work_dir: Path,
    audio_wav: Path | None = None,
    theme_color: str = "emerald",
    zoom_start: float = 1.02,
    zoom_end: float = 1.06,
    fps: int = 30,
) -> bool:
    """Render an anime Titan-style transformation climax (hand bite -> lightning flash -> roaring Titan)."""
    if not sprite_frames:
        return False

    work_dir.mkdir(parents=True, exist_ok=True)
    n_poses = len(sprite_frames)
    theme = get_trial_theme(theme_color)

    # Pre-composite each transformation stage (full Titan final poses get a heroic +12% scale boost!)
    composed_poses: list[Image.Image] = []
    for idx, pose in enumerate(sprite_frames):
        progress = idx / max(1, n_poses - 1)
        scale_boost = 1.0 + (0.14 if idx >= n_poses - 2 else (0.06 if idx >= n_poses - 3 else 0.0))
        composed_poses.append(
            compose_character_in_dock_frame(
                assets,
                pose,
                role="signature",
                intensity=0.45 + 0.55 * progress,
                include_chains=True,
                theme_color=theme_color,
                scale_boost=scale_boost,
            )
        )

    # Pre-generate 6 reusable crackling lightning overlays (fast & dynamic!)
    lightning_bank = [
        _draw_lightning_overlay(seed=700 + i * 37, bolt_count=5, accent_rgb=theme.bright_rgb)
        for i in range(6)
    ]

    total_d = max(1.2, duration_s)
    total_frames = max(1, round(total_d * fps))
    energies = _sample_wav_rms_bins(audio_wav, bin_s=0.10)

    # Timed transformation choreography across all 6 frames:
    # 0.00..0.10: calm -> 0.10..0.22: hand bite -> 0.22..0.36: golden lightning surge
    # 0.36..0.50: mid-transformation muscle Titan + BLINDING FLASH -> 0.50..0.64: steam Titan
    # 0.64..1.00: FULL ATTACK TITAN ROARING with crackling lightning + tremor!
    stage_cutoffs = (0.10, 0.22, 0.36, 0.50, 0.64, 1.01)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{VIDEO_WIDTH}x{VIDEO_HEIGHT}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-pix_fmt",
        "yuv420p",
        str(output_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    denom = float(max(1, total_frames - 1))
    z0 = max(1.0, zoom_start)
    z1 = max(1.0, zoom_end)

    try:
        for f_idx in range(total_frames):
            frac = f_idx / denom
            t_s = f_idx / float(fps)
            stage_i = 0
            for idx_cut, cutoff in enumerate(stage_cutoffs):
                if frac < cutoff:
                    stage_i = min(idx_cut, n_poses - 1)
                    break

            frame_rgba = composed_poses[stage_i].convert("RGBA")

            # Layer crackling anime lightning arcs during stages 2, 3, 4, and loud roar peaks on stage 5!
            bin_i = int(t_s / 0.10)
            energy = energies[bin_i] if bin_i < len(energies) else 0.70
            if stage_i in {2, 3, 4} or (stage_i >= 5 and (f_idx % 4 in {0, 1} or energy > 0.55)):
                bolt_ov = lightning_bank[(f_idx // 2) % len(lightning_bank)]
                frame_rgba = Image.alpha_composite(frame_rgba, bolt_ov)

            # Blinding golden-emerald transformation flash peaks right at stage 2->3 & stage 3->4 transitions!
            flash_a = 0.0
            for peak_frac, width_frac, max_a in ((0.36, 0.085, 225.0), (0.50, 0.070, 175.0), (0.64, 0.055, 125.0)):
                dist = abs(frac - peak_frac)
                if dist < width_frac:
                    flash_a = max(flash_a, max_a * (1.0 - dist / width_frac) ** 1.4)
            if flash_a > 4.0:
                flash_col = (255, 246, 180, int(min(240, flash_a)))
                frame_rgba = Image.alpha_composite(
                    frame_rgba,
                    Image.new("RGBA", (VIDEO_WIDTH, VIDEO_HEIGHT), flash_col),
                )

            frame_rgb = frame_rgba.convert("RGB")

            # Smooth continuous sub-pixel zoom + energetic Titan roar tremor on stages 3..5!
            z = z0 + (z1 - z0) * frac
            shake_px = 0.0
            shake_py = 0.0
            if stage_i >= 3:
                amp = 10.0 * (0.45 + 0.55 * energy)
                shake_px = amp * math.sin(f_idx * 2.15)
                shake_py = amp * 0.7 * math.cos(f_idx * 2.65)
                z = max(z, 1.03)  # Guarantee headroom for sub-pixel tremor crop without clamping

            cw = VIDEO_WIDTH / z
            ch = VIDEO_HEIGHT / z
            x0 = max(0.0, min(VIDEO_WIDTH - cw, (VIDEO_WIDTH - cw) * 0.5 + shake_px))
            y0 = max(0.0, min(VIDEO_HEIGHT - ch, (VIDEO_HEIGHT - ch) * 0.5 + shake_py))
            out_im = frame_rgb.resize(
                (VIDEO_WIDTH, VIDEO_HEIGHT),
                resample=Image.Resampling.BILINEAR,
                box=(x0, y0, x0 + cw, y0 + ch),
            )
            proc.stdin.write(out_im.tobytes())

        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        rc = proc.wait(timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        proc.kill()
        logger.warning("Transformation scene FFmpeg pipe failed: %s", exc)
        return False

    if rc != 0:
        logger.warning(
            "Transformation scene FFmpeg render failed: %s",
            stderr_bytes.decode("utf-8", errors="ignore")[:240],
        )
        return False
    return output_mp4.is_file() and output_mp4.stat().st_size > 1024


def render_animated_sprite_scene_mp4(
    ffmpeg_bin: str,
    *,
    assets: CourtroomLevelAssets,
    sprite_frames: Sequence[Image.Image],
    role: str,
    duration_s: float,
    output_mp4: Path,
    work_dir: Path,
    audio_wav: Path | None = None,
    theme_color: str = "crimson",
    zoom_start: float = 1.0,
    zoom_end: float = 1.015,
    fps: int = 30,
) -> bool:
    """Render a hyper-fluid 30 FPS courtroom scene MP4 using floating-point sub-pixel camera glide."""
    if not sprite_frames:
        return False

    work_dir.mkdir(parents=True, exist_ok=True)
    n_poses = len(sprite_frames)
    composed_poses: list[Image.Image] = []
    for idx, pose in enumerate(sprite_frames):
        if role == "signature":
            intensity = 0.55 + 0.45 * (idx / max(1, n_poses - 1))
        elif role in {"hook", "cta"}:
            intensity = 0.30 + 0.35 * (idx / max(1, n_poses - 1))
        else:
            intensity = 0.35 + 0.25 * (idx / max(1, n_poses - 1))
        composed_poses.append(
            compose_character_in_dock_frame(
                assets,
                pose,
                role=role,
                intensity=intensity,
                include_chains=True,
                theme_color=theme_color,
            )
        )

    timeline = build_sprite_animation_timeline(role, duration_s, n_poses, audio_wav=audio_wav)
    total_d = max(0.2, duration_s)
    total_frames = max(1, round(total_d * fps))

    # Build frame -> pose index lookup table from timeline
    pose_schedule: list[int] = []
    for fi, dt in timeline:
        n_f = max(1, round(dt * fps))
        pose_schedule.extend([fi] * n_f)
    if len(pose_schedule) < total_frames:
        pose_schedule.extend([timeline[-1][0]] * (total_frames - len(pose_schedule)))
    else:
        pose_schedule = pose_schedule[:total_frames]

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{VIDEO_WIDTH}x{VIDEO_HEIGHT}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-pix_fmt",
        "yuv420p",
        str(output_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    denom = float(max(1, total_frames - 1))
    z0 = max(1.0, zoom_start)
    z1 = max(1.0, zoom_end)
    try:
        for f_idx in range(total_frames):
            base_im = composed_poses[pose_schedule[f_idx]]
            z = z0 + (z1 - z0) * (f_idx / denom)
            if z <= 1.00001:
                frame_im = base_im
            else:
                cw = VIDEO_WIDTH / z
                ch = VIDEO_HEIGHT / z
                x0 = (VIDEO_WIDTH - cw) * 0.5
                y0 = (VIDEO_HEIGHT - ch) * 0.5
                frame_im = base_im.resize(
                    (VIDEO_WIDTH, VIDEO_HEIGHT),
                    resample=Image.Resampling.BILINEAR,
                    box=(x0, y0, x0 + cw, y0 + ch),
                )
            proc.stdin.write(frame_im.tobytes())
        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        rc = proc.wait(timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        proc.kill()
        logger.warning("Sprite scene FFmpeg pipe failed (%s): %s", role, exc)
        return False

    if rc != 0:
        logger.warning(
            "Sprite scene FFmpeg render failed (%s): %s",
            role,
            stderr_bytes.decode("utf-8", errors="ignore")[:240],
        )
        return False
    return output_mp4.is_file() and output_mp4.stat().st_size > 1024


def render_defense_scales_scene_mp4(
    ffmpeg_bin: str,
    *,
    assets: CourtroomLevelAssets,
    duration_s: float,
    output_mp4: Path,
    work_dir: Path,
    theme_color: str = "crimson",
    fps: int = 30,
) -> bool:
    """Render the 'DÉFENSE' courtroom scene with smoothly swaying golden scales (`balance.png`)."""
    if assets.balance is None:
        return False

    work_dir.mkdir(parents=True, exist_ok=True)
    bg = _compose_courtroom_stage_bg(
        assets,
        role="defense",
        intensity=0.4,
        include_bureau=True,
        theme_color=theme_color,
    )
    bg_path = work_dir / "defense_bg.png"
    bg.convert("RGB").save(bg_path, format="PNG")

    # Crop & scale balance nicely so it rotates cleanly below the headline and above the grounded podium
    bbox = assets.balance.getbbox()
    bal_crop = assets.balance.crop(bbox) if bbox else assets.balance
    bal_w = 740
    bal_h = round(bal_crop.height * (bal_w / max(1, bal_crop.width)))
    bal_scaled = bal_crop.resize((bal_w, bal_h), Image.Resampling.LANCZOS)
    pad = 120
    bal_canvas = Image.new("RGBA", (bal_w + pad * 2, bal_h + pad * 2), (0, 0, 0, 0))
    bal_canvas.alpha_composite(bal_scaled, (pad, pad))
    bal_path = work_dir / "balance_prop.png"
    bal_canvas.save(bal_path, format="PNG")

    chain_path: Path | None = None
    if assets.chaine is not None:
        chain_path = work_dir / "chains.png"
        assets.chaine.save(chain_path, format="PNG")

    total_d = max(0.2, duration_s)
    bx = (VIDEO_WIDTH - bal_canvas.width) // 2
    by = 885 - bal_canvas.height // 2

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-loop",
        "1",
        "-t",
        f"{total_d:.3f}",
        "-i",
        str(bg_path),
        "-loop",
        "1",
        "-t",
        f"{total_d:.3f}",
        "-i",
        str(bal_path),
    ]
    if chain_path is not None:
        cmd.extend(["-loop", "1", "-t", f"{total_d:.3f}", "-i", str(chain_path)])

    # Gentle pendulum tilt + floating vertical drift on the golden scales
    filt = (
        f"[0:v]fps={fps},format=rgba[bg];"
        f"[1:v]fps={fps},format=rgba,"
        f"rotate='0.065*sin(2*PI*t/2.8)':c=none:ow=iw:oh=ih[bal];"
        f"[bg][bal]overlay=x={bx}:y='{by}+10*sin(2*PI*t/2.8)':shortest=1[mid]"
    )
    if chain_path is not None:
        filt += f";[2:v]fps={fps},format=rgba[ch];[mid][ch]overlay=0:0:shortest=1,format=yuv420p[vout]"
    else:
        filt += ";[mid]format=yuv420p[vout]"

    cmd.extend(
        [
            "-filter_complex",
            filt,
            "-map",
            "[vout]",
            "-t",
            f"{total_d:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            str(output_mp4),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=90)
    if proc.returncode != 0:
        logger.warning("Defense scales scene FFmpeg render failed: %s", (proc.stderr or "")[:240])
        return False
    return output_mp4.is_file() and output_mp4.stat().st_size > 1024


def render_verdict_gavel_scene_mp4(
    ffmpeg_bin: str,
    *,
    assets: CourtroomLevelAssets,
    duration_s: float,
    output_mp4: Path,
    work_dir: Path,
    theme_color: str = "crimson",
    fps: int = 30,
) -> bool:
    """Render the 'VERDICT' courtroom scene with a dramatic double gavel-slam impact (`hamer.png`)."""
    if assets.hamer is None:
        return False

    theme = get_trial_theme(theme_color)
    work_dir.mkdir(parents=True, exist_ok=True)
    bg = _compose_courtroom_stage_bg(
        assets,
        role="verdict",
        intensity=0.85,
        include_bureau=True,
        theme_color=theme_color,
    )
    bg_path = work_dir / "verdict_bg.png"
    bg.convert("RGB").save(bg_path, format="PNG")

    bbox = assets.hamer.getbbox()
    gav_crop = assets.hamer.crop(bbox) if bbox else assets.hamer
    gav_w = 820
    gav_h = round(gav_crop.height * (gav_w / max(1, gav_crop.width)))
    gav_scaled = gav_crop.resize((gav_w, gav_h), Image.Resampling.LANCZOS)
    pad = 140
    gav_canvas = Image.new("RGBA", (gav_w + pad * 2, gav_h + pad * 2), (0, 0, 0, 0))
    gav_canvas.alpha_composite(gav_scaled, (pad, pad))
    gav_path = work_dir / "gavel_prop.png"
    gav_canvas.save(gav_path, format="PNG")

    chain_path: Path | None = None
    if assets.chaine is not None:
        chain_path = work_dir / "chains.png"
        assets.chaine.save(chain_path, format="PNG")

    total_d = max(0.3, duration_s)
    gx = (VIDEO_WIDTH - gav_canvas.width) // 2
    gy = 910 - gav_canvas.height // 2

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-loop",
        "1",
        "-t",
        f"{total_d:.3f}",
        "-i",
        str(bg_path),
        "-loop",
        "1",
        "-t",
        f"{total_d:.3f}",
        "-i",
        str(gav_path),
    ]
    if chain_path is not None:
        cmd.extend(["-loop", "1", "-t", f"{total_d:.3f}", "-i", str(chain_path)])

    # DOUBLE gavel slam synced millisecond-exact to sfx_gavel_double.mp3 (+0.25s delay -> hits at t=0.35s & t=0.99s!)
    rot_expr = (
        "if(lt(t,0.22),0.27*(t/0.22),"
        "if(lt(t,0.35),0.27-0.33*((t-0.22)/0.13),"
        "if(lt(t,0.62),-0.06*exp(-9*(t-0.35))*cos(38*(t-0.35)),"
        "if(lt(t,0.86),0.27*((t-0.62)/0.24),"
        "if(lt(t,0.99),0.27-0.33*((t-0.86)/0.13),"
        "if(lt(t,1.35),-0.06*exp(-8*(t-0.99))*cos(38*(t-0.99)),"
        "0.012*sin(2*PI*t/2.6)))))))"
    )
    y_expr = (
        f"{gy}+"
        "if(lt(t,0.22),-75*(t/0.22),"
        "if(lt(t,0.35),-75+95*((t-0.22)/0.13),"
        "if(lt(t,0.62),20*exp(-10*(t-0.35))*cos(42*(t-0.35)),"
        "if(lt(t,0.86),-75*((t-0.62)/0.24),"
        "if(lt(t,0.99),-75+95*((t-0.86)/0.13),"
        "if(lt(t,1.35),20*exp(-9*(t-0.99))*cos(42*(t-0.99)),0))))))"
    )
    x_shake = (
        f"{gx}+if(between(t,0.34,0.56),15*sin(78*(t-0.34))*exp(-9*(t-0.34)),"
        "if(between(t,0.98,1.24),16*sin(78*(t-0.98))*exp(-8*(t-0.98)),0))"
    )

    filt = (
        f"[0:v]fps={fps},format=rgba[bg];"
        f"[1:v]fps={fps},format=rgba,rotate='{rot_expr}':c=none:ow=iw:oh=ih[gav];"
        f"[bg][gav]overlay=x='{x_shake}':y='{y_expr}':shortest=1[mid];"
        # Two crisp themed impact flashes right on gavel hit 1 (0.35s) & hit 2 (0.99s)
        f"color=c={theme.flash_hex}@0.38:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:r={fps}:d={total_d:.3f},format=rgba[fl];"
        f"[mid][fl]overlay=0:0:enable='between(t,0.34,0.47)+between(t,0.98,1.12)':shortest=1[hit]"
    )
    if chain_path is not None:
        filt += f";[2:v]fps={fps},format=rgba[ch];[hit][ch]overlay=0:0:shortest=1,format=yuv420p[vout]"
    else:
        filt += ";[hit]format=yuv420p[vout]"

    cmd.extend(
        [
            "-filter_complex",
            filt,
            "-map",
            "[vout]",
            "-t",
            f"{total_d:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            str(output_mp4),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=90)
    if proc.returncode != 0:
        logger.warning("Verdict gavel scene FFmpeg render failed: %s", (proc.stderr or "")[:240])
        return False
    return output_mp4.is_file() and output_mp4.stat().st_size > 1024
