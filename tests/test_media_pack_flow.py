from pathlib import Path

from tg_bot.media_pack_flow import (
    assign_ranges_from_reply,
    format_range_request,
    is_pack_request,
    long_video_items,
    pack_kind_from_text,
)
from tg_bot.queue_db import (
    add_media_pack_item,
    create_media_pack_batch,
    get_media_pack_batch,
    set_media_pack_ranges,
)


def _items() -> list[dict]:
    return [
        {"id": 1, "ordinal": 1, "media_kind": "photo", "duration": 0, "selected_range": None},
        {"id": 2, "ordinal": 2, "media_kind": "video", "duration": 2.7, "selected_range": None},
        {"id": 3, "ordinal": 3, "media_kind": "video", "duration": 18, "selected_range": None},
        {"id": 4, "ordinal": 4, "media_kind": "photo", "duration": 0, "selected_range": None},
        {"id": 5, "ordinal": 5, "media_kind": "video", "duration": 21, "selected_range": None},
    ]


def test_pack_prompt_lists_only_long_videos_with_original_ordinals() -> None:
    assert is_pack_request("создай стикерпак")
    assert is_pack_request("Сделай эмодзи пак")
    assert is_pack_request("сделай эмоджи пак")
    assert pack_kind_from_text("сделай стикерпак и эмоджи пак") == "both"
    items = _items()
    assert [item["ordinal"] for item in long_video_items(items)] == [3, 5]
    prompt = format_range_request(items)
    assert "Собрала 5 файлов" in prompt
    assert "Видео №3" in prompt and "18 сек." in prompt
    assert "Видео №5" in prompt and "21 сек." in prompt
    assert "Видео №2" not in prompt


def test_ranges_are_assigned_line_by_line_or_automatically() -> None:
    long_items = long_video_items(_items())
    assigned, error = assign_ranges_from_reply("1–4\n10–13", long_items)
    assert error is None
    assert assigned == {3: "1-4", 5: "10-13"}

    automatic, error = assign_ranges_from_reply(
        "любой диапазон на твоё усмотрение", long_items
    )
    assert error is None
    assert automatic is not None and set(automatic) == {3, 5}

    assigned, error = assign_ranges_from_reply("1–4", long_items)
    assert assigned is None and "Нужно 2" in (error or "")


def test_media_pack_database_preserves_all_items_and_ranges(tmp_path: Path) -> None:
    database = tmp_path / "queue.db"
    batch_id = create_media_pack_batch(
        chat_id=-100,
        sender_id=42,
        thread_id=None,
        title="Тест",
        pack_kind="sticker",
        path=database,
    )
    for ordinal in range(1, 101):
        added, actual = add_media_pack_item(
            batch_id=batch_id,
            source_message_id=1000 + ordinal,
            file_id=f"file-{ordinal}",
            media_kind="video" if ordinal in (23, 43) else "photo",
            duration=18 if ordinal == 23 else 21 if ordinal == 43 else 0,
            path=database,
        )
        assert added and actual == ordinal
    added, actual = add_media_pack_item(
        batch_id=batch_id,
        source_message_id=9999,
        file_id="overflow",
        media_kind="photo",
        duration=0,
        path=database,
    )
    assert not added and actual == 101

    batch = get_media_pack_batch(batch_id, path=database)
    assert batch is not None and len(batch["items"]) == 100
    long_items = long_video_items(batch["items"])
    assert [item["ordinal"] for item in long_items] == [23, 43]
    ranges, error = assign_ranges_from_reply("2-5\n7-10", long_items)
    assert error is None and ranges is not None
    set_media_pack_ranges(batch_id, ranges, path=database)
    updated = get_media_pack_batch(batch_id, path=database)
    assert updated is not None
    chosen = {item["ordinal"]: item["selected_range"] for item in updated["items"] if item["selected_range"]}
    assert chosen == {23: "2-5", 43: "7-10"}
