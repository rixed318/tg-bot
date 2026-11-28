from __future__ import annotations

from pathlib import Path
import time

from tg_bot.image_search_flow import (
    PendingImageSearch,
    clear_pending_image_search,
    is_affirmative_reply,
    is_negative_reply,
    load_pending_image_search,
    render_image_progress,
    save_pending_image_search,
)
from tg_bot.media_tools import parse_agent_response


def test_parse_image_search_directive_with_pinterest_and_count(tmp_path: Path) -> None:
    parsed = parse_agent_response(
        "Лови подборку!\n[[image-search:10 | pinterest | смешные коты]]",
        tmp_path,
    )
    assert parsed.text == "Лови подборку!"
    assert parsed.image_search_query == "смешные коты"
    assert parsed.image_search_count == 10
    assert parsed.image_search_pinterest is True


def test_parse_image_search_directive_allows_1000_and_clamps(tmp_path: Path) -> None:
    parsed_1000 = parse_agent_response("[[image-search:1000 | рофельные мемы]]", tmp_path)
    assert parsed_1000.text == "Принял, всё готово."
    assert parsed_1000.image_search_query == "рофельные мемы"
    assert parsed_1000.image_search_count == 1000
    assert parsed_1000.image_search_pinterest is False

    parsed_over = parse_agent_response("[[image-search:5000 | коты]]", tmp_path)
    assert parsed_over.image_search_count == 1000


def test_pending_image_search_roundtrip_and_replies(tmp_path: Path, monkeypatch) -> None:
    import tg_bot.image_search_flow as flow

    monkeypatch.setattr(flow, "CACHE_DIR", tmp_path)
    item = PendingImageSearch(
        chat_id=-1003800116774,
        sender_id=1028922964,
        query="смешные коты",
        count=1000,
        pinterest_only=True,
        question_message_id=999,
        created_at=time.time(),
    )
    save_pending_image_search(item)
    loaded = load_pending_image_search(-1003800116774, 1028922964)
    assert loaded == item
    clear_pending_image_search(-1003800116774, 1028922964)
    assert load_pending_image_search(-1003800116774, 1028922964) is None

    assert is_affirmative_reply("Да!") is True
    assert is_affirmative_reply("Да мэнчик") is True
    assert is_affirmative_reply("давай") is True
    assert is_affirmative_reply("да нет, отмена") is False
    assert is_negative_reply("нет") is True
    assert "40% (40/100)" in render_image_progress("🔎 Ищу...", 40, 100)
