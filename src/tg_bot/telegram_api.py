"""Telegram Bot HTTP API helpers (voice-first, zero text clutter)."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import requests

from tg_bot.config import (
    BOT_API_BASE,
    BOT_API_IS_LOCAL,
    MAX_MEDIA_BYTES,
    MAX_PHOTO_BYTES,
    AUDIO_SUFFIXES,
    MEDIA_SUFFIXES,
    VIDEO_SUFFIXES,
    REMOTE_SSH_HOST,
)
from tg_bot.delete_messages import record_bot_message


def _method_url(token: str, method: str) -> str:
    return f"{BOT_API_BASE}/bot{token}/{method}"


def _retry_after_seconds(payload: Any, default: int = 5) -> int:
    try:
        retry = int((payload or {}).get("parameters", {}).get("retry_after") or default)
    except Exception:
        retry = default
    return min(max(retry, 1) + 1, 65)


def _urlopen_with_429_retry(
    request: urllib.request.Request, *, timeout: int = 30, max_retries: int = 5
) -> dict[str, Any]:
    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt >= max_retries:
                raise
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except Exception:
                body = {}
            time.sleep(_retry_after_seconds(body))
    raise RuntimeError("Unreachable 429 retry loop")


def _requests_post_with_429_retry(
    url: str,
    make_kwargs: Any,
    *,
    timeout: tuple[int, int] = (30, 120),
    max_retries: int = 5,
) -> requests.Response:
    for attempt in range(max_retries + 1):
        kwargs, closables = make_kwargs()
        try:
            response = requests.post(url, timeout=timeout, **kwargs)
        finally:
            for fh in closables:
                try:
                    fh.close()
                except Exception:
                    pass
        if response.status_code == 429 and attempt < max_retries:
            try:
                body = response.json()
            except Exception:
                body = {}
            time.sleep(_retry_after_seconds(body))
            continue
        return response
    raise RuntimeError("Unreachable 429 retry loop")


def _file_url(token: str, file_path: str) -> str:
    return f"{BOT_API_BASE}/file/bot{token}/{file_path.lstrip('/')}"


def multipart_form_data(
    fields: dict[str, str], file_field: str, path: Path
) -> tuple[bytes, str]:
    """Encode multipart/form-data payload for Telegram media uploads."""
    boundary = f"tgbot-{secrets.token_hex(16)}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode(),
                b"\r\n",
            ]
        )
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    chunks.extend(
        [
            f"--{boundary}\r\n".encode(),
            (
                f'Content-Disposition: form-data; name="{file_field}"; '
                f'filename="{path.name}"\r\n'
            ).encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            path.read_bytes(),
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    return b"".join(chunks), boundary


def download_telegram_file(
    token: str, file_id: str, work_dir: Path, stem: str = "input"
) -> Path:
    """Download an incoming Telegram attachment up to configured size limits."""
    metadata_url = _method_url(token, "getFile") + "?" + urllib.parse.urlencode({"file_id": file_id})
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(metadata_url, timeout=30) as response:
                file_path = str(json.load(response)["result"]["file_path"])
            break
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2**attempt)
    else:
        assert last_error is not None
        raise last_error
    suffix = Path(file_path).suffix.lower()
    if suffix not in MEDIA_SUFFIXES:
        suffix = ".jpg"
    target = work_dir / f"{stem}{suffix}"
    limit = MAX_MEDIA_BYTES if suffix in (VIDEO_SUFFIXES | AUDIO_SUFFIXES) else MAX_PHOTO_BYTES
    if BOT_API_IS_LOCAL and Path(file_path).is_absolute():
        allowed_root = Path("/var/lib/telegram-bot-api")
        remote_path = Path(file_path)
        if allowed_root not in remote_path.parents:
            raise ValueError(f"Unexpected local Bot API file path: {remote_path}")
        subprocess.run(
            ["scp", "-q", f"{REMOTE_SSH_HOST}:{remote_path}", str(target)],
            check=True,
            timeout=600,
        )
        if target.stat().st_size > limit:
            target.unlink(missing_ok=True)
            raise ValueError(f"Telegram media exceeds {limit // (1024 * 1024)} MB")
        return target

    media_url = _file_url(token, file_path)
    for attempt in range(3):
        try:
            with requests.get(media_url, stream=True, timeout=(30, 300)) as response:
                response.raise_for_status()
                with target.open("wb") as output:
                    shutil.copyfileobj(response.raw, output, length=1024 * 1024)
            break
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2**attempt)
    else:
        assert last_error is not None
        raise last_error
    if target.stat().st_size > limit:
        target.unlink(missing_ok=True)
        raise ValueError(f"Telegram media exceeds {limit // (1024 * 1024)} MB")
    return target


def send_chat_action(token: str, task: dict[str, Any], action: str = "record_voice") -> None:
    """Send Telegram chat action (default: record_voice)."""
    params: dict[str, Any] = {"chat_id": task["chat_id"], "action": action}
    if task.get("thread_id"):
        params["message_thread_id"] = task["thread_id"]
    request = urllib.request.Request(
        _method_url(token, "sendChatAction"),
        data=urllib.parse.urlencode(params).encode(),
    )
    try:
        with urllib.request.urlopen(request, timeout=15):
            pass
    except Exception:
        pass


def send_rich_html(
    token: str,
    task: dict[str, Any],
    html_text: str,
    reply_to_message_id: int | None = None,
) -> int:
    """Send a Telegram Rich HTML message via Bot API sendMessage."""
    params: dict[str, Any] = {
        "chat_id": task["chat_id"],
        "text": html_text,
        "parse_mode": "HTML",
    }
    if reply_to_message_id is not None:
        params["reply_parameters"] = json.dumps(
            {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        )
    if task.get("thread_id"):
        params["message_thread_id"] = task["thread_id"]
    request = urllib.request.Request(
        _method_url(token, "sendMessage"),
        data=urllib.parse.urlencode(params).encode(),
    )
    payload = _urlopen_with_429_retry(request, timeout=30)
    if not payload.get("ok"):
        raise RuntimeError(str(payload))
    return int(payload["result"]["message_id"])


def _build_reply_fields(
    task: dict[str, Any], reply_to_message_id: int | None
) -> dict[str, str]:
    fields: dict[str, str] = {"chat_id": str(task["chat_id"])}
    if reply_to_message_id is not None:
        fields["reply_parameters"] = json.dumps(
            {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        )
    if task.get("thread_id"):
        fields["message_thread_id"] = str(task["thread_id"])
    return fields


def _send_multipart(
    token: str,
    method: str,
    file_field: str,
    path: Path,
    task: dict[str, Any],
    reply_to_message_id: int | None,
    *,
    extra_fields: dict[str, str] | None = None,
    timeout: int = 120,
) -> int:
    fields = _build_reply_fields(task, reply_to_message_id)
    if extra_fields:
        fields.update(extra_fields)
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    def _make_kwargs() -> tuple[dict[str, Any], list[Any]]:
        source = path.open("rb")
        return {"data": fields, "files": {file_field: (path.name, source, content_type)}}, [source]

    response = _requests_post_with_429_retry(
        _method_url(token, method),
        _make_kwargs,
        timeout=(30, timeout),
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(str(payload))
    mid = int(payload["result"]["message_id"])
    record_bot_message(int(task["chat_id"]), mid, int(task.get("id") or 0))
    return mid


def send_voice(
    token: str,
    task: dict[str, Any],
    ogg_path: Path,
    *,
    duration_seconds: int | None = None,
    reply_to_message_id: int | None = None,
) -> int:
    """Send an OGG/Opus Telegram voice message without text captions."""
    extra: dict[str, str] = {}
    if duration_seconds is not None and duration_seconds > 0:
        extra["duration"] = str(duration_seconds)
    return _send_multipart(
        token,
        "sendVoice",
        "voice",
        ogg_path,
        task,
        reply_to_message_id,
        extra_fields=extra,
        timeout=90,
    )


def send_video_note(
    token: str,
    task: dict[str, Any],
    mp4_path: Path,
    *,
    duration_seconds: int | None = None,
    length: int = 384,
    reply_to_message_id: int | None = None,
) -> int:
    """Send a square MP4 as a circular Telegram video note."""
    extra: dict[str, str] = {"length": str(length)}
    if duration_seconds is not None and duration_seconds > 0:
        extra["duration"] = str(duration_seconds)
    return _send_multipart(
        token,
        "sendVideoNote",
        "video_note",
        mp4_path,
        task,
        reply_to_message_id,
        extra_fields=extra,
        timeout=120,
    )


def send_photo(
    token: str, task: dict[str, Any], path: Path, reply_to_message_id: int | None
) -> int:
    return _send_multipart(token, "sendPhoto", "photo", path, task, reply_to_message_id, timeout=60)


def send_video(
    token: str,
    task: dict[str, Any],
    path: Path,
    reply_to_message_id: int | None,
    caption: str | None = None,
) -> int:
    extra = {"supports_streaming": "true"}
    if caption:
        extra["caption"] = caption[:1024]
    return _send_multipart(
        token,
        "sendVideo",
        "video",
        path,
        task,
        reply_to_message_id,
        extra_fields=extra,
        timeout=300,
    )


def send_document(
    token: str,
    task: dict[str, Any],
    path: Path,
    reply_to_message_id: int | None,
    caption: str | None = None,
) -> int:
    extra = {"caption": caption[:1024]} if caption else None
    return _send_multipart(
        token,
        "sendDocument",
        "document",
        path,
        task,
        reply_to_message_id,
        extra_fields=extra,
        timeout=900,
    )


def send_sticker(
    token: str, task: dict[str, Any], path: Path, reply_to_message_id: int | None
) -> int:
    return _send_multipart(
        token, "sendSticker", "sticker", path, task, reply_to_message_id, timeout=60
    )


def send_animation(
    token: str, task: dict[str, Any], path: Path, reply_to_message_id: int | None
) -> int:
    return _send_multipart(
        token, "sendAnimation", "animation", path, task, reply_to_message_id, timeout=120
    )


def resolve_chat_id(token: str, ref: str) -> int:
    """Resolve @username or a numeric id to the chat id Bot API can send to."""
    value = ref.strip()
    if value.lstrip("-").isdigit():
        return int(value)
    username = value if value.startswith("@") else f"@{value}"
    request = urllib.request.Request(
        _method_url(token, "getChat"),
        data=urllib.parse.urlencode({"chat_id": username}).encode(),
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode())
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram не нашёл {username}")
    return int(payload["result"]["id"])


def copy_current_message_to_group(token: str, task: dict[str, Any]) -> int:
    """Copy a private-chat media message directly into the configured group."""
    target = int(task.get("configured_group_id") or 0)
    source = int(task["chat_id"])
    if target >= 0:
        raise RuntimeError("Configured target group is missing")
    if source == target:
        raise ValueError("Current message is already in the configured group")
    request = urllib.request.Request(
        _method_url(token, "copyMessage"),
        data=urllib.parse.urlencode(
            {
                "chat_id": target,
                "from_chat_id": source,
                "message_id": task["message_id"],
            }
        ).encode(),
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        mid = int(json.load(response)["result"]["message_id"])
        record_bot_message(target, mid, int(task.get("id") or 0))
        return mid


_BOT_USERNAME_CACHE: dict[str, str] = {}


def get_bot_username(token: str) -> str:
    if token in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE[token]
    with urllib.request.urlopen(_method_url(token, "getMe"), timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram getMe failed: {payload}")
    uname = str(payload["result"]["username"]).strip()
    _BOT_USERNAME_CACHE[token] = uname
    return uname


def create_sticker_set(
    token: str,
    *,
    user_id: int,
    title: str,
    sticker_paths: list[Path],
    is_emoji: bool = False,
    emoji: str = "✨",
) -> str:
    """Create a new Telegram sticker or custom emoji set and return its t.me/addstickers/ URL."""
    if not sticker_paths:
        raise ValueError("No stickers provided for sticker set")
    bot_uname = get_bot_username(token)
    suffix = f"_by_{bot_uname}"
    stem = f"pack_{user_id}_{int(time.time()) % 1000000}"
    name = f"{stem[: 64 - len(suffix)]}{suffix}"

    boundary = f"----TgBotPack{secrets.token_hex(12)}"
    body = bytearray()

    def _add_field(k: str, v: str) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))

    stickers_spec = []
    batch = sticker_paths[:50]
    for idx, path in enumerate(batch):
        fmt = "video" if path.suffix.lower() == ".webm" else "static"
        stickers_spec.append(
            {"sticker": f"attach://s{idx}", "format": fmt, "emoji_list": [emoji]}
        )

    _add_field("user_id", str(user_id))
    _add_field("name", name)
    _add_field("title", title[:64] or "Sticker Pack")
    _add_field("stickers", json.dumps(stickers_spec, ensure_ascii=False))
    if is_emoji:
        _add_field("sticker_type", "custom_emoji")

    for idx, path in enumerate(batch):
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="s{idx}"; filename="{path.name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        body.extend(path.read_bytes())
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        _method_url(token, "createNewStickerSet"),
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    payload = _urlopen_with_429_retry(req, timeout=120)
    if not payload.get("ok"):
        raise RuntimeError(f"createNewStickerSet failed: {payload}")

    # Telegram accepts up to 50 initial items, up to 120 for regular stickers
    # and up to 200 for custom emoji sets.
    max_items = 200 if is_emoji else 120
    for path in sticker_paths[50:max_items]:
        fmt = "video" if path.suffix.lower() == ".webm" else "static"
        sticker_spec = {
            "sticker": "attach://sticker",
            "format": fmt,
            "emoji_list": [emoji],
        }
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        form_data = {
            "user_id": str(user_id),
            "name": name,
            "sticker": json.dumps(sticker_spec, ensure_ascii=False),
        }

        def _make_add_kwargs(p: Path = path, ct: str = content_type) -> tuple[dict[str, Any], list[Any]]:
            src = p.open("rb")
            return {"data": form_data, "files": {"sticker": (p.name, src, ct)}}, [src]

        response = _requests_post_with_429_retry(
            _method_url(token, "addStickerToSet"),
            _make_add_kwargs,
            timeout=(30, 120),
        )
        response.raise_for_status()
        add_payload = response.json()
        if not add_payload.get("ok"):
            raise RuntimeError(f"addStickerToSet failed: {add_payload}")
    return f"https://t.me/addstickers/{name}"


def delete_message(token: str, chat_id: int | str, message_id: int) -> bool:
    """Delete one Telegram message via the configured Bot API endpoint."""
    try:
        request = urllib.request.Request(
            _method_url(token, "deleteMessage"),
            data=urllib.parse.urlencode(
                {"chat_id": str(chat_id), "message_id": str(message_id)}
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def pin_message(token: str, chat_id: int | str, message_id: int) -> bool:
    """Silently pin a status message in a group chat."""
    try:
        request = urllib.request.Request(
            _method_url(token, "pinChatMessage"),
            data=urllib.parse.urlencode(
                {
                    "chat_id": str(chat_id),
                    "message_id": str(message_id),
                    "disable_notification": "true",
                }
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def unpin_message(token: str, chat_id: int | str, message_id: int) -> bool:
    """Unpin a previously pinned status message."""
    try:
        request = urllib.request.Request(
            _method_url(token, "unpinChatMessage"),
            data=urllib.parse.urlencode(
                {"chat_id": str(chat_id), "message_id": str(message_id)}
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def edit_message_text(
    token: str, chat_id: int | str, message_id: int, html_text: str
) -> bool:
    """Edit an existing Telegram HTML message; returns False on harmless/API errors."""
    try:
        request = urllib.request.Request(
            _method_url(token, "editMessageText"),
            data=urllib.parse.urlencode(
                {
                    "chat_id": str(chat_id),
                    "message_id": str(message_id),
                    "text": html_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                }
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def pin_message(token: str, chat_id: int | str, message_id: int) -> bool:
    """Silently pin a status message in a group chat."""
    try:
        request = urllib.request.Request(
            _method_url(token, "pinChatMessage"),
            data=urllib.parse.urlencode(
                {
                    "chat_id": str(chat_id),
                    "message_id": str(message_id),
                    "disable_notification": "true",
                }
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def unpin_message(token: str, chat_id: int | str, message_id: int) -> bool:
    """Unpin a previously pinned status message."""
    try:
        request = urllib.request.Request(
            _method_url(token, "unpinChatMessage"),
            data=urllib.parse.urlencode(
                {"chat_id": str(chat_id), "message_id": str(message_id)}
            ).encode(),
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def send_photo_album(
    token: str,
    task: dict[str, Any],
    photo_paths: list[Path] | tuple[Path, ...],
    reply_to_message_id: int | None = None,
) -> list[int]:
    """Send photos in Telegram albums of up to 10 items, falling back per-photo on error."""
    sent_ids: list[int] = []
    chat_id = int(task["chat_id"])
    thread_id = task.get("thread_id")
    for start in range(0, len(photo_paths), 10):
        batch = list(photo_paths[start : start + 10])
        if len(batch) == 1:
            sent_ids.append(
                send_photo(
                    token,
                    task,
                    batch[0],
                    reply_to_message_id if start == 0 else None,
                )
            )
            continue
        media_spec = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(batch))]
        data: dict[str, str] = {
            "chat_id": str(chat_id),
            "media": json.dumps(media_spec, ensure_ascii=False),
        }
        if thread_id is not None:
            data["message_thread_id"] = str(thread_id)
        if start == 0 and reply_to_message_id is not None:
            data["reply_to_message_id"] = str(reply_to_message_id)
        def _make_group_kwargs(items: list[Path] = batch, form: dict[str, str] = data) -> tuple[dict[str, Any], list[Any]]:
            files: dict[str, Any] = {}
            closables: list[Any] = []
            for i, path in enumerate(items):
                ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
                fh = path.open("rb")
                closables.append(fh)
                files[f"p{i}"] = (path.name, fh, ctype)
            return {"data": form, "files": files}, closables

        try:
            resp = _requests_post_with_429_retry(
                _method_url(token, "sendMediaGroup"),
                _make_group_kwargs,
                timeout=(30, 120),
            )
            resp.raise_for_status()
            payload = resp.json()
            if not payload.get("ok"):
                raise RuntimeError(f"sendMediaGroup failed: {payload}")
            for msg in payload.get("result") or []:
                mid = int(msg["message_id"])
                sent_ids.append(mid)
                record_bot_message(chat_id, mid, int(task.get("id") or 0))
        except Exception:
            for j, path in enumerate(batch):
                try:
                    sent_ids.append(
                        send_photo(
                            token,
                            task,
                            path,
                            reply_to_message_id if start == 0 and j == 0 else None,
                        )
                    )
                except Exception:
                    continue
    return sent_ids
