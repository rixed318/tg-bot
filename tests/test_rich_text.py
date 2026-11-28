from tg_bot.rich_text import split_telegram_html


def _visible(chunk: str) -> str:
    import html
    import re

    return html.unescape(re.sub(r"<[^>]+>", "", chunk))


def test_short_html_stays_in_one_chunk() -> None:
    source = "<b>Привет</b> <i>мир</i>"
    assert split_telegram_html(source) == [source]


def test_long_html_is_not_truncated_and_tags_stay_balanced() -> None:
    source = "<blockquote expandable><b>Раздел</b> " + ("длинный текст " * 900) + "</blockquote>"
    chunks = split_telegram_html(source, limit=500)
    assert len(chunks) > 2
    assert all(len(_visible(chunk)) <= 500 for chunk in chunks)
    assert all(chunk.startswith("<blockquote expandable>") for chunk in chunks)
    assert all(chunk.endswith("</blockquote>") for chunk in chunks)
    restored = "".join(_visible(chunk) for chunk in chunks)
    assert restored == _visible(source)


def test_splits_long_unbroken_word_and_preserves_entities() -> None:
    source = "<code>" + ("я" * 120) + " &lt;ok&gt;</code>"
    chunks = split_telegram_html(source, limit=50)
    assert len(chunks) == 3
    assert all(len(_visible(chunk)) <= 50 for chunk in chunks)
    assert "".join(_visible(chunk) for chunk in chunks) == _visible(source)
