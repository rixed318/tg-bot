"""Live pinned status board for active background and foreground bot jobs."""

from __future__ import annotations

from dataclasses import dataclass
import html as html_lib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from tg_bot.config import CACHE_DIR
from tg_bot.telegram_api import (
    delete_message,
    edit_message_text,
    pin_message,
    unpin_message,
)


@dataclass
class _ChatBoard:
    message_id: int | None = None
    is_pinned: bool = False
    jobs: dict[str, tuple[str, str]] | None = None
    last_edit_at: float = 0.0
    last_rendered: str = ""

    def __post_init__(self) -> None:
        if self.jobs is None:
            self.jobs = {}


class StatusBoardManager:
    """Maintains one silently pinned status message per active chat and cleans it up when idle."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boards: dict[int, _ChatBoard] = {}

    def _state_file(self, chat_id: int) -> Path:
        root = CACHE_DIR / "status-board"
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        return root / f"{chat_id}.json"

    def _save_msg_id(self, chat_id: int, message_id: int | None) -> None:
        path = self._state_file(chat_id)
        if message_id is None:
            path.unlink(missing_ok=True)
            return
        path.write_text(json.dumps({"message_id": message_id}), encoding="utf-8")

    def cleanup_stale(self, token: str, chat_id: int) -> None:
        path = self._state_file(chat_id)
        if path.is_file():
            try:
                mid = int(json.loads(path.read_text(encoding="utf-8")).get("message_id") or 0)
            except Exception:
                mid = 0
            if mid > 0:
                unpin_message(token, chat_id, mid)
                delete_message(token, chat_id, mid)
            path.unlink(missing_ok=True)
        if chat_id < 0:
            self._run_pin_cleanup(chat_id, cleanup_stale_boards=True)

    def _render(self, board: _ChatBoard) -> str:
        lines = ["🤖 <b>Тау бао сейчас работает:</b>"]
        for job_id, (title, detail) in (board.jobs or {}).items():
            safe_title = html_lib.escape(title)
            safe_detail = html_lib.escape(detail)
            lines.append(f"• <b>#{html_lib.escape(job_id)}</b> {safe_title} — {safe_detail}")
        return "\n".join(lines)

    def start_job(
        self,
        token: str,
        task: dict[str, Any],
        job_id: str,
        title: str,
        detail: str,
        send_html_fn: Any,
    ) -> None:
        chat_id = int(task["chat_id"])
        with self._lock:
            board = self._boards.setdefault(chat_id, _ChatBoard())
            assert board.jobs is not None
            board.jobs[job_id] = (title, detail)
            rendered = self._render(board)
            if board.message_id is None:
                try:
                    mid = send_html_fn(token, task, rendered, None)
                    board.message_id = mid
                    board.last_rendered = rendered
                    board.last_edit_at = time.monotonic()
                    self._save_msg_id(chat_id, mid)
                except Exception:
                    board.message_id = None
            elif rendered != board.last_rendered:
                if edit_message_text(token, chat_id, board.message_id, rendered):
                    board.last_rendered = rendered
                    board.last_edit_at = time.monotonic()
            if (
                board.message_id is not None
                and chat_id < 0
                and len(board.jobs) >= 2
                and not board.is_pinned
            ):
                if pin_message(token, chat_id, board.message_id):
                    board.is_pinned = True
                    threading.Thread(
                        target=self._delete_pin_service_async,
                        args=(chat_id, board.message_id, True),
                        daemon=True,
                    ).start()

    @staticmethod
    def _run_pin_cleanup(
        chat_id: int,
        *,
        keep_id: int = 0,
        cleanup_stale_boards: bool = False,
    ) -> None:
        userbot_py = Path.home() / ".local" / "share" / "rixed-joke-userbot" / "venv" / "bin" / "python"
        transport = Path(__file__).resolve().with_name("premium_transport.py")
        py_bin = str(userbot_py) if userbot_py.is_file() else sys.executable
        cmd = [
            py_bin,
            str(transport),
            "--chat-id",
            str(chat_id),
            "--require-user",
            "--delete-pin-service",
        ]
        if cleanup_stale_boards:
            cmd.append("--cleanup-stale-boards")
            if keep_id > 0:
                cmd.extend(["--keep-id", str(keep_id)])
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        try:
            subprocess.run(cmd, capture_output=True, timeout=20, env=env)
        except Exception:
            pass

    @classmethod
    def _delete_pin_service_async(
        cls,
        chat_id: int,
        keep_id: int = 0,
        cleanup_stale_boards: bool = False,
    ) -> None:
        time.sleep(0.7)
        cls._run_pin_cleanup(
            chat_id,
            keep_id=keep_id,
            cleanup_stale_boards=cleanup_stale_boards,
        )
        time.sleep(2.2)
        cls._run_pin_cleanup(
            chat_id,
            keep_id=keep_id,
            cleanup_stale_boards=cleanup_stale_boards,
        )

    def update_job(
        self,
        token: str,
        chat_id: int,
        job_id: str,
        detail: str,
        *,
        force: bool = False,
    ) -> None:
        with self._lock:
            board = self._boards.get(chat_id)
            if board is None or not board.jobs or job_id not in board.jobs:
                return
            title, _ = board.jobs[job_id]
            board.jobs[job_id] = (title, detail)
            if board.message_id is None:
                return
            now = time.monotonic()
            if not force and now - board.last_edit_at < 2.5:
                return
            rendered = self._render(board)
            if rendered != board.last_rendered:
                if edit_message_text(token, chat_id, board.message_id, rendered):
                    board.last_rendered = rendered
                    board.last_edit_at = now

    def finish_job(self, token: str, chat_id: int, job_id: str) -> None:
        with self._lock:
            board = self._boards.get(chat_id)
            if board is None or not board.jobs:
                return
            board.jobs.pop(job_id, None)
            if not board.jobs:
                mid = board.message_id
                was_pinned = board.is_pinned
                board.message_id = None
                board.is_pinned = False
                board.last_rendered = ""
                self._save_msg_id(chat_id, None)
                if mid is not None:
                    if chat_id < 0 and was_pinned:
                        unpin_message(token, chat_id, mid)
                    delete_message(token, chat_id, mid)
                return
            if board.message_id is not None:
                rendered = self._render(board)
                if rendered != board.last_rendered:
                    if edit_message_text(token, chat_id, board.message_id, rendered):
                        board.last_rendered = rendered
                        board.last_edit_at = time.monotonic()


STATUS_BOARD = StatusBoardManager()
