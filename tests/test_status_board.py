from __future__ import annotations

from pathlib import Path

import tg_bot.status_board as sb


def test_status_board_pins_only_for_two_or_more_jobs_and_cleans_up(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sb, "CACHE_DIR", tmp_path)
    sent: list[str] = []
    edited: list[str] = []
    pinned: list[int] = []
    unpinned: list[int] = []
    deleted: list[int] = []

    monkeypatch.setattr(sb, "pin_message", lambda _t, _c, mid: pinned.append(mid) or True)
    monkeypatch.setattr(sb, "unpin_message", lambda _t, _c, mid: unpinned.append(mid) or True)
    monkeypatch.setattr(sb, "delete_message", lambda _t, _c, mid: deleted.append(mid) or True)
    monkeypatch.setattr(
        sb, "edit_message_text", lambda _t, _c, _m, text: edited.append(text) or True
    )

    def fake_send(_t, _task, text, _reply):
        sent.append(text)
        return 555

    board = sb.StatusBoardManager()
    task = {"chat_id": -1003800116774}
    board.start_job("tok", task, "272", "Скачивание видео", "старт", fake_send)
    assert len(sent) == 1
    assert pinned == []  # Only 1 job active: do not pin yet

    board.start_job("tok", task, "273", "Поиск фото", "старт", fake_send)
    assert pinned == [555]  # 2+ jobs active: pin silently

    board.update_job("tok", -1003800116774, "272", "загружаю 50%", force=True)
    assert any("50%" in item for item in edited)

    board.finish_job("tok", -1003800116774, "272")
    assert deleted == []  # Still 1 job active
    board.finish_job("tok", -1003800116774, "273")
    assert unpinned == [555]
    assert deleted == [555]


def test_status_board_cleanup_stale_triggers_group_board_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sb, "CACHE_DIR", tmp_path)
    calls: list[tuple[int, int, bool]] = []
    monkeypatch.setattr(
        sb.StatusBoardManager,
        "_run_pin_cleanup",
        staticmethod(
            lambda chat_id, keep_id=0, cleanup_stale_boards=False: calls.append(
                (chat_id, keep_id, cleanup_stale_boards)
            )
        ),
    )
    board = sb.StatusBoardManager()
    board.cleanup_stale("tok", -1003800116774)
    assert calls == [(-1003800116774, 0, True)]
