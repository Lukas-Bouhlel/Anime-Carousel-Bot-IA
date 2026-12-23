"""Unit tests for InlineKeyboard builders and callback_data codec."""

from __future__ import annotations

import pytest

from bot.models.slide import CarouselPage, Category, Slide, VoteValue
from bot.ui.keyboards import (
    CALLBACK_MAX_BYTES,
    build_carousel_keyboard,
    encode_category,
    encode_nav,
    encode_vote,
    format_slide_text,
    parse_callback,
)


def _sample_page() -> CarouselPage:
    slide = Slide(
        id=123456,
        category=Category.POWER_LEVEL,
        title="Naruto <Baryon>",
        description="Forme ultime & rare",
        action_url="https://example.com/anime",
        action_label="Voir",
        likes=7,
        dislikes=2,
    )
    return CarouselPage(slide=slide, index=1, total=5, category=Category.POWER_LEVEL)


def test_all_callback_data_under_64_bytes() -> None:
    page = _sample_page()
    markup = build_carousel_keyboard(page)

    callback_buttons = [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]
    assert callback_buttons
    for data in callback_buttons:
        assert len(data.encode("utf-8")) <= CALLBACK_MAX_BYTES
        assert parse_callback(data) is not None


def test_codec_roundtrip() -> None:
    nav = encode_nav(Category.TOP_MOIS, 4)
    parsed_nav = parse_callback(nav)
    assert parsed_nav is not None
    assert (parsed_nav.kind, parsed_nav.category, parsed_nav.index) == ("nav", Category.TOP_MOIS, 4)

    cat = encode_category(None)
    parsed_cat = parse_callback(cat)
    assert parsed_cat is not None
    assert (parsed_cat.kind, parsed_cat.category) == ("cat", None)

    vote = encode_vote(42, VoteValue.DOWN, Category.ANECDOTE, 3)
    parsed_vote = parse_callback(vote)
    assert parsed_vote is not None
    assert (
        parsed_vote.kind,
        parsed_vote.slide_id,
        parsed_vote.vote_value,
        parsed_vote.category,
        parsed_vote.index,
    ) == ("vote", 42, VoteValue.DOWN, Category.ANECDOTE, 3)


def test_format_slide_text_escapes_html() -> None:
    rendered = format_slide_text(_sample_page())
    assert "&lt;Baryon&gt;" in rendered
    assert "Forme ultime &amp; rare" in rendered
    assert "2/5" in rendered


def test_parse_invalid_callback_returns_none() -> None:
    assert parse_callback("invalid") is None
    assert parse_callback("c:nav:unknown:0") is None
    assert parse_callback("c:v:x:1:tm:0") is None
    with pytest.raises(ValueError, match="64 bytes"):
        encode_vote(10**60, VoteValue.UP, Category.TOP_MOIS, 0)
