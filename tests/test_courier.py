from __future__ import annotations

from pathlib import Path

import pytest

from tg_bot.courier import (
    BOT_PART_LIMIT,
    OWNER_PREMIUM_PART_LIMIT,
    apply_sender_policy,
    delivery_note,
    max_filesize_arg,
    parse_courier_request,
    part_limit_bytes,
    request_from_messages,
    segment_seconds,
    split_file,
    target_chat_id,
)


def test_download_to_current_chat_stays_on_the_bot() -> None:
    request = parse_courier_request("скачай видео https://youtu.be/abcdefghijk")
    assert request is not None
    assert request.url == "https://youtu.be/abcdefghijk"
    assert request.destination == "here"
    assert request.as_owner is False


def test_owner_delivery_to_group_and_user() -> None:
    group = parse_courier_request(
        "скачай из https://www.youtube.com/watch?v=abcdefghijk и отправь от моего имени в группу"
    )
    assert group is not None
    assert group.destination == "group"
    assert group.as_owner is True

    person = parse_courier_request(
        "скачай https://youtu.be/abcdefghijk и отправь от моего имени в личку @friend_name"
    )
    assert person is not None
    assert person.destination == "user"
    assert person.user_ref == "@friend_name"
    assert person.as_owner is True

    by_id = parse_courier_request(
        "скачай https://rutube.ru/video/abc и кинь в лс id 123456789"
    )
    assert by_id is not None
    assert by_id.destination == "user"
    assert by_id.user_ref == "123456789"
    assert by_id.as_owner is False


def test_bare_link_and_foreign_link_do_not_start_a_download() -> None:
    assert parse_courier_request("смотри https://youtu.be/abcdefghijk") is None
    request = request_from_messages(
        {"sender_id": 7, "text": "ахах"},
        [
            {"sender_id": 8, "text": "скачай https://youtu.be/abcdefghijk"},
            {"sender_id": 7, "text": "ахах"},
        ],
    )
    assert request is None


def test_link_can_follow_the_download_ask_from_the_same_sender() -> None:
    request = request_from_messages(
        {"sender_id": 7, "text": "https://youtu.be/abcdefghijk"},
        [
            {"sender_id": 7, "text": "скачай видео и отправь в группу"},
            {"sender_id": 7, "text": "https://youtu.be/abcdefghijk"},
        ],
    )
    assert request is not None
    assert request.destination == "group"
    assert request.as_owner is False


def test_only_the_owner_can_send_as_himself_or_into_a_private_chat() -> None:
    request = parse_courier_request(
        "скачай https://youtu.be/abcdefghijk и отправь от моего имени в личку @friend_name"
    )
    assert request is not None
    denied, note = apply_sender_policy(request, sender_id=5, owner_id=7)
    assert denied.as_owner is False
    assert denied.destination == "here"
    assert note is not None

    allowed, allowed_note = apply_sender_policy(request, sender_id=7, owner_id=7)
    assert allowed.as_owner is True
    assert allowed.destination == "user"
    assert allowed.user_ref == "@friend_name"
    assert allowed_note is None


def test_part_limit_is_four_gigabytes_only_for_owner_premium() -> None:
    assert part_limit_bytes(as_owner=False, owner_premium=True) == BOT_PART_LIMIT
    assert part_limit_bytes(as_owner=True, owner_premium=False) == BOT_PART_LIMIT
    assert part_limit_bytes(as_owner=True, owner_premium=True) == OWNER_PREMIUM_PART_LIMIT


def test_split_file_keeps_bytes_and_order(tmp_path: Path) -> None:
    source = tmp_path / "video.mp4"
    source.write_bytes(b"abcdefghijklmnopqrstuvwxyz")
    parts = split_file(source, tmp_path / "parts", 8 * 1024 * 1024)
    assert parts == (source,)

    small_limit = 10 * 1024 * 1024
    # Force several parts by passing a limit above the function's 1 MiB floor via a stub.
    source.write_bytes(b"a" * 30)
    from tg_bot import courier

    original = courier.MIB
    courier.MIB = 10
    try:
        parts = split_file(source, tmp_path / "bytes", 10)
    finally:
        courier.MIB = original
    assert [part.read_bytes() for part in parts] == [b"a" * 10, b"a" * 10, b"a" * 10]
    assert small_limit > 0


def test_segment_length_fits_a_ten_gigabyte_video_under_the_bot_limit() -> None:
    seconds = segment_seconds(10 * 1024**3, 1000, BOT_PART_LIMIT)
    assert 1 <= seconds < 1000
    assert seconds * (10 * 1024**3 / 1000) <= BOT_PART_LIMIT


def test_delivery_note_mentions_four_gigabytes_only_for_split_bot_uploads() -> None:
    single = delivery_note(
        file_size=20 * 1024 * 1024,
        part_count=1,
        part_limit=BOT_PART_LIMIT,
        owner_used=False,
        destination="here",
        playable=True,
    )
    assert "4 ГБ" not in single
    assert "от бота" in single

    split = delivery_note(
        file_size=10 * 1024**3,
        part_count=6,
        part_limit=BOT_PART_LIMIT,
        owner_used=False,
        destination="group",
        playable=True,
    )
    assert "4 ГБ" in split
    assert "от бота" in split


def test_download_budget_keeps_two_gigabytes_free() -> None:
    assert max_filesize_arg(20 * 1024**3) == "16G"
    assert max_filesize_arg(6 * 1024**3) == "4G"
    with pytest.raises(RuntimeError):
        max_filesize_arg(2 * 1024**3)


def test_group_target_uses_the_configured_chat() -> None:
    request = parse_courier_request("скачай https://youtu.be/abcdefghijk и отправь в группу")
    assert request is not None
    assert target_chat_id(request, {"chat_id": 5, "configured_group_id": -1003800116774}, None) == (
        -1003800116774
    )


def test_request_from_messages_does_not_steal_old_url_for_meme_photo_request() -> None:
    task = {"sender_id": 10, "text": "Сам из интернета скачай мемные фото и выполни требование"}
    unanswered = [
        {"sender_id": 10, "text": "Скачай https://www.youtube.com/watch?v=59i2rvz1P4E"},
    ]
    assert request_from_messages(task, unanswered) is None
