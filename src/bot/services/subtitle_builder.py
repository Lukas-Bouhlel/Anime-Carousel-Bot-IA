"""Dynamic TikTok/CapCut-style ASS karaoke subtitle generator synced to ElevenLabs words."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PIL import ImageFont

from bot.services.elevenlabs_client import WordTimestamp


def _measure_impact_width(text: str, font_size: int) -> float:
    """Estimate rendered uppercase Impact pixel width for strict single-line fitting."""
    for candidate in (Path("C:/Windows/Fonts/impact.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")):
        if candidate.is_file():
            try:
                font = ImageFont.truetype(str(candidate), size=font_size)
                return float(font.getlength(text))
            except OSError:
                continue
    return len(text) * font_size * 0.52


def _to_ass_cs(seconds: float) -> int:
    """Convert seconds to non-negative integer ASS centiseconds."""
    return max(0, int(round(seconds * 100)))


def _format_ass_cs(total_cs: int) -> str:
    """Format integer centiseconds as ASS timestamp `H:MM:SS.cc`."""
    safe_cs = max(0, total_cs)
    cs = safe_cs % 100
    total_s = safe_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _format_ass_time(seconds: float) -> str:
    """Format seconds as ASS timestamp `H:MM:SS.cc`."""
    return _format_ass_cs(_to_ass_cs(seconds))


def _escape_ass_text(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def escape_ass_filter_path(path: Path) -> str:
    """Escape a filesystem path for FFmpeg `ass='...'` filter syntax (Windows-safe)."""
    posix = path.resolve().as_posix()
    return posix.replace(":", r"\:").replace("'", r"\'")


def chunk_words(
    words: Sequence[WordTimestamp],
    *,
    max_words: int = 2,
    max_chars: int = 14,
) -> list[list[WordTimestamp]]:
    """Group spoken words into fast, strictly single-line 1-2 word TikTok subtitle cues."""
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
    font_size: int = 74,
    highlight_bgr: str = "&H002A2AFF&",  # Vivid red #FF2A2A in ASS BGR order
    base_bgr: str = "&H00FFFFFF&",
    margin_v: int = 560,
    margin_l: int = 78,
    margin_r: int = 110,
) -> str:
    """Build a complete ASS subtitle script guaranteed to show at most ONE single line per frame."""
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
        f"&H00000000&,&H80000000&,1,0,0,0,100,100,1,0,1,7,4,2,{margin_l},{margin_r},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    # Leave room for the active-word +8% zoom pop and 7px outline inside margins
    max_line_px = max(320.0, (play_res_x - margin_l - margin_r) * 0.80)
    raw_events: list[tuple[int, int, str]] = []
    for chunk in chunk_words(words, max_words=2, max_chars=14):
        plain_upper = " ".join(w.word.upper() for w in chunk)
        est_w = _measure_impact_width(plain_upper, font_size)
        fit_fs = font_size
        if est_w > max_line_px and est_w > 0:
            fit_fs = max(42, int(font_size * (max_line_px / est_w)))
        fs_prefix = f"\\q2\\fs{fit_fs}" if fit_fs != font_size else "\\q2"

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
                disp_word = "X" + w.word[3:] if w.word.lower().rstrip(".,!?;:") == "ixe" else w.word
                token = _escape_ass_text(disp_word.upper())
                if idx == active_idx:
                    parts.append(
                        f"{{\\c{highlight_bgr}\\fscx108\\fscy108}}{token}{{\\c{base_bgr}\\fscx100\\fscy100}}"
                    )
                else:
                    parts.append(token)
            line_text = f"{{{fs_prefix}}}" + " ".join(parts)
            raw_events.append((_to_ass_cs(start_s), _to_ass_cs(end_s), line_text))

    # Globally eliminate ANY overlap across chunk boundaries (in exact ASS centiseconds)
    # so libass NEVER stacks two Dialogue events vertically on the same frame.
    raw_events.sort(key=lambda ev: ev[0])
    events: list[str] = []
    last_end_cs = 0
    for i, (start_cs, end_cs, line_text) in enumerate(raw_events):
        safe_start_cs = max(start_cs, last_end_cs)
        next_start_cs = raw_events[i + 1][0] if i + 1 < len(raw_events) else end_cs
        safe_end_cs = min(end_cs, next_start_cs) if i + 1 < len(raw_events) else end_cs
        if safe_end_cs <= safe_start_cs:
            continue
        last_end_cs = safe_end_cs
        events.append(
            f"Dialogue: 0,{_format_ass_cs(safe_start_cs)},{_format_ass_cs(safe_end_cs)},TikTok,,0,0,0,,{line_text}"
        )
    return header + "\n".join(events) + "\n"
