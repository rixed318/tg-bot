"""Confirmation flow and live progress bar for bulk image search/delivery."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import time
from typing import Any

from tg_bot.config import CACHE_DIR
from tg_bot.media_tools import search_and_download_images
from tg_bot.telegram_api import delete_message, edit_message_text, send_photo_album

CONFIRM_THRESHOLD = 100
PENDING_TTL_SECONDS = 15 * 60

_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:да+|ага|угу|конечно|давай|погнали|го|ок(?:ей)?|yes|yep|yeah|"
    r"точно|реально|делай|грузи|отправляй|подтверждаю|шл[ию]|кидай)\b",
    re.IGNORECASE,
)
_NEGATIVE_RE = re.compile(
    r"\b(?:нет|неа|не\s+надо|отмена|отбой|стоп|хватит|cancel|no)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PendingImageSearch:
    chat_id: int
    sender_id: int
    query: str
    count: int
    pinterest_only: bool
    question_message_id: int
    created_at: float
    also_make_sticker: bool = False
    also_make_emoji: bool = False
    pack_title: str | None = None
    send_to_chat: bool = True


def _pending_file(chat_id: int, sender_id: int) -> Path:
    root = CACHE_DIR / "pending-image-search"
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return root / f"{chat_id}_{sender_id}.json"


def save_pending_image_search(item: PendingImageSearch) -> None:
    path = _pending_file(item.chat_id, item.sender_id)
    path.write_text(json.dumps(asdict(item), ensure_ascii=False), encoding="utf-8")


def load_pending_image_search(chat_id: int, sender_id: int) -> PendingImageSearch | None:
    path = _pending_file(chat_id, sender_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        item = PendingImageSearch(**data)
    except Exception:
        path.unlink(missing_ok=True)
        return None
    if time.time() - item.created_at > PENDING_TTL_SECONDS:
        path.unlink(missing_ok=True)
        return None
    return item


def clear_pending_image_search(chat_id: int, sender_id: int) -> None:
    _pending_file(chat_id, sender_id).unlink(missing_ok=True)


def is_affirmative_reply(text: str) -> bool:
    if is_negative_reply(text):
        return False
    return bool(_AFFIRMATIVE_RE.match(text or ""))


def is_negative_reply(text: str) -> bool:
    return bool(_NEGATIVE_RE.search(text or ""))


def render_image_progress(stage: str, done: int, total: int, *, html_mode: bool = True) -> str:
    safe_total = max(1, total)
    clamped_done = max(0, min(done, safe_total))
    pct = int(round((clamped_done / safe_total) * 100))
    filled = int(round((clamped_done / safe_total) * 10))
    bar = "█" * filled + "░" * (10 - filled)
    if html_mode:
        return f"{stage}\n<code>[{bar}] {pct}% ({clamped_done}/{safe_total})</code>"
    return f"{stage} [{bar}] {pct}% ({clamped_done}/{safe_total})"


def run_image_search_delivery(
    token: str,
    task: dict[str, Any],
    *,
    query: str,
    count: int,
    pinterest_only: bool,
    work_dir: Path,
    reply_to_message_id: int | None,
    send_html_fn: Any,
    board_callback: Any = None,
    send_to_chat: bool = True,
) -> tuple[Path, ...]:
    """Download up to `count` images with a live progress bar and optionally send in albums of 10."""
    chat_id = int(task["chat_id"])
    progress_msg_id: int | None = None
    last_edit = 0.0

    def _update_progress(stage: str, done: int, total: int, *, force: bool = False) -> None:
        nonlocal last_edit
        if board_callback is not None:
            board_callback(render_image_progress(stage, done, total, html_mode=False))
            return
        if progress_msg_id is None:
            return
        now = time.monotonic()
        if not force and now - last_edit < 2.0 and done < total:
            return
        last_edit = now
        edit_message_text(token, chat_id, progress_msg_id, render_image_progress(stage, done, total))

    try:
        if board_callback is not None:
            board_callback(render_image_progress("🔎 Ищу и скачиваю фото", 0, count, html_mode=False))
        else:
            progress_msg_id = send_html_fn(
                token,
                task,
                render_image_progress("🔎 Ищу и скачиваю фото...", 0, count),
                reply_to_message_id,
            )
        photos = search_and_download_images(
            query,
            work_dir,
            count=count,
            pinterest_only=pinterest_only,
            progress_callback=lambda d, t: _update_progress("🔎 Скачано фото", d, t),
        )
        if not photos:
            raise RuntimeError("Не нашёл подходящих картинок по этому запросу.")
        if send_to_chat:
            total = len(photos)
            _update_progress("📤 Отправляю альбомы", 0, total, force=True)
            for start in range(0, total, 10):
                batch = photos[start : start + 10]
                send_photo_album(
                    token,
                    task,
                    batch,
                    reply_to_message_id if start == 0 else None,
                )
                _update_progress("📤 Отправлено фото", min(total, start + len(batch)), total, force=True)
                if start + 10 < total:
                    time.sleep(3.0 if total > 20 else 1.0)
        return photos
    finally:
        if progress_msg_id:
            delete_message(token, chat_id, progress_msg_id)
