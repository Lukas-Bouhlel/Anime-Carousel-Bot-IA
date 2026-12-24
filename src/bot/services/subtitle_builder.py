"""Dynamic TikTok/CapCut-style ASS karaoke subtitle generator synced to ElevenLabs words."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from bot.services.elevenlabs_client import WordTimestamp


def _format_ass_time(seconds: float) -> str:
    """Format seconds as ASS timestamp `H:MM:SS.cc`."""
    safe = max(0.0, seconds)
    total_cs = int(round(safe * 100))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass_text(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("{", "(").replace("}", ")")


def escape_ass_filter_path(path: Path) -> str:
    """Escape a filesystem path for FFmpeg `ass='...'` filter syntax (Windows-safe)."""
    posix = path.resolve().as_posix()
    return posix.replace(":", r"\:").replace("'", r"\'")


def chunk_words(
    words: Sequence[WordTimestamp],
    *,
    max_words: int = 3,
    max_chars: int = 18,
) -> list[list[WordTimestamp]]:
    """Group spoken words into fast, punchy 2-3 word TikTok subtitle phrases."""
    chunks: list[list[WordTimestamp]] = []
    cur: list[WordTimestamp] = []
    cur_len = 0
    for w in words:
        wlen = len(w.word)
        if cur and (len(cur) >= max_words or (cur_len + 1 + wlen) > max_chars):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(w)
        cur_len += wlen if cur_len == 0 else (1 + wlen)
        # Break naturally on strong punctuation for crisp rhythmic pacing
        if w.word.endswith((".", "!", "?", "…", ":", ";")):
            chunks.append(cur)
            cur = []
            cur_len = 0
    if cur:
        chunks.append(cur)
    return chunks


def build_tiktok_ass(
    words: Sequence[WordTimestamp],
    *,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    font_name: str = "Impact",
    font_size: int = 86,
    highlight_bgr: str = "&H002A2AFF&",  # Vivid red #FF2A2A in ASS BGR order
    base_bgr: str = "&H00FFFFFF&",
    margin_v: int = 560,
) -> str:
    """Build a complete ASS subtitle script highlighting each spoken word in real time."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_res_x}\n"
        f"PlayResY: {play_res_y}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: TikTok,{font_name},{font_size},{base_bgr},{highlight_bgr},"
        f"&H00000000&,&H80000000&,1,0,0,0,100,100,1,0,1,7,4,2,74,106,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    for chunk in chunk_words(words, max_words=3, max_chars=18):
        for active_idx, active_word in enumerate(chunk):
            start_s = active_word.start_s
            end_s = (
                chunk[active_idx + 1].start_s
                if active_idx + 1 < len(chunk)
                else max(active_word.end_s, active_word.start_s + 0.18)
            )
            if end_s <= start_s:
                end_s = start_s + 0.12
            parts: list[str] = []
            for idx, w in enumerate(chunk):
                token = _escape_ass_text(w.word.upper())
                if idx == active_idx:
                    parts.append(
                        f"{{\\c{highlight_bgr}\\fscx110\\fscy110}}{token}{{\\c{base_bgr}\\fscx100\\fscy100}}"
                    )
                else:
                    parts.append(token)
            line_text = " ".join(parts)
            events.append(
                f"Dialogue: 0,{_format_ass_time(start_s)},{_format_ass_time(end_s)},TikTok,,0,0,0,,{line_text}"
            )
    return header + "\n".join(events) + "\n"
