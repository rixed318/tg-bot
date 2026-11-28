from __future__ import annotations

from pathlib import Path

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


def test_parse_image_search_directive_clamps_count_and_defaults(tmp_path: Path) -> None:
    parsed = parse_agent_response("[[image-search:99 | рофельные мемы]]", tmp_path)
    assert parsed.text == "Принял, всё готово."
    assert parsed.image_search_query == "рофельные мемы"
    assert parsed.image_search_count == 10
    assert parsed.image_search_pinterest is False
