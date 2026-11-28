"""Download a public link and deliver it as the bot, or as the owner when asked.

Telegram lets a bot send about 1.9 GB per file. A 4 GB part exists only for a
Premium user account, so that size is used only after an explicit
"от моего имени" from the owner.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from tg_bot.config import FFMPEG_BIN, FFPROBE_BIN


MIB = 1024 * 1024
GIB = 1024 ** 3
BOT_PART_LIMIT = 1900 * MIB
OWNER_REGULAR_PART_LIMIT = 1900 * MIB
OWNER_PREMIUM_PART_LIMIT = 3900 * MIB
DOWNLOAD_BUDGET_CAP = 16 * GIB
DEFAULT_GROUP_ID = -1003800116774

_URL_RE = re.compile(r"https?://[^\s<>\[\]()\"']+", re.IGNORECASE)
_DOWNLOAD_VERB_RE = re.compile(
    r"(?:скач(?:ай|ать|айте|ал|ала|али|аем)|загруз(?:и|ить|ите)|download|качни)",
    re.IGNORECASE,
)
_SEND_VERB_RE = re.compile(
    r"(?:отправ(?:ь|ить|ьте|ил)|скин(?:ь|ьте)|кинь|кидай|пришл(?:и|ите)|send)",
    re.IGNORECASE,
)
_AS_OWNER_RE = re.compile(
    r"(?:от\s+моего\s+имени|от\s+меня\b|моим\s+аккаунтом|от\s+моего\s+аккаунта|as\s+me)",
    re.IGNORECASE,
)
_TO_GROUP_RE = re.compile(r"(?:в\s+групп\w*|в\s+блендер|в\s+общий\s+чат)", re.IGNORECASE)
_TO_DM_RE = re.compile(
    r"(?:в\s+личк\w*|в\s+лс\b|в\s+директ\w*|в\s+личн\w+)",
    re.IGNORECASE,
)
_DM_TARGET_RE = re.compile(
    r"(?:личк\w*|лс\b|директ\w*|человеку|юзеру|пользователю)\s+"
    r"(@[A-Za-z][A-Za-z0-9_]{3,31}|\d{5,12})",
    re.IGNORECASE,
)
_USERNAME_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
_USER_ID_RE = re.compile(
    r"(?:^|[\s,:(])(?:id|айди|ид)\s*[:=]?\s*(\d{5,12})(?!\d)",
    re.IGNORECASE,
)
_MEDIA_HOSTS = (
    "youtu.be",
    "youtube.com",
    "youtube",
    "tiktok.com",
    "instagram.com",
    "vk.com",
    "vk.ru",
    "vkvideo",
    "rutube",
    "vimeo.com",
    "twitter.com",
    "x.com",
    "pinterest.",
    "coub.com",
    "streamable",
    "dailymotion",
)
_ATTACHMENT_NOTE_RE = re.compile(r"\[К сообщению прикреплено:[^\]]+\]")


@dataclass(frozen=True)
class CourierRequest:
    url: str
    destination: str  # here | group | user
    user_ref: str | None = None
    as_owner: bool = False


def clean_url(raw: str) -> str:
    return raw.rstrip(".,;:!?»\"'")


def _media_host(url: str) -> bool:
    host = url.lower()
    return any(marker in host for marker in _MEDIA_HOSTS)


def parse_courier_request(text: str) -> CourierRequest | None:
    """Return a delivery plan when the text asks to fetch a public link."""
    if not text or text.lstrip().startswith("__"):
        return None
    cleaned = _ATTACHMENT_NOTE_RE.sub(" ", text)
    urls = [clean_url(match.group(0))[:2048] for match in _URL_RE.finditer(cleaned)]
    urls = [url for url in urls if url.startswith("http")]
    if not urls:
        return None
    has_download = _DOWNLOAD_VERB_RE.search(cleaned) is not None
    has_send = _SEND_VERB_RE.search(cleaned) is not None
    if not has_download and not (has_send and _media_host(urls[0])):
        return None

    user_ref: str | None = None
    target = _DM_TARGET_RE.search(cleaned)
    if target:
        user_ref = target.group(1)
    elif _TO_DM_RE.search(cleaned):
        username = _USERNAME_RE.search(cleaned)
        user_id = _USER_ID_RE.search(cleaned)
        if username:
            user_ref = f"@{username.group(1)}"
        elif user_id:
            user_ref = user_id.group(1)

    if user_ref:
        destination = "user"
    elif _TO_GROUP_RE.search(cleaned):
        destination = "group"
    else:
        destination = "here"
    return CourierRequest(
        url=urls[0],
        destination=destination,
        user_ref=user_ref,
        as_owner=_AS_OWNER_RE.search(cleaned) is not None,
    )


_IMAGE_OR_PACK_RE = re.compile(
    r"\b(?:фот(?:о|ки|ок|очек)|картин(?:ку|ки|ок)|мем(?:ы|ов|ные|ных)?|стикер\w*|эмод[зж]и\w*)\b",
    re.IGNORECASE,
)


def request_from_messages(
    task: dict[str, Any], unanswered: list[dict[str, Any]]
) -> CourierRequest | None:
    """Use the sender's latest lines. An older link from somebody else does not count."""
    primary = str(task.get("text") or "")
    if primary.lstrip().startswith("__"):
        return None
    sender = task.get("sender_id")
    lines: list[str] = []
    for item in unanswered:
        item_sender = item.get("sender_id")
        if sender is not None and item_sender not in (None, sender):
            continue
        lines.append(str(item.get("text") or ""))
    if primary and (not lines or lines[-1] != primary):
        lines.append(primary)
    window = lines[-4:]
    if not window:
        return None
    newest = window[-1]
    newest_has_url = _URL_RE.search(newest) is not None
    if not newest_has_url and _IMAGE_OR_PACK_RE.search(newest):
        return None
    request = parse_courier_request("\n".join(window))
    if request is None:
        return None
    newest_has_verb = (
        _DOWNLOAD_VERB_RE.search(newest) is not None or _SEND_VERB_RE.search(newest) is not None
    )
    if not newest_has_url and not newest_has_verb:
        return None
    return request


