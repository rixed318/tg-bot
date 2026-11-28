from pathlib import Path

from tg_bot.queue_db import (
    clear_pending_media_action,
    get_pending_media_action,
    save_pending_media_action,
)
from tg_bot.sticker_flow import (
    format_time_range,
    is_sticker_request,
    parse_time_range,
    validate_time_range,
)


def test_detects_sticker_request_and_common_ranges() -> None:
    assert is_sticker_request("Сделай из этого видео стикер")
    assert is_sticker_request("создай эмодзи")
    assert not is_sticker_request("просто посмотри видео")
    assert parse_time_range("с 5 по 8 секунду") == (5.0, 8.0)
    assert parse_time_range("00:05–00:08") == (5.0, 8.0)
    assert parse_time_range("1:02-1:04.5") is None
    assert format_time_range((5.0, 7.75)) == "5-7.75"


def test_validates_video_sticker_range() -> None:
    assert validate_time_range((5, 8), media_duration=14) is None
    assert "не длиннее 3" in (validate_time_range((5, 9), media_duration=14) or "")
    assert "длится 14" in (validate_time_range((13, 15), media_duration=14) or "")
    assert "позже начала" in (validate_time_range((8, 5), media_duration=14) or "")


def test_pending_media_action_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "queue.db"
    save_pending_media_action(
        chat_id=-100,
        sender_id=42,
        source_message_id=777,
        thread_id=3,
        file_id="telegram-file",
        media_kind="sticker",
        duration=14,
        path=database,
    )
    pending = get_pending_media_action(-100, 42, path=database)
    assert pending is not None
    assert pending["source_message_id"] == 777
    assert pending["duration"] == 14
    clear_pending_media_action(-100, 42, path=database)
    assert get_pending_media_action(-100, 42, path=database) is None
