"""InlineKeyboard builders and compact callback_data codec (<= 64 bytes)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Final, Literal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models.slide import CarouselPage, Category, VoteValue

CALLBACK_MAX_BYTES: Final[int] = 64
CALLBACK_NOOP: Final[str] = "c:noop"

_CAT_TO_CODE: Final[dict[Category | None, str]] = {
    None: "all",
    Category.TOP_MOIS: "tm",
    Category.ACTUS: "ac",
    Category.POWER_LEVEL: "pl",
    Category.ANECDOTE: "an",
}
_CODE_TO_CAT: Final[dict[str, Category | None]] = {v: k for k, v in _CAT_TO_CODE.items()}


def _check_size(data: str) -> str:
    size = len(data.encode("utf-8"))
    if size > CALLBACK_MAX_BYTES:
        raise ValueError(f"callback_data exceeds {CALLBACK_MAX_BYTES} bytes ({size}): {data!r}")
    return data


def encode_nav(category: Category | None, index: int) -> str:
    """Encode navigation callback: `c:nav:<cat>:<index>`."""
    return _check_size(f"c:nav:{_CAT_TO_CODE[category]}:{index}")


def encode_category(category: Category | None) -> str:
    """Encode category filter callback: `c:cat:<cat>`."""
    return _check_size(f"c:cat:{_CAT_TO_CODE[category]}")


def encode_vote(
    slide_id: int,
    value: VoteValue,
    category: Category | None,
    index: int,
) -> str:
    """Encode vote callback: `c:v:<u|d>:<slide_id>:<cat>:<index>`."""
    flag = "u" if value is VoteValue.UP else "d"
    return _check_size(f"c:v:{flag}:{slide_id}:{_CAT_TO_CODE[category]}:{index}")


@dataclass(frozen=True, slots=True)
class ParsedCallback:
    """Decoded callback action payload."""

    kind: Literal["nav", "cat", "vote", "noop"]
    category: Category | None = None
    index: int = 0
    slide_id: int | None = None
    vote_value: VoteValue | None = None


def parse_callback(data: str) -> ParsedCallback | None:
    """Parse a callback_data string into a typed `ParsedCallback`."""
    if data == CALLBACK_NOOP:
        return ParsedCallback(kind="noop")

    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "c":
        return None

    action = parts[1]
    if action == "nav" and len(parts) == 4:
        if parts[2] not in _CODE_TO_CAT:
            return None
        try:
            index = int(parts[3])
        except ValueError:
            return None
        return ParsedCallback(kind="nav", category=_CODE_TO_CAT[parts[2]], index=index)

    if action == "cat" and len(parts) == 3:
        if parts[2] not in _CODE_TO_CAT:
            return None
        return ParsedCallback(kind="cat", category=_CODE_TO_CAT[parts[2]], index=0)

    if action == "v" and len(parts) == 6:
        flag, raw_id, cat_code, raw_idx = parts[2], parts[3], parts[4], parts[5]
        if flag not in {"u", "d"} or cat_code not in _CODE_TO_CAT:
            return None
        try:
            slide_id = int(raw_id)
            index = int(raw_idx)
        except ValueError:
            return None
        vote_value = VoteValue.UP if flag == "u" else VoteValue.DOWN
        return ParsedCallback(
            kind="vote",
            category=_CODE_TO_CAT[cat_code],
            index=index,
            slide_id=slide_id,
            vote_value=vote_value,
        )

    return None


def build_carousel_keyboard(page: CarouselPage) -> InlineKeyboardMarkup:
    """Build the multi-row InlineKeyboard for a carousel page."""
    slide = page.slide
    slide_id = slide.id if slide.id is not None else 0

    nav_row = [
        InlineKeyboardButton("◀️", callback_data=encode_nav(page.category, page.index - 1)),
        InlineKeyboardButton(f"{page.index + 1}/{page.total}", callback_data=CALLBACK_NOOP),
        InlineKeyboardButton("▶️", callback_data=encode_nav(page.category, page.index + 1)),
    ]

    vote_row = [
        InlineKeyboardButton(
            f"👍 {slide.likes}",
            callback_data=encode_vote(slide_id, VoteValue.UP, page.category, page.index),
        ),
        InlineKeyboardButton(
            f"👎 {slide.dislikes}",
            callback_data=encode_vote(slide_id, VoteValue.DOWN, page.category, page.index),
        ),
    ]

    rows: list[list[InlineKeyboardButton]] = [nav_row, vote_row]

    if slide.action_url:
        label = slide.action_label or "En savoir plus 🔗"
        rows.append([InlineKeyboardButton(label, url=slide.action_url)])

    # Streamlined category switcher matching /studio (Actus & Attentes 2027)
    cat_labels: dict[Category, str] = {
        Category.ACTUS: f"{Category.ACTUS.emoji} {Category.ACTUS.label}",
        Category.TOP_MOIS: "🔥 Attentes 2027",
    }
    active_cats = (Category.ACTUS, Category.TOP_MOIS)
    cat_row = [
        InlineKeyboardButton(
            f"{'• ' if page.category is cat else ''}{cat_labels[cat]}",
            callback_data=encode_category(cat),
        )
        for cat in active_cats
    ]
    rows.append(cat_row)
    return InlineKeyboardMarkup(rows)


def format_slide_text(page: CarouselPage) -> str:
    """Render a slide page as safe HTML text for Telegram."""
    slide = page.slide
    header = f"{slide.category.emoji} <b>{html.escape(slide.category.label)}</b>"
    title = f"<b>{html.escape(slide.title)}</b>"
    body = html.escape(slide.description)
    footer = f"<i>Slide {page.index + 1}/{page.total}</i>"
    return f"{header}\n\n{title}\n{body}\n\n{footer}"