def apply_sender_policy(
    request: CourierRequest, *, sender_id: int, owner_id: int
) -> tuple[CourierRequest, str | None]:
    """Keep cross-account delivery and foreign DMs available to the owner."""
    allowed = owner_id > 0 and sender_id == owner_id
    note: str | None = None
    as_owner = request.as_owner
    destination = request.destination
    user_ref = request.user_ref
    if as_owner and not allowed:
        as_owner = False
        note = "От твоего имени отправляет только владелец. Этот файл уйдёт от бота."
    if destination == "user" and not allowed:
        destination = "here"
        user_ref = None
        extra = "В чужую личку отправляю только по просьбе владельца. Файл уйдёт в этот чат."
        note = f"{note} {extra}".strip() if note else extra
    return (
        replace(request, destination=destination, user_ref=user_ref, as_owner=as_owner),
        note,
    )


def part_limit_bytes(*, as_owner: bool, owner_premium: bool) -> int:
    if as_owner and owner_premium:
        return OWNER_PREMIUM_PART_LIMIT
    if as_owner:
        return OWNER_REGULAR_PART_LIMIT
    return BOT_PART_LIMIT


def max_filesize_arg(free_bytes: int) -> str:
    budget = free_bytes - 2 * GIB
    if budget < GIB:
        raise RuntimeError("На диске меньше 3 ГБ свободного места, большой файл не качаю.")
    gib = min(DOWNLOAD_BUDGET_CAP // GIB, budget // GIB)
    return f"{int(gib)}G"


def human_size(size: int) -> str:
    if size >= GIB:
        value = size / GIB
        return f"{value:.1f} ГБ"
    return f"{max(1, round(size / MIB))} МБ"


def delivery_note(
    *,
    file_size: int,
    part_count: int,
    part_limit: int,
    owner_used: bool,
    destination: str,
    playable: bool,
    extra: str | None = None,
) -> str:
    where = {"here": "в этот чат", "group": "в группу", "user": "в личку"}[destination]
    sender = "от твоего имени" if owner_used else "от бота"
    if part_count == 1:
        text = f"Скачал и отправил {where} {sender}."
    else:
        kind = "отдельными роликами" if playable else "частями одного файла"
        text = (
            f"Файл {human_size(file_size)} отправил {where} {sender}, "
            f"{part_count} {kind}, каждая до {human_size(part_limit)}."
        )
        if not playable:
            text += " Склей части по номерам."
    if not owner_used and part_count > 1:
        text += " Части по 4 ГБ уходят с твоего Premium, когда просишь «от моего имени»."
    if extra:
        text = f"{text} {extra}".strip()
    return text


def target_chat_id(request: CourierRequest, task: dict[str, Any], resolved_user_id: int | None) -> int:
    if request.destination == "user":
        if resolved_user_id is None or resolved_user_id == 0:
            raise RuntimeError("Не вижу получателя. Напиши @username или числовой id.")
        return resolved_user_id
    if request.destination == "group":
        configured = int(task.get("configured_group_id") or DEFAULT_GROUP_ID)
        if configured >= 0:
            raise RuntimeError("Группа для отправки не настроена.")
        return configured
    return int(task["chat_id"])


def split_file(path: Path, dest_dir: Path, part_bytes: int) -> tuple[Path, ...]:
    """Cut a file into ordered byte parts that fit one Telegram upload."""
    if part_bytes < MIB:
        raise ValueError("part size is too small")
    if path.stat().st_size <= part_bytes:
        return (path,)
    dest_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    with path.open("rb") as source:
        index = 1
        while index <= 64:
            part_path = dest_dir / f"{path.name}.part{index:02d}"
            written = 0
            with part_path.open("wb") as output:
                while written < part_bytes:
                    block = source.read(min(MIB, part_bytes - written))
                    if not block:
                        break
                    output.write(block)
                    written += len(block)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            index += 1
        else:
            raise RuntimeError("Файл больше 64 частей, остановился.")
    if not parts:
        raise RuntimeError("Нарезка не создала ни одной части.")
    return tuple(parts)


def segment_seconds(file_size: int, duration_seconds: float, part_limit: int) -> int:
    """Choose a stream-copy segment length that should stay under part_limit."""
    if duration_seconds <= 0 or file_size <= part_limit:
        return 0
    rate = file_size / duration_seconds
    if rate <= 0:
        return 0
    return max(1, int((part_limit * 0.85) / rate))


def probe_duration_seconds(path: Path) -> float:
    result = subprocess.run(
        [
            FFPROBE_BIN,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return float(result.stdout.strip() or "0")


def split_video_playable(path: Path, dest_dir: Path, part_limit: int) -> tuple[Path, ...]:
    """Split a video into playable MP4 pieces without re-encoding."""
    duration = probe_duration_seconds(path)
    seconds = segment_seconds(path.stat().st_size, duration, part_limit)
    if seconds <= 0:
        return (path,)
    dest_dir.mkdir(parents=True, exist_ok=True)
    pattern = dest_dir / "play-%02d.mp4"
    subprocess.run(
        [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(path),
            "-c",
            "copy",
            "-map",
            "0",
            "-f",
            "segment",
            "-segment_time",
            str(seconds),
            "-reset_timestamps",
            "1",
            str(pattern),
        ],
        check=True,
        capture_output=True,
        timeout=3600,
    )
    parts = tuple(sorted(dest_dir.glob("play-*.mp4")))
    if not parts or any(part.stat().st_size > part_limit for part in parts):
        for part in parts:
            part.unlink(missing_ok=True)
        raise RuntimeError("Видео не режется на играбельные части нужного размера.")
    return parts


def prepare_upload_parts(path: Path, dest_dir: Path, part_limit: int) -> tuple[tuple[Path, ...], bool]:
    """Return upload pieces and whether each piece is a playable video."""
    if path.stat().st_size <= part_limit:
        return (path,), path.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}
    if path.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}:
        try:
            parts = split_video_playable(path, dest_dir / "playable", part_limit)
        except Exception:
            parts = ()
        if parts and all(part.stat().st_size <= part_limit for part in parts):
            return parts, True
    return split_file(path, dest_dir / "bytes", part_limit), False


def configured_owner_id() -> int:
    import os

    from tg_bot.config import read_bot_env

    raw = os.environ.get("TG_BOT_OWNER_ID", "").strip() or read_bot_env().get(
        "TG_BOT_OWNER_ID", ""
    ).strip()
    return int(raw) if raw.isdigit() else 0


def _extract_custom_caption_fallback(text: str) -> str | None:
    """Deterministically extract an explicit caption like 'с текстом: ...' when LLM fails or omits it."""
    if not text:
        return None
    patterns = (
        r"(?:с\s+(?:текстом|подписью|сообщением|комментарием|комментом)|подпиши(?:\s+как)?)\s*[:\-–—]?\s*(.+)",
        r"(?:напиши\s+(?:ему|ей|им|туда|в\s+личку)?)\s*[:\-–—]\s*(.+)",
    )
    for pat in patterns:
        match = re.search(pat, text, re.IGNORECASE | re.DOTALL)
        if not match:
            continue
        raw = match.group(1).strip()
        raw = re.split(r"https?://\S+", raw, maxsplit=1)[0].strip()
        raw = raw.strip(" \t\r\n\"'«»“”")
        if raw:
            return raw[:1024]
    return None


def classify_courier_send_options(text: str) -> tuple[bool, str | None]:
    """Ask the fast LLM if the user asked for document mode and/or an exact custom caption."""
    if not text or not text.strip():
        return False, None
    fallback_caption = _extract_custom_caption_fallback(text)
    fallback_doc = bool(
        re.search(r"\b(?:документом|файлом|без\s+сжатия)\b", text, re.IGNORECASE)
    )
    try:
        from tg_bot.config import TRIGGER_MODEL
        from tg_bot.llm_client import run_llm_prompt

        prompt = (
            "Пользователь просит скачать или отправить видео/файл.\n"
            "1. as_document: true только если пользователь явно просит отправить именно ДОКУМЕНТОМ / ФАЙЛОМ / БЕЗ СЖАТИЯ. "
            "По умолчанию всегда false (видео).\n"
            "2. caption: точный текст подписи к видео, ТОЛЬКО если пользователь явно просит добавить конкретный текст/подпись "
            "к отправляемому видео (например: 'с текстом ...', 'напиши ему ...', 'подпиши ...'). "
            "Если не просит — null.\n"
            'Верни ТОЛЬКО JSON: {"as_document": false, "caption": null}.\n\n'
            f"Сообщение: {text[:600]}"
        )
        raw = run_llm_prompt(
            prompt,
            work_dir=Path.cwd(),
            model_id=TRIGGER_MODEL,
            timeout_seconds=15,
        )
        import json

        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return fallback_doc, fallback_caption
        data = json.loads(match.group(0))
        as_doc = bool(data.get("as_document")) or fallback_doc
        raw_cap = data.get("caption")
        caption = str(raw_cap).strip()[:1024] if raw_cap else fallback_caption
        return as_doc, (caption or None)
    except Exception:
        return fallback_doc, fallback_caption


def classify_courier_send_as_document(text: str) -> bool:
    """Backward-compatible wrapper returning only as_document."""
    as_doc, _ = classify_courier_send_options(text)
    return as_doc


def job_directory(root: Path, task_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)[:80] or "job"
    path = root / "courier-jobs" / safe
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    return path


def remove_job(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
