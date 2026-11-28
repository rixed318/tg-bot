#!/usr/bin/env python3
"""Main local worker: claims messages, transcribes audio, evaluates trigger flag, and replies strictly via voice."""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

from tg_bot.avatar_video import render_talking_avatar_mp4, resolve_avatar_dir
from tg_bot.config import (
    AGY_BIN,
    AUDIO_SUFFIXES,
    CACHE_DIR,
    DRIVE_SYNC_INTERVAL_SECONDS,
    GROUP_DEBOUNCE_SECONDS,
    MAX_BOT_UPLOAD_BYTES,
    PHOTO_SUFFIXES,
    REMOTE_PYTHON,
    REMOTE_QUEUE_SCRIPT,
    REMOTE_SSH_HOST,
    REPLY_MODEL,
    VIDEO_SUFFIXES,
    WORK_DIR,
    read_token,
)
from tg_bot.courier import (
    apply_sender_policy,
    classify_courier_send_options,
    configured_owner_id,
    delivery_note,
    job_directory,
    max_filesize_arg,
    part_limit_bytes,
    prepare_upload_parts,
    remove_job,
    request_from_messages,
    target_chat_id,
)
from tg_bot.delete_messages import delete_bot_messages, record_bot_message
from tg_bot.drive_sync import (
    archive_on_drive,
    sync_all_text_contexts_in_background,
    write_local_full_context,
)
from tg_bot.image_search_flow import (
    CONFIRM_THRESHOLD,
    PendingImageSearch,
    clear_pending_image_search,
    is_affirmative_reply,
    is_negative_reply,
    load_pending_image_search,
    run_image_search_delivery,
    save_pending_image_search,
)
from tg_bot.llm_client import run_llm_prompt
from tg_bot.media_tools import (
    download_public_media,
    find_source_video,
    generate_image,
    make_clean_sticker_webp,
    make_video_sticker_or_emoji_webm,
    parse_agent_response,
    run_montage,
    run_sticker_or_gif,
    save_chat_video,
)
from tg_bot.singing_cover import (
    build_singing_cover,
    is_singing_cover_request,
    resolve_singing_reference,
)
from tg_bot.status_board import STATUS_BOARD
from tg_bot.telegram_api import (
    copy_current_message_to_group,
    create_sticker_set,
    delete_message,
    download_telegram_file,
    resolve_chat_id,
    send_animation,
    send_chat_action,
    send_document,
    send_photo,
    send_photo_album,
    send_rich_html,
    send_sticker,
    send_video,
    send_video_note,
    send_voice,
)
from tg_bot.progress import MediaProgressTracker, detect_media_intent
from tg_bot.rich_text import split_telegram_html
from tg_bot.transcribe import release_cached_model, transcribe_audio
from tg_bot.trigger import (
    TriggerDecision,
    build_reply_prompt,
    collect_unanswered_messages,
    evaluate_trigger,
)
from tg_bot.voice_tts import (
    load_voice_profiles,
    reset_active_voice,
    resolve_voice_profile_name,
    save_voice_profiles,
    set_custom_voice_from_audio,
    synthesize_telegram_voice,
)

LOGGER = logging.getLogger("tg_bot.worker")
_BG_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="tg-bg")
IMAGE_REQUEST = re.compile(
    r"\b(изображени\w*|картин\w*|нарис\w*|мем\w*|иллюстрац\w*|фот\w*|стикер\w*|выреж\w*|монтаж\w*|рилс\w*|шортс\w*|эдит\w*)\b",
    re.IGNORECASE,
)
VISUAL_CONTEXT_REQUEST = re.compile(
    r"\b(фот\w*|изображени\w*|картин\w*|скрин\w*|нарис\w*|мем\w*|визуал\w*)\b",
    re.IGNORECASE,
)
VIDEO_STICKER_COMMAND = re.compile(
    r"^__VIDEO_STICKER__:(?P<kind>sticker|emoji):(?P<range>\d+(?:\.\d+)?-\d+(?:\.\d+)?)$"
)
MEDIA_PACK_COMMAND = re.compile(r"^__MEDIA_PACK__:(?P<batch_id>\d+)$")


def encoded(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def remote_queue(*arguments: str) -> str:
    result = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            REMOTE_SSH_HOST,
            REMOTE_PYTHON,
            REMOTE_QUEUE_SCRIPT,
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=45,
    )
    return result.stdout.strip()


def claim_task() -> dict[str, Any] | None:
    raw = remote_queue("claim")
    return json.loads(raw) if raw and raw != "null" else None


def fetch_all_contexts() -> list[dict[str, Any]]:
    raw = remote_queue("contexts")
    return json.loads(raw) if raw else []


def group_is_muted() -> bool:
    raw = remote_queue("state")
    state = json.loads(raw) if raw else {}
    return bool(state.get("muted"))


def bypasses_group_mute(task: dict[str, Any]) -> bool:
    return str(task.get("text") or "").startswith(
        "Сгенерируй изображение строго по этому промпту:"
    )


def suppress_for_live_mute(task: dict[str, Any]) -> bool:
    return (
        int(task["chat_id"]) < 0
        and not bypasses_group_mute(task)
        and group_is_muted()
    )


def _schedule_drive_sync(*, force: bool = False) -> None:
    threading.Thread(
        target=sync_all_text_contexts_in_background,
        args=(fetch_all_contexts,),
        kwargs={"force": force},
        name="drive-context-sync",
        daemon=True,
    ).start()


def _handle_video_sticker_command(
    token: str,
    task: dict[str, Any],
    work_dir: Path,
    claimed_ids: list[str],
) -> bool:
    """Create a selected video sticker without another probabilistic LLM turn."""
    match = VIDEO_STICKER_COMMAND.fullmatch(str(task.get("text") or "").strip())
    if match is None:
        return False
    file_id = str(task.get("photo_file_id") or "")
    if not file_id:
        raise RuntimeError("Pending video sticker lost its Telegram file_id")

    kind = match.group("kind")
    time_range = match.group("range")
    source = download_telegram_file(token, file_id, work_dir, "video-sticker-source")
    output = work_dir / "outbox" / f"{kind}_{task['id']}.webm"
    make_video_sticker_or_emoji_webm(
        source,
        output,
        is_emoji=kind == "emoji",
        time_range=time_range,
    )
    if kind == "emoji":
        pack_url = create_sticker_set(
            token,
            user_id=int(task["sender_id"]),
            title="Видеоэмодзи",
            sticker_paths=[output],
            is_emoji=True,
        )
        sent_message_id = send_rich_html(
            token,
            task,
            f'✨ <a href="{pack_url}">Добавить готовый видеоэмодзи</a>',
            reply_to_message_id=int(task.get("message_id") or 0),
        )
        record_bot_message(int(task["chat_id"]), sent_message_id, int(task["id"]))
    else:
        send_sticker(
            token,
            task,
            output,
            reply_to_message_id=int(task.get("message_id") or 0),
        )
    archive_on_drive(
        output,
        task,
        category="stickers",
        stable_key=f"{kind}:{task['id']}:{time_range}",
    )
    response = f"[video-{kind} range={time_range}]"
    remote_queue(
        "complete",
        "--ids",
        ",".join(claimed_ids),
        "--response-base64",
        encoded(response),
        "--flag",
        "reply",
        "--reason-base64",
        encoded("детерминированное создание видео-стикера по выбранному диапазону"),
        "--answered-up-to",
        str(task["message_id"]),
        "--primary-id",
        str(task["id"]),
    )
    return True


def _handle_media_pack_command(
    token: str,
    task: dict[str, Any],
    work_dir: Path,
    claimed_ids: list[str],
) -> bool:
    """Build a complete <=100-item pack from the durable VPS batch manifest."""
    match = MEDIA_PACK_COMMAND.fullmatch(str(task.get("text") or "").strip())
    if match is None:
        return False
    batch_id = int(match.group("batch_id"))
    payload = json.loads(remote_queue("get-media-pack", "--id", str(batch_id)))
    if not payload:
        raise RuntimeError(f"Media pack batch {batch_id} does not exist")
    items = list(payload.get("items") or [])
    if not items:
        raise RuntimeError(f"Media pack batch {batch_id} has no items")
    max_items = 200 if str(payload.get("pack_kind") or "sticker") == "emoji" else 120
    if len(items) > max_items:
        raise RuntimeError(f"Media pack batch {batch_id} exceeds {max_items} items")

    missing = [
        item
        for item in items
        if item.get("media_kind") == "video"
        and float(item.get("duration") or 0) > 3.0
        and not item.get("selected_range")
    ]
    if missing:
        raise RuntimeError(
            "Missing ranges for long pack videos: "
            + ", ".join(str(item.get("ordinal")) for item in missing)
        )

    send_chat_action(token, task, "upload_document")
    sources: list[tuple[dict[str, Any], Path]] = []
    for item in items:
        ordinal = int(item["ordinal"])
        source = download_telegram_file(
            token,
            str(item["file_id"]),
            work_dir,
            f"pack-{batch_id}-{ordinal:03d}",
        )
        sources.append((item, source))

    requested_kind = str(payload.get("pack_kind") or "sticker")
    target_kinds = ("sticker", "emoji") if requested_kind == "both" else (requested_kind,)
    pack_results: list[tuple[str, str, int]] = []
    base_title = str(payload.get("title") or "Мой медиапак")
    for target_kind in target_kinds:
        is_emoji = target_kind == "emoji"
        created: list[Path] = []
        for item, source in sources:
            ordinal = int(item["ordinal"])
            is_video = item.get("media_kind") == "video"
            output = work_dir / "outbox" / (
                f"{target_kind}_{ordinal:03d}.webm"
                if is_video
                else f"{target_kind}_{ordinal:03d}.webp"
            )
            if is_video:
                make_video_sticker_or_emoji_webm(
                    source,
                    output,
                    is_emoji=is_emoji,
                    time_range=item.get("selected_range"),
                )
            else:
                make_clean_sticker_webp(
                    source,
                    output,
                    max_dim=100 if is_emoji else 512,
                    margin=6 if is_emoji else 20,
                )
            created.append(output)

        title = (
            f"{base_title} — {'эмодзи' if is_emoji else 'стикеры'}"
            if requested_kind == "both"
            else base_title
        )
        pack_url = create_sticker_set(
            token,
            user_id=int(task["sender_id"]),
            title=title[:64],
            sticker_paths=created,
            is_emoji=is_emoji,
        )
        pack_results.append((target_kind, pack_url, len(created)))

    links = []
    for target_kind, pack_url, count in pack_results:
        label = "эмодзипак" if target_kind == "emoji" else "стикерпак"
        links.append(f'• <a href="{pack_url}">Готовый {label}</a> — {count} шт.')
    sent_id = send_rich_html(
        token,
        task,
        "📦 <b>Готово!</b>\n" + "\n".join(links),
        reply_to_message_id=int(task.get("message_id") or 0),
    )
    record_bot_message(int(task["chat_id"]), sent_id, int(task["id"]))
    remote_queue("set-media-pack-status", "--id", str(batch_id), "--status", "completed")
    response = f"[media-pack id={batch_id} kind={requested_kind} items={len(items)} packs={len(pack_results)}]"
    remote_queue(
        "complete",
        "--ids",
        ",".join(claimed_ids),
        "--response-base64",
        encoded(response),
        "--flag",
        "reply",
        "--reason-base64",
        encoded("детерминированное создание полного медиапака"),
        "--answered-up-to",
        str(task["message_id"]),
        "--primary-id",
        str(task["id"]),
    )
    return True


def _transcribe_unanswered_audio(
    token: str,
    task: dict[str, Any],
    unanswered: list[dict[str, Any]],
    work_dir: Path,
) -> Path | None:
    """Download and transcribe audio/voice/video_note for the primary task and any un-transcribed items."""
    primary_attachment: Path | None = None
    primary_mid = int(task.get("message_id") or 0)
    chat_id = int(task["chat_id"])

    for idx, item in enumerate(unanswered):
        file_id = item.get("photo_file_id")
        if not file_id:
            continue
        item_text = str(item.get("text") or "")
        is_primary = int(item.get("message_id") or 0) == primary_mid
        looks_audio = any(
            marker in item_text
            for marker in (
                "[К сообщению прикреплено: голосовое сообщение]",
                "[К сообщению прикреплено: видеосообщение]",
                "[К сообщению прикреплено: аудиотрек]",
            )
        )
        already_transcribed = "[Расшифровка]:" in item_text or "[Расшифровка голосового" in item_text
        if not is_primary and (not looks_audio or already_transcribed):
            continue

        stem = "input" if is_primary else f"unanswered-{idx}"
        try:
            downloaded = download_telegram_file(token, str(file_id), work_dir, stem)
        except Exception as err:
            LOGGER.warning("Could not download media for msg %s: %s", item.get("message_id"), err)
            continue

        if is_primary:
            primary_attachment = downloaded
            archive_on_drive(
                downloaded,
                task,
                category="incoming",
                stable_key=str(file_id),
            )

        is_audio_file = downloaded.suffix.lower() in AUDIO_SUFFIXES or looks_audio
        if is_audio_file and not already_transcribed:
            try:
                transcript = transcribe_audio(downloaded)
                if transcript:
                    enriched = f"{item_text}\n[Расшифровка]: «{transcript}»".strip()
                    item["text"] = enriched
                    if is_primary:
                        task["text"] = enriched
                    remote_queue(
                        "update-observation",
                        "--chat-id",
                        str(chat_id),
                        "--message-id",
                        str(item["message_id"]),
                        "--text-base64",
                        encoded(enriched),
                    )
                    LOGGER.info(
                        "Persisted transcription for msg %s: %s",
                        item.get("message_id"),
                        transcript[:100],
                    )
            except Exception as err:
                LOGGER.warning("Audio transcription error for msg %s: %s", item.get("message_id"), err)

    return primary_attachment


def _ask_gemini_reply(
    task: dict[str, Any],
    *,
    decision: TriggerDecision,
    unanswered: list[dict[str, Any]],
    work_dir: Path,
    attachment: Path | None,
    context_attachments: tuple[Path, ...],
) -> str:
    timeout_seconds = 240 if IMAGE_REQUEST.search(str(task.get("text") or "")) else 180
    reply_prompt = build_reply_prompt(
        task,
        decision=decision,
        unanswered=unanswered,
        attachment=attachment,
        context_attachments=context_attachments,
        work_dir=work_dir,
    )
    bot_settings = task.get("bot_settings") or {}
    model_id = str(bot_settings.get("ai_model") or REPLY_MODEL).strip() or REPLY_MODEL
    return run_llm_prompt(
        reply_prompt,
        work_dir=work_dir,
        model_id=model_id,
        timeout_seconds=timeout_seconds,
    )


def _send_singing_cover_reply(
    token: str,
    task: dict[str, Any],
    attachment: Path,
    work_dir: Path,
    *,
    reply_to_message_id: int,
) -> tuple[list[int], str]:
    """Build a singing cover and deliver it as sequential <=60s video notes."""
    profiles = load_voice_profiles()
    settings = task.get("bot_settings") or {}
    voice_name, reference_voice = resolve_singing_reference(settings, profiles)
    release_cached_model()

    stop_pulse = threading.Event()

    def _pulse() -> None:
        while not stop_pulse.wait(4.0):
            send_chat_action(token, task, "upload_video")

    pulse_thread = threading.Thread(target=_pulse, name="singing-cover-action", daemon=True)
    send_chat_action(token, task, "record_video_note")
    pulse_thread.start()
    try:
        artifacts = build_singing_cover(
            attachment,
            reference_voice,
            work_dir / "singing-cover",
        )
        persona_name = str(settings.get("persona") or "").strip() or None
        speech_display = str(settings.get("speech_display") or "quality")
        avatar_dir = resolve_avatar_dir(
            voice_name,
            profiles,
            persona_name=persona_name,
            speech_display=speech_display,
        )

        message_ids: list[int] = []
        archive_items: list[tuple[Path, str]] = []
        reply_id: int | None = reply_to_message_id
        for index, (vocal_chunk, mixed_chunk) in enumerate(
            zip(artifacts.vocal_chunks, artifacts.mixed_chunks), start=1
        ):
            video_path = work_dir / f"singing_cover_{task['id']}_{index:02d}.mp4"
            rendered, duration = render_talking_avatar_mp4(
                vocal_chunk,
                video_path,
                avatar_dir=avatar_dir,
                output_audio_path=mixed_chunk,
                emotion="happy",
            )
            message_id = send_video_note(
                token,
                task,
                rendered,
                duration_seconds=duration,
                reply_to_message_id=reply_id,
            )
            message_ids.append(message_id)
            reply_id = message_id
            LOGGER.info(
                "Sent singing-cover video_note task=%s part=%s msg_id=%s duration=%ss voice=%s",
                task["id"],
                index,
                message_id,
                duration,
                voice_name,
            )
            archive_items.append(
                (rendered, f"singing-cover:{task['id']}:{index}")
            )
        archive_items.append(
            (artifacts.mixed_audio, f"singing-cover:{task['id']}:audio")
        )
        _archive_singing_files_in_background(task, archive_items)
        return message_ids, voice_name
    finally:
        stop_pulse.set()
        pulse_thread.join(timeout=2)


def _archive_singing_files_in_background(
    task: dict[str, Any], items: list[tuple[Path, str]]
) -> None:
    """Stage delivered covers outside the task temp dir and upload asynchronously."""
    staging = CACHE_DIR / "pending-singing-archives" / (
        f"task-{task['id']}-{time.time_ns()}"
    )
    staging.mkdir(parents=True, exist_ok=False)
    staged: list[tuple[Path, str]] = []
    for index, (source, stable_key) in enumerate(items, start=1):
        target = staging / f"{index:02d}{source.suffix.lower()}"
        shutil.copy2(source, target)
        staged.append((target, stable_key))

    def _upload() -> None:
        try:
            for path, stable_key in staged:
                try:
                    archive_on_drive(
                        path,
                        task,
                        category="singing_covers",
                        stable_key=stable_key,
                    )
                except Exception as exc:
                    LOGGER.warning("Failed to archive %s: %s", stable_key, exc)
        finally:
            for path, _ in staged:
                path.unlink(missing_ok=True)
            try:
                staging.rmdir()
            except OSError:
                pass

    threading.Thread(
        target=_upload,
        name=f"singing-archive-{task['id']}",
        daemon=True,
    ).start()


def _send_voice_reply(
    token: str,
    task: dict[str, Any],
    spoken_text: str,
    work_dir: Path,
    *,
    reply_to_message_id: int | None,
    emotion: str = "neutral",
    camera: str = "auto",
) -> tuple[int, str]:
    """Synthesize spoken_text, render talking-avatar VideoNote (if enabled) or Voice, and archive."""
    profiles = load_voice_profiles()
    bot_settings = task.get("bot_settings") or {}
    if "avatar_enabled" in bot_settings:
        avatar_enabled = bot_settings["avatar_enabled"] in ("1", "true", "True")
    else:
        avatar_enabled = bool(profiles.get("avatar_enabled", True))
    profile_override = bot_settings.get("voice_profile") or None
    if not profile_override or profile_override == "default":
        persona_fallback = str(bot_settings.get("persona") or "").strip()
        if persona_fallback and persona_fallback in (profiles.get("profiles") or {}):
            profile_override = persona_fallback
    send_chat_action(token, task, "record_video_note" if avatar_enabled else "record_voice")

    ogg_path = work_dir / f"voice_{task['id']}.ogg"
    voice_res = synthesize_telegram_voice(
        spoken_text, ogg_path, profile_override=profile_override
    )

    mid: int | None = None
    if avatar_enabled:
        try:
            persona_name = str(bot_settings.get("persona") or "").strip() or None
            speech_display = str(bot_settings.get("speech_display") or "quality").strip() or "quality"
            avatar_dir = resolve_avatar_dir(
                voice_res.voice_name,
                profiles,
                persona_name=persona_name,
                speech_display=speech_display,
            )
            crop_cfg: dict[str, float] | None = None
            crop_key = f"avatar_crop_{persona_name or voice_res.voice_name}"
            raw_crop = bot_settings.get(crop_key)
            if raw_crop:
                try:
                    parsed_crop = json.loads(str(raw_crop))
                    if isinstance(parsed_crop, dict):
                        crop_cfg = {
                            "scale": float(parsed_crop.get("scale", 1.0)),
                            "x": float(parsed_crop.get("x", 0.0)),
                            "y": float(parsed_crop.get("y", 0.0)),
                        }
                except Exception:
                    crop_cfg = None
            mp4_path = work_dir / f"avatar_{task['id']}.mp4"
            rendered_mp4, vid_dur = render_talking_avatar_mp4(
                voice_res.ogg_path,
                mp4_path,
                avatar_dir=avatar_dir,
                emotion=emotion,
                camera=camera,
                crop=crop_cfg,
            )
            mid = send_video_note(
                token,
                task,
                rendered_mp4,
                duration_seconds=vid_dur,
                reply_to_message_id=reply_to_message_id,
            )
            LOGGER.info(
                "Sent talking-avatar video_note task=%s msg_id=%s dur=%ss emotion=%s voice=%s",
                task["id"],
                mid,
                vid_dur,
                emotion,
                voice_res.voice_name,
            )
        except Exception as exc:
            LOGGER.warning("Avatar video_note failed (%s), falling back to sendVoice", exc)
            mid = None

    if mid is None:
        mid = send_voice(
            token,
            task,
            voice_res.ogg_path,
            duration_seconds=voice_res.duration_seconds,
            reply_to_message_id=reply_to_message_id,
        )
        LOGGER.info(
            "Sent voice reply task=%s msg_id=%s dur=%ss backend=%s voice=%s",
            task["id"],
            mid,
            voice_res.duration_seconds,
            voice_res.backend,
            voice_res.voice_name,
        )

    try:
        archive_on_drive(
            voice_res.ogg_path,
            task,
            category="voice_out",
            stable_key=f"voice_out:{task['id']}:{mid}",
        )
    except Exception as exc:
        LOGGER.warning("Failed to archive outgoing voice on Drive: %s", exc)
    return mid, voice_res.spoken_text


def _handle_voice_admin_command(
    token: str,
    task: dict[str, Any],
    work_dir: Path,
    claimed_ids: list[str],
) -> bool:
    """Handle /setvoice, /voices, /resetvoice in DM and reply exclusively with voice."""
    raw = str(task.get("text") or "")
    primary_mid = int(task["message_id"])

    if raw.startswith("__SET_VOICE__"):
        hint = raw.split(":", 1)[1].strip() if ":" in raw else ""
        file_id = task.get("photo_file_id")
        if not file_id:
            reply_text = "Пришли голосовое или аудиофайл прямо вместе с командой сетвойс."
        else:
            downloaded = download_telegram_file(token, str(file_id), work_dir, "voice_sample")
            _, transcript = set_custom_voice_from_audio(
                downloaded, profile_name="custom", transcript_override=hint or None
            )
            reply_text = (
                f"Готово! Я запомнил твой голос и уже говорю им. "
                f"Распознал образец так: {transcript[:120]}"
            )
        _, spoken = _send_voice_reply(token, task, reply_text, work_dir, reply_to_message_id=primary_mid)
        remote_queue(
            "complete",
            "--ids",
            ",".join(claimed_ids),
            "--response-base64",
            encoded(spoken),
            "--flag",
            "reply",
            "--reason-base64",
            encoded("настройка пользовательского голоса"),
            "--answered-up-to",
            str(primary_mid),
            "--primary-id",
            str(task["id"]),
        )
        return True

    if raw == "__LIST_VOICES__":
        profiles = load_voice_profiles()
        active = profiles.get("active", "default")
        entries = profiles.get("profiles") or {}
        names = ", ".join(f"{k} ({v.get('label', k)})" for k, v in entries.items()) or "default"
        reply_text = (
            f"Сейчас активен профиль {active}. Доступные голоса: {names}. "
            "Переключить можно командой /voice и имя, например /voice дед или /voice демон."
        )
        _, spoken = _send_voice_reply(token, task, reply_text, work_dir, reply_to_message_id=primary_mid)
        remote_queue(
            "complete",
            "--ids",
            ",".join(claimed_ids),
            "--response-base64",
            encoded(spoken),
            "--flag",
            "reply",
            "--reason-base64",
            encoded("список голосовых профилей"),
            "--answered-up-to",
            str(primary_mid),
            "--primary-id",
            str(task["id"]),
        )
        return True

    if raw.startswith("__SWITCH_VOICE__:"):
        query = raw.split(":", 1)[1].strip()
        profiles = load_voice_profiles()
        resolved = resolve_voice_profile_name(query, profiles)
        if resolved:
            profiles["active"] = resolved
            save_voice_profiles(profiles)
            label = (profiles.get("profiles") or {}).get(resolved, {}).get("label", resolved)
            reply_text = f"Переключил голос на профиль {label}."
        else:
            available = profiles.get("profiles") or {}
            names = ", ".join(available.keys()) or "default"
            reply_text = f"Профиль {query} не найден. Доступны: {names}."
        _, spoken = _send_voice_reply(token, task, reply_text, work_dir, reply_to_message_id=primary_mid)
        remote_queue(
            "complete",
            "--ids",
            ",".join(claimed_ids),
            "--response-base64",
            encoded(spoken),
            "--flag",
            "reply",
            "--reason-base64",
            encoded(f"переключение голоса на {target_name}"),
            "--answered-up-to",
            str(primary_mid),
            "--primary-id",
            str(task["id"]),
        )
        return True

    if raw.startswith("__AVATAR_MODE__:"):
        arg = raw.split(":", 1)[1].strip()
        profiles = load_voice_profiles()
        from tg_bot.voice_tts import save_voice_profiles

        current = bool(profiles.get("avatar_enabled", True))
        new_val = (not current) if arg == "toggle" else (arg == "on")
        profiles["avatar_enabled"] = new_val
        save_voice_profiles(profiles)
        reply_text = (
            "Включил режим говорящего аватара в кружочках!"
            if new_val
            else "Выключил кружочки, теперь отвечаю обычными голосовыми."
        )
        _, spoken = _send_voice_reply(
            token, task, reply_text, work_dir, reply_to_message_id=primary_mid, emotion="happy"
        )
        remote_queue(
            "complete",
            "--ids",
            ",".join(claimed_ids),
            "--response-base64",
            encoded(spoken),
            "--flag",
            "reply",
            "--reason-base64",
            encoded(f"переключение аватара: {new_val}"),
            "--answered-up-to",
            str(primary_mid),
            "--primary-id",
            str(task["id"]),
        )
        return True

    if raw == "__RESET_VOICE__":
        reset_active_voice()
        reply_text = "Сбросил голос обратно на стандартный профиль."
        _, spoken = _send_voice_reply(token, task, reply_text, work_dir, reply_to_message_id=primary_mid)
        remote_queue(
            "complete",
            "--ids",
            ",".join(claimed_ids),
            "--response-base64",
            encoded(spoken),
            "--flag",
            "reply",
            "--reason-base64",
            encoded("сброс голоса на стандартный"),
            "--answered-up-to",
            str(primary_mid),
            "--primary-id",
            str(task["id"]),
        )
        return True

    return False


def _find_cover_audio(
    token: str,
    task: dict[str, Any],
    unanswered: list[dict[str, Any]],
    work_dir: Path,
    *,
    target_mid: int | None = None,
    fallback_attachment: Path | None = None,
) -> Path | None:
    """Resolve the target audio track for a singing cover (by message_id, reply_to, attachment, or context)."""
    all_items = [*unanswered, *(task.get("context") or [])]
    preferred_mids: list[int] = []
    if target_mid:
        preferred_mids.append(target_mid)
    for item in reversed(unanswered):
        if item.get("reply_to_message_id"):
            preferred_mids.append(int(item["reply_to_message_id"]))
    if task.get("reply_to_message_id"):
        preferred_mids.append(int(task["reply_to_message_id"]))

    for mid in preferred_mids:
        for item in reversed(all_items):
            if int(item.get("message_id") or 0) == mid and item.get("photo_file_id"):
                try:
                    cand = download_telegram_file(
                        token, str(item["photo_file_id"]), work_dir, f"cover-reply-{mid}"
                    )
                    if cand.suffix.lower() in AUDIO_SUFFIXES:
                        return cand
                except Exception:
                    LOGGER.warning("Could not download replied-to audio %s", mid, exc_info=True)

    if fallback_attachment is not None and fallback_attachment.suffix.lower() in AUDIO_SUFFIXES:
        return fallback_attachment

    audio_markers = ("аудиотрек", "голосовое", "audio")
    recent_audio_items = [
        item
        for item in all_items
        if item.get("photo_file_id")
        and any(m in str(item.get("text") or "").lower() for m in audio_markers)
    ]
    for item in reversed(recent_audio_items[-4:]):
        try:
            cand = download_telegram_file(
                token,
                str(item["photo_file_id"]),
                work_dir,
                f"cover-src-{item.get('message_id', 'x')}",
            )
            if cand.suffix.lower() in AUDIO_SUFFIXES:
                return cand
        except Exception:
            LOGGER.warning("Could not download recent audio for cover", exc_info=True)
    return None


def _send_rich_reply(
    token: str,
    task: dict[str, Any],
    html_text: str,
    work_dir: Path,
    *,
    reply_to_message_id: int | None,
) -> tuple[int, str]:
    """Send complete Rich HTML as the bot, safely split into balanced messages."""
    chunks = split_telegram_html(html_text)
    message_ids: list[int] = []
    for index, chunk in enumerate(chunks):
        mid = send_rich_html(
            token,
            task,
            chunk,
            reply_to_message_id=reply_to_message_id if index == 0 else None,
        )
        message_ids.append(mid)
        record_bot_message(int(task["chat_id"]), mid, int(task.get("id") or 0))
    LOGGER.info(
        "Sent Bot API rich reply task=%s messages=%s chars=%s",
        task["id"],
        len(message_ids),
        len(html_text),
    )
    return message_ids[0], html_text


def _transport_command(*extra: str) -> list[str]:
    return [
        "/home/rus/.local/share/rixed-joke-userbot/venv/bin/python",
        str(Path(__file__).resolve().with_name("premium_transport.py")),
        *extra,
    ]


def _probe_transport(*, require_user: bool) -> tuple[bool, bool, str]:
    result = subprocess.run(
        _transport_command("--probe", "--require-user" if require_user else "--require-bot"),
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "сессия недоступна").strip().splitlines()
        return False, False, (detail[-1] if detail else "сессия недоступна")[:300]
    line = (result.stdout or "").strip().splitlines()
    premium = bool(line) and "premium=1" in line[-1]
    return True, premium, ""


def _send_via_transport(
    task: dict[str, Any],
    path: Path,
    *,
    caption: str,
    as_video: bool,
    require_user: bool,
    reply_to_message_id: int | None,
) -> int:
    command = _transport_command(
        "--chat-id",
        str(task["chat_id"]),
        "--file",
        str(path),
        "--caption",
        caption,
        "--require-user" if require_user else "--require-bot",
    )
    if as_video:
        command.append("--as-video")
    if reply_to_message_id is not None:
        command.extend(["--reply-to", str(reply_to_message_id)])
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=7200)
    mid = int(result.stdout.strip().splitlines()[-1])
    raw_chat = task["chat_id"]
    if isinstance(raw_chat, int) or (isinstance(raw_chat, str) and raw_chat.lstrip("-").isdigit()):
        record_bot_message(int(raw_chat), mid, int(task.get("id") or 0))
    return mid


def _deliver_courier_part(
    token: str,
    task: dict[str, Any],
    path: Path,
    *,
    reply_to_message_id: int | None,
    caption: str | None,
    as_video: bool,
    require_user: bool,
) -> None:
    """Send one piece. Small bot uploads stay on Bot API; large pieces use MTProto."""
    use_bot_api = (
        not require_user
        and isinstance(task.get("chat_id"), int)
        and path.stat().st_size <= MAX_BOT_UPLOAD_BYTES
    )
    if use_bot_api:
        suffix = path.suffix.lower()
        if as_video and suffix in VIDEO_SUFFIXES:
            send_video(token, task, path, reply_to_message_id, caption=caption)
        else:
            send_document(token, task, path, reply_to_message_id, caption=caption)
        return
    _send_via_transport(
        task,
        path,
        caption=caption or "",
        as_video=as_video and path.suffix.lower() in VIDEO_SUFFIXES,
        require_user=require_user,
        reply_to_message_id=reply_to_message_id,
    )


def _finish_courier(
    claimed_ids: list[str],
    task: dict[str, Any],
    response: str,
    reason: str,
) -> None:
    remote_queue(
        "complete",
        "--ids",
        ",".join(claimed_ids),
        "--response-base64",
        encoded(response),
        "--flag",
        "reply",
        "--reason-base64",
        encoded(reason),
        "--answered-up-to",
        str(task["message_id"]),
        "--primary-id",
        str(task["id"]),
    )


def _build_packs_from_photos(
    token: str,
    task: dict[str, Any],
    photos: tuple[Path, ...],
    work_dir: Path,
    *,
    make_sticker: bool,
    make_emoji: bool,
    title: str | None = None,
) -> list[str]:
    """Create sticker and/or custom emoji packs from downloaded photos and return their links."""
    urls: list[str] = []
    sender_id = int(task.get("sender_id") or 0)
    if sender_id <= 0 or not photos:
        return urls
    kinds: list[str] = []
    if make_sticker:
        kinds.append("sticker")
    if make_emoji:
        kinds.append("emoji")
    for kind in kinds:
        is_emoji = kind == "emoji"
        max_items = 200 if is_emoji else 120
        out_dir = work_dir / f"pack-{kind}"
        out_dir.mkdir(parents=True, exist_ok=True)
        converted: list[Path] = []
        for idx, src in enumerate(photos[:max_items], start=1):
            out_webp = out_dir / f"item_{idx:03d}.webp"
            try:
                converted.append(
                    make_clean_sticker_webp(src, out_webp, max_dim=100 if is_emoji else 512)
                )
            except Exception as exc:
                LOGGER.warning("Skipping pack item %s: %s", src.name, exc)
        if not converted:
            continue
        default_title = "Мои видеоэмодзи" if is_emoji else "Мой стикерпак"
        pack_url = create_sticker_set(
            token,
            user_id=sender_id,
            title=(title or default_title)[:64],
            sticker_paths=converted,
            is_emoji=is_emoji,
        )
        urls.append(pack_url)
    return urls


def _execute_pending_image_search_job(
    token: str,
    task: dict[str, Any],
    pending: PendingImageSearch,
    work_dir: Path,
    claimed_ids: list[str],
) -> None:
    chat_id = int(task["chat_id"])
    job_key = str(task["id"])
    try:
        STATUS_BOARD.update_job(token, chat_id, job_key, "ищу и скачиваю фото...", force=True)
        photos = run_image_search_delivery(
            token,
            task,
            query=pending.query,
            count=pending.count,
            pinterest_only=pending.pinterest_only,
            work_dir=work_dir,
            reply_to_message_id=int(task["message_id"]),
            send_html_fn=send_rich_html,
            board_callback=lambda msg: STATUS_BOARD.update_job(token, chat_id, job_key, msg),
            send_to_chat=pending.send_to_chat,
        )
        summary = (
            f"Отправил {len(photos)} фото."
            if pending.send_to_chat
            else f"Скачал {len(photos)} фото."
        )
        if pending.also_make_sticker or pending.also_make_emoji:
            STATUS_BOARD.update_job(token, chat_id, job_key, "собираю стикер/эмодзи паки...", force=True)
            pack_urls = _build_packs_from_photos(
                token,
                task,
                photos,
                work_dir,
                make_sticker=pending.also_make_sticker,
                make_emoji=pending.also_make_emoji,
                title=pending.pack_title,
            )
            if pack_urls:
                links_html = "\n".join(f'• <a href="{u}">{u}</a>' for u in pack_urls)
                send_rich_html(
                    token,
                    task,
                    f"✨ Собрала паки из скачанных фото:\n{links_html}",
                    int(task["message_id"]),
                )
                summary = f"{summary} Паки: {', '.join(pack_urls)}"
    except Exception as exc:
        summary = f"Не получилось отправить фото: {exc}"
        send_rich_html(token, task, summary, int(task["message_id"]))
    finally:
        STATUS_BOARD.finish_job(token, chat_id, job_key)
    _finish_courier(claimed_ids, task, summary, "подтверждённая массовая отправка фото")


def _handle_pending_image_search(
    token: str,
    task: dict[str, Any],
    work_dir: Path,
    claimed_ids: list[str],
) -> bool:
    chat_id = int(task["chat_id"])
    sender_id = int(task.get("sender_id") or 0)
    pending = load_pending_image_search(chat_id, sender_id)
    if pending is None:
        return False
    text = str(task.get("text") or "")
    if is_negative_reply(text):
        clear_pending_image_search(chat_id, sender_id)
        delete_message(token, chat_id, pending.question_message_id)
        send_rich_html(token, task, "Окей, отменил.", int(task["message_id"]))
        _finish_courier(claimed_ids, task, "Окей, отменил.", "отмена массовой отправки фото")
        return True
    if not is_affirmative_reply(text):
        return False
    clear_pending_image_search(chat_id, sender_id)
    delete_message(token, chat_id, pending.question_message_id)
    STATUS_BOARD.start_job(
        token,
        task,
        str(task["id"]),
        f"Поиск {pending.count} фото",
        "в очереди на запуск...",
        send_rich_html,
    )
    _BG_EXECUTOR.submit(
        _execute_pending_image_search_job, token, task, pending, work_dir, claimed_ids
    )
    return True


def _execute_courier_job(
    token: str,
    task: dict[str, Any],
    planned: Any,
    policy_note: str | None,
    claimed_ids: list[str],
) -> None:
    anchor = int(task.get("message_id") or 0) or None
    chat_id_key = int(task["chat_id"])
    job_key = str(task["id"])
    job = job_directory(CACHE_DIR, job_key)
    try:
        STATUS_BOARD.update_job(token, chat_id_key, job_key, "определяю формат...", force=True)
        as_document, custom_caption = classify_courier_send_options(str(task.get("text") or ""))
        STATUS_BOARD.update_job(token, chat_id_key, job_key, "скачиваю видео...", force=True)
        files = download_public_media(
            planned.url,
            job,
            max_filesize=max_filesize_arg(shutil.disk_usage(job).free),
            timeout_seconds=3 * 3600,
            prefer_mp4=not as_document,
            progress_callback=lambda msg: STATUS_BOARD.update_job(token, chat_id_key, job_key, msg),
        )
        if not files:
            raise RuntimeError("Загрузчик не вернул файл")
        source = max(files, key=lambda item: item.stat().st_size)
        owner_used = False
        owner_premium = False
        extra = policy_note
        if planned.as_owner:
            ready, premium, _detail = _probe_transport(require_user=True)
            if ready:
                owner_used = True
                owner_premium = premium
                if not premium:
                    extra = (
                        f"{extra} На личном аккаунте нет Premium, поэтому части по 1.9 ГБ."
                        if extra
                        else "На личном аккаунте нет Premium, поэтому части по 1.9 ГБ."
                    )
            else:
                planned = replace(planned, as_owner=False)
                fallback = "Личный аккаунт не подключён, поэтому отправляю от бота."
                extra = f"{extra} {fallback}".strip() if extra else fallback
        limit = part_limit_bytes(as_owner=owner_used, owner_premium=owner_premium)
        if not owner_used and source.stat().st_size > MAX_BOT_UPLOAD_BYTES:
            if not _probe_transport(require_user=False)[0]:
                limit = min(limit, MAX_BOT_UPLOAD_BYTES)
        STATUS_BOARD.update_job(token, chat_id_key, job_key, "готовлю части к отправке...", force=True)
        parts, playable = prepare_upload_parts(source, job, limit)
        resolved: int | None = None
        chat_id: int | str
        if planned.destination == "user":
            try:
                resolved = resolve_chat_id(token, planned.user_ref or "")
                chat_id = resolved
            except Exception as exc:
                if not owner_used or not planned.user_ref:
                    raise RuntimeError(
                        f"Пользователь {planned.user_ref} не запускал бота в ЛС, "
                        "поэтому бот не может написать первым. Добавь «от моего имени», "
                        "чтобы отправить с твоего аккаунта."
                    ) from exc
                chat_id = planned.user_ref
        else:
            chat_id = target_chat_id(planned, task, resolved)
        delivery = {**task, "chat_id": chat_id, "thread_id": None}
        same_chat = chat_id == int(task["chat_id"])
        for index, part in enumerate(parts, start=1):
            STATUS_BOARD.update_job(
                token, chat_id_key, job_key, f"загружаю в Telegram ({index}/{len(parts)})...", force=True
            )
            if len(parts) == 1:
                caption = custom_caption or ""
            else:
                base_cap = f"{custom_caption} · " if custom_caption else ""
                caption = f"{base_cap}часть {index}/{len(parts)}"
            _deliver_courier_part(
                token,
                delivery,
                part,
                reply_to_message_id=anchor if same_chat and index == 1 else None,
                caption=caption,
                as_video=playable and not as_document,
                require_user=owner_used,
            )
        note = delivery_note(
            file_size=source.stat().st_size,
            part_count=len(parts),
            part_limit=limit,
            owner_used=owner_used,
            destination=planned.destination,
            playable=playable and len(parts) > 1,
            extra=extra,
        )
        send_rich_html(token, task, note, anchor)
        _finish_courier(claimed_ids, task, note, "скачивание и отправка по прямой просьбе")
    except Exception as error:
        LOGGER.exception("Courier request failed for task %s", task.get("id"))
        if isinstance(error, subprocess.CalledProcessError):
            detail = error.stderr or error.stdout or str(error)
        else:
            detail = str(error)
        message = str(detail).strip().splitlines()[-1][:300] or "не получилось скачать файл"
        try:
            import html as html_lib

            send_rich_html(
                token,
                task,
                f"Не смог скачать или отправить: {html_lib.escape(message)}",
                anchor,
            )
        except Exception:
            LOGGER.warning("Courier error reply failed", exc_info=True)
        _finish_courier(claimed_ids, task, message, "ошибка скачивания или отправки")
    finally:
        STATUS_BOARD.finish_job(token, chat_id_key, job_key)
        remove_job(job)


def _handle_courier_request(
    token: str,
    task: dict[str, Any],
    unanswered: list[dict[str, Any]],
    claimed_ids: list[str],
) -> bool:
    """Download a public link asynchronously without blocking the rest of the queue."""
    found = request_from_messages(task, unanswered)
    if found is None:
        return False
    planned, policy_note = apply_sender_policy(
        found,
        sender_id=int(task.get("sender_id") or 0),
        owner_id=configured_owner_id(),
    )
    STATUS_BOARD.start_job(
        token,
        task,
        str(task["id"]),
        "Скачивание видео",
        "запуск в фоне...",
        send_rich_html,
    )
    _BG_EXECUTOR.submit(_execute_courier_job, token, task, planned, policy_note, claimed_ids)
    return True


def process_one(token: str) -> bool:
    task = claim_task()
    if task is None:
        return False

    # Small debounce if a group message just landed moments ago to catch rapid consecutive bubbles
    if int(task.get("chat_id") or 0) < 0 and not task.get("reply_to_is_bot") and not task.get("is_mention"):
        time.sleep(min(GROUP_DEBOUNCE_SECONDS, 4.0))

    task_id = str(task["id"])
    chat_id = int(task["chat_id"])
    is_group = chat_id < 0
    claimed_ids = [str(i) for i in (task.get("claimed_ids") or [task["id"]])]
    unanswered = collect_unanswered_messages(task)

    try:
        WORK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"task-{task_id}-", dir=WORK_DIR) as directory:
            work_dir = Path(directory)
            (work_dir / "outbox").mkdir(mode=0o700)

            if _handle_voice_admin_command(token, task, work_dir, claimed_ids):
                _schedule_drive_sync()
                return True

            if _handle_video_sticker_command(token, task, work_dir, claimed_ids):
                _schedule_drive_sync()
                return True

            if _handle_media_pack_command(token, task, work_dir, claimed_ids):
                _schedule_drive_sync()
                return True

            # 1. Read & transcribe incoming voice/audio messages FIRST and persist to DB/Drive!
            attachment = _transcribe_unanswered_audio(token, task, unanswered, work_dir)
            user_text = str(task.get("text") or "")

            primary_is_cover = is_singing_cover_request([task])
            recent_bot_covered = any(
                "[singing-cover" in str(item.get("text") or "")
                for item in (task.get("context") or [])[-3:]
            )
            cover_audio = (
                _find_cover_audio(
                    token,
                    task,
                    unanswered,
                    work_dir,
                    fallback_attachment=attachment,
                )
                if (primary_is_cover and not recent_bot_covered)
                else None
            )

            if cover_audio is not None:
                anchor_message_id = max(
                    int(item.get("message_id") or 0) for item in unanswered
                )
                message_ids, singing_voice = _send_singing_cover_reply(
                    token,
                    task,
                    cover_audio,
                    work_dir,
                    reply_to_message_id=anchor_message_id,
                )
                archive_text = (
                    f"[singing-cover voice={singing_voice} parts={len(message_ids)}]"
                )
                remote_queue(
                    "complete",
                    "--ids",
                    ",".join(claimed_ids),
                    "--response-base64",
                    encoded(archive_text),
                    "--flag",
                    "reply",
                    "--reason-base64",
                    encoded("полный singing-cover по исходному треку"),
                    "--answered-up-to",
                    str(anchor_message_id),
                    "--primary-id",
                    str(task["id"]),
                )
                _schedule_drive_sync()
                return True

            # 2. Download recent visual context attachments if needed and write UNLIMITED full-context.jsonl
            needs_visual = bool(
                attachment
                or IMAGE_REQUEST.search(user_text)
                or VISUAL_CONTEXT_REQUEST.search(user_text)
            )
            context_media = (
                [item for item in task.get("context", []) if item.get("photo_file_id")][-2:]
                if needs_visual
                else []
            )
            context_attachments: list[Path] = []
            for idx, item in enumerate(context_media, start=1):
                try:
                    context_attachments.append(
                        download_telegram_file(
                            token, str(item["photo_file_id"]), work_dir, f"context-{idx}"
                        )
                    )
                except Exception:
                    LOGGER.warning("Could not download context media %s", idx, exc_info=True)
            write_local_full_context(task, work_dir, tuple(context_attachments))

            if suppress_for_live_mute(task):
                remote_queue(
                    "complete",
                    "--ids",
                    ",".join(claimed_ids),
                    "--response-base64",
                    encoded("[[muted]]"),
                    "--flag",
                    "skip",
                    "--reason-base64",
                    encoded("группа на паузе (/mute)"),
                )
                _schedule_drive_sync()
                return True

            if _handle_courier_request(token, task, unanswered, claimed_ids):
                _schedule_drive_sync()
                return True

            if _handle_pending_image_search(token, task, work_dir, claimed_ids):
                _schedule_drive_sync()
                return True

            # 3. Trigger evaluation: model reads every message and sets its own reply/skip flag
            decision = evaluate_trigger(task, work_dir, unanswered=unanswered)
            LOGGER.info(
                "Trigger decision chat=%s task=%s flag=%s targets=%s reason=%r",
                chat_id,
                task_id,
                decision.flag,
                decision.target_message_ids,
                decision.reason,
            )

            if not decision.should_reply:
                remote_queue(
                    "complete",
                    "--ids",
                    ",".join(claimed_ids),
                    "--response-base64",
                    encoded("[[skip]]"),
                    "--flag",
                    "skip",
                    "--reason-base64",
                    encoded(decision.reason),
                )
                _schedule_drive_sync()
                return True

            # 4. Generate ONE consolidated spoken reply covering the triggered messages
            send_chat_action(token, task, "record_voice")
            STATUS_BOARD.start_job(
                token,
                task,
                str(task_id),
                "Обработка запроса",
                "думаю...",
                send_rich_html,
            )
            try:
                raw_reply = _ask_gemini_reply(
                    task,
                    decision=decision,
                    unanswered=unanswered,
                    work_dir=work_dir,
                    attachment=attachment,
                    context_attachments=tuple(context_attachments),
                )
            except Exception:
                STATUS_BOARD.finish_job(token, chat_id, str(task_id))
                raise

            if raw_reply == "[[skip]]" and not decision.explicit:
                STATUS_BOARD.finish_job(token, chat_id, str(task_id))
                remote_queue(
                    "complete",
                    "--ids",
                    ",".join(claimed_ids),
                    "--response-base64",
                    encoded("[[skip]]"),
                    "--flag",
                    "skip",
                    "--reason-base64",
                    encoded("модель пропустила на этапе генерации ответа"),
                )
                _schedule_drive_sync()
                return True

            parsed = parse_agent_response(raw_reply or "Слушаю, я на связи.", work_dir)
            if parsed.singing_cover:
                llm_cover_audio = _find_cover_audio(
                    token,
                    task,
                    unanswered,
                    work_dir,
                    target_mid=parsed.singing_cover_message_id,
                    fallback_attachment=attachment,
                )
                if llm_cover_audio is not None:
                    anchor_message_id = max(
                        int(item.get("message_id") or 0) for item in unanswered
                    )
                    message_ids, singing_voice = _send_singing_cover_reply(
                        token,
                        task,
                        llm_cover_audio,
                        work_dir,
                        reply_to_message_id=anchor_message_id,
                    )
                    archive_text = (
                        f"[singing-cover voice={singing_voice} parts={len(message_ids)}]"
                    )
                    remote_queue(
                        "complete",
                        "--ids",
                        ",".join(claimed_ids),
                        "--response-base64",
                        encoded(archive_text),
                        "--flag",
                        "reply",
                        "--reason-base64",
                        encoded("модель запросила singing-cover по треку"),
                        "--answered-up-to",
                        str(anchor_message_id),
                        "--primary-id",
                        str(task["id"]),
                    )
                    _schedule_drive_sync()
                    return True
            if suppress_for_live_mute(task):
                remote_queue(
                    "complete",
                    "--ids",
                    ",".join(claimed_ids),
                    "--response-base64",
                    encoded("[[muted]]"),
                    "--flag",
                    "skip",
                    "--reason-base64",
                    encoded("группа переведена на паузу"),
                )
                _schedule_drive_sync()
                return True

            # 5. Execute optional media/delete actions before sending the voice reply
            generated_photo: Path | None = None
            downloaded_files: tuple[Path, ...] = ()
            copied_group_message_id: int | None = None

            outbox = work_dir / "outbox"
            for p in sorted(outbox.glob("*")):
                if p.is_file() and p.stat().st_size > 0:
                    if p.suffix.lower() in PHOTO_SUFFIXES and p not in parsed.photos and "sticker" not in p.name.lower():
                        parsed = replace(parsed, photos=(*parsed.photos, p))
                    elif p.suffix.lower() in (VIDEO_SUFFIXES | AUDIO_SUFFIXES | {".pdf", ".zip", ".webp"}) and p not in downloaded_files:
                        downloaded_files = (*downloaded_files, p)
                        save_chat_video(task, p)
                        archive_on_drive(
                            p,
                            task,
                            category="montages" if p.suffix.lower() in VIDEO_SUFFIXES else "downloads",
                            stable_key=f"outbox:{task_id}:{p.name}",
                        )

            if parsed.image_prompt:
                try:
                    generated_photo = generate_image(parsed.image_prompt, work_dir)
                    archive_on_drive(
                        generated_photo,
                        task,
                        category="generated",
                        stable_key=f"generated:{task_id}",
                    )
                except Exception as exc:
                    LOGGER.warning("Image generation failed for task %s: %s", task_id, exc)

            pending_image_question_asked = False
            searched_photos: tuple[Path, ...] = ()
            if parsed.image_search_query:
                task_lower = str(task.get("text") or "").lower()
                make_sticker = parsed.make_sticker or bool(
                    re.search(r"\bстикер(?:пак|а|ы|ов)?\b", task_lower)
                )
                make_emoji = parsed.make_emoji or bool(
                    re.search(r"\bэмодзи(?:пак|а|ов|ков)?\b", task_lower)
                )
                send_photos_to_chat = not (make_sticker or make_emoji)
                if parsed.image_search_count >= CONFIRM_THRESHOLD:
                    q_text = (
                        f"Реально? Найти и отправить {parsed.image_search_count} фото?"
                        if send_photos_to_chat
                        else f"Реально? Скачать {parsed.image_search_count} фото и собрать паки?"
                    )
                    q_mid = send_rich_html(
                        token,
                        task,
                        q_text,
                        int(task["message_id"]),
                    )
                    save_pending_image_search(
                        PendingImageSearch(
                            chat_id=chat_id,
                            sender_id=int(task.get("sender_id") or 0),
                            query=parsed.image_search_query,
                            count=parsed.image_search_count,
                            pinterest_only=parsed.image_search_pinterest,
                            question_message_id=q_mid,
                            created_at=time.time(),
                            also_make_sticker=make_sticker,
                            also_make_emoji=make_emoji,
                            pack_title=parsed.sticker_pack_title or parsed.emoji_pack_title,
                            send_to_chat=send_photos_to_chat,
                        )
                    )
                    pending_image_question_asked = True
                else:
                    try:
                        searched_photos = run_image_search_delivery(
                            token,
                            task,
                            query=parsed.image_search_query,
                            count=parsed.image_search_count,
                            pinterest_only=parsed.image_search_pinterest,
                            work_dir=work_dir,
                            reply_to_message_id=int(task["message_id"]),
                            send_html_fn=send_rich_html,
                            send_to_chat=send_photos_to_chat,
                        )
                    except Exception as exc:
                        LOGGER.warning("Image search failed for task %s: %s", task_id, exc)

            if parsed.download_url:
                download_dir = job_directory(CACHE_DIR, f"llm-{task_id}")
                remove_job(download_dir)
                download_dir = job_directory(CACHE_DIR, f"llm-{task_id}")
                try:
                    budget = max_filesize_arg(shutil.disk_usage(download_dir).free)
                except RuntimeError:
                    budget = "4G"
                downloaded_files = download_public_media(
                    parsed.download_url,
                    download_dir,
                    max_filesize=budget,
                    timeout_seconds=3 * 3600,
                )
                for index, path in enumerate(downloaded_files, start=1):
                    save_chat_video(task, path)
                    if path.stat().st_size <= 200 * 1024 * 1024:
                        archive_on_drive(
                            path,
                            task,
                            category="downloads",
                            stable_key=f"download:{task_id}:{index}:{parsed.download_url}",
                        )

            if (parsed.make_sticker or parsed.make_emoji or parsed.cutout_photo) and not any(
                "sticker" in p.name.lower() or p.suffix.lower() in (".webp", ".webm") for p in downloaded_files
            ):
                import hashlib

                sticker_sources: list[Path] = []
                seen_hashes: set[str] = set()

                def _add_sticker_src(p: Path) -> None:
                    if not p.is_file() or p.suffix.lower() not in (PHOTO_SUFFIXES | VIDEO_SUFFIXES):
                        return
                    try:
                        digest = hashlib.sha256(p.read_bytes()).hexdigest()
                    except Exception:
                        digest = str(p)
                    if digest in seen_hashes:
                        return
                    seen_hashes.add(digest)
                    sticker_sources.append(p)

                if attachment is not None:
                    _add_sticker_src(attachment)
                for sp in searched_photos:
                    _add_sticker_src(sp)
                seen_fids: set[str] = {str(task.get("photo_file_id") or "")}
                for u_idx, u_item in enumerate(unanswered):
                    fid = str(u_item.get("photo_file_id") or "")
                    if not fid or fid in seen_fids:
                        continue
                    u_txt = str(u_item.get("text") or "").lower()
                    if any(m in u_txt for m in ("аудиотрек", "голосовое", "видеосообщение")):
                        continue
                    seen_fids.add(fid)
                    try:
                        dl = download_telegram_file(token, fid, work_dir, f"sticker-src-{u_idx}")
                        _add_sticker_src(dl)
                    except Exception:
                        LOGGER.warning("Could not download batch sticker photo %s", u_idx)
                    if len(sticker_sources) >= 10:
                        break
                is_pack_request = bool(parsed.sticker_pack_title or parsed.emoji_pack_title)
                if context_attachments and (not sticker_sources or (is_pack_request and len(sticker_sources) < 10)):
                    for ctx_p in context_attachments:
                        _add_sticker_src(ctx_p)
                        if len(sticker_sources) >= 10:
                            break

                created_stickers: list[Path] = []
                for s_idx, source_media in enumerate(sticker_sources, start=1):
                    is_vid = source_media.suffix.lower() in VIDEO_SUFFIXES
                    prefix = "emoji" if parsed.make_emoji else "sticker"
                    out_sticker = work_dir / "outbox" / (
                        f"{prefix}_{task_id}_{s_idx}.webm" if is_vid else f"{prefix}_{task_id}_{s_idx}.webp"
                    )
                    try:
                        if is_vid:
                            make_video_sticker_or_emoji_webm(
                                source_media,
                                out_sticker,
                                is_emoji=parsed.make_emoji,
                                time_range=parsed.sticker_range,
                            )
                        else:
                            make_clean_sticker_webp(
                                source_media,
                                out_sticker,
                                max_dim=100 if parsed.make_emoji else 512,
                                margin=6 if parsed.make_emoji else 20,
                                cutout=parsed.cutout_photo,
                            )
                        if out_sticker.is_file():
                            created_stickers.append(out_sticker)
                            archive_on_drive(
                                out_sticker, task, category="stickers", stable_key=f"{prefix}:{task_id}:{s_idx}"
                            )
                    except Exception:
                        LOGGER.exception("Sticker/emoji creation failed for task %s item %s", task_id, s_idx)

                pack_title = parsed.emoji_pack_title or parsed.sticker_pack_title
                if pack_title and created_stickers:
                    try:
                        from tg_bot.telegram_api import create_sticker_set
                        pack_url = create_sticker_set(
                            token,
                            user_id=int(task["sender_id"]),
                            title=pack_title,
                            sticker_paths=created_stickers,
                            is_emoji=bool(parsed.emoji_pack_title),
                        )
                        parsed = type(parsed)(
                            **{
                                **parsed.__dict__,
                                "text": f"📦 <a href=\"{pack_url}\">{pack_title}</a> ({len(created_stickers)} шт.)",
                                "rich_text": True,
                            }
                        )
                    except Exception:
                        LOGGER.exception("create_sticker_set failed for task %s", task_id)
                        downloaded_files = (*downloaded_files, *created_stickers)
                else:
                    downloaded_files = (*downloaded_files, *created_stickers)

            if parsed.make_gif and not any(
                "anim" in p.name.lower() or p.suffix.lower() == ".gif" for p in downloaded_files
            ):
                source_video = attachment or (context_attachments[0] if context_attachments else None)
                if source_video:
                    out_anim = work_dir / "outbox" / f"anim_{task_id}.mp4"
                    try:
                        run_sticker_or_gif(source_video, out_anim, "gif")
                        if out_anim.is_file():
                            downloaded_files = (*downloaded_files, out_anim)
                            archive_on_drive(
                                out_anim, task, category="animations", stable_key=f"animation:{task_id}"
                            )
                    except Exception:
                        LOGGER.exception("GIF creation failed for task %s", task_id)

            if parsed.montage_video and not any(
                p.suffix.lower() in VIDEO_SUFFIXES
                and "sticker" not in p.name.lower()
                and "anim" not in p.name.lower()
                for p in downloaded_files
            ):
                source_video = attachment if (attachment and attachment.suffix.lower() in VIDEO_SUFFIXES) else None
                style = parsed.montage_style or "auto"
                hook = parsed.montage_hook or ""
                if not source_video:
                    source_video, r_style, r_hook = find_source_video(task, parsed.montage_target, work_dir)
                    style = parsed.montage_style or r_style or "auto"
                    hook = parsed.montage_hook or r_hook or ""
                if source_video:
                    out_montage = work_dir / "outbox" / f"montage_{task_id}.mp4"
                    try:
                        run_montage(source_video, out_montage, hook, style)
                        if out_montage.is_file():
                            downloaded_files = (*downloaded_files, out_montage)
                            save_chat_video(task, out_montage)
                            archive_on_drive(
                                out_montage, task, category="montages", stable_key=f"montage:{task_id}"
                            )
                    except Exception:
                        LOGGER.exception("Montage failed for task %s", task_id)

            if parsed.copy_current_to_group:
                copied_group_message_id = copy_current_message_to_group(token, task)

            if parsed.delete_all_bot_messages:
                if delete_bot_messages(chat_id, count=None, token=token):
                    from tg_bot.queue_db import mark_responses_deleted
                    mark_responses_deleted(chat_id, count=None)
                    _schedule_drive_sync(force=True)
            elif parsed.delete_previous:
                if delete_bot_messages(chat_id, count=1, token=token):
                    from tg_bot.queue_db import mark_responses_deleted
                    mark_responses_deleted(chat_id, count=1)
                    _schedule_drive_sync(force=True)

            if pending_image_question_asked:
                STATUS_BOARD.finish_job(token, chat_id, str(task_id))
                _finish_courier(
                    claimed_ids,
                    task,
                    f"Реально? Найти и отправить {parsed.image_search_count} фото?",
                    "запрос подтверждения массовой отправки фото",
                )
                _schedule_drive_sync()
                return True

            # 6. Deliver exclusively as a Telegram VOICE message (+ optional requested media attachments)
            STATUS_BOARD.update_job(token, chat_id, str(task_id), "отправляю ответ...", force=True)
            anchor_msg_id = (
                max(decision.target_message_ids)
                if decision.target_message_ids
                else int(task["message_id"])
            )
            if parsed.rich_text:
                voice_msg_id, spoken_transcript = _send_rich_reply(
                    token,
                    task,
                    parsed.text,
                    work_dir,
                    reply_to_message_id=anchor_msg_id,
                )
            else:
                voice_msg_id, spoken_transcript = _send_voice_reply(
                    token,
                    task,
                    parsed.text,
                    work_dir,
                    reply_to_message_id=anchor_msg_id,
                    emotion=parsed.emotion,
                    camera=parsed.camera,
                )

            outgoing_photos = (
                (*parsed.photos, generated_photo)
                if generated_photo is not None
                else parsed.photos
            )
            for p in outgoing_photos:
                if p.suffix.lower() == ".webp" or "sticker" in p.name.lower():
                    send_sticker(token, task, p, voice_msg_id)
                else:
                    send_photo(token, task, p, voice_msg_id)

            delivery_task = task
            delivery_reply_id: int | None = voice_msg_id
            if parsed.download_to_group:
                target_group = int(task.get("configured_group_id") or -1003800116774)
                if target_group >= 0:
                    raise RuntimeError("Configured target group is missing")
                delivery_task = {**task, "chat_id": target_group, "thread_id": None}
                delivery_reply_id = None

            for path in downloaded_files:
                sfx = path.suffix.lower()
                name_lower = path.name.lower()
                if sfx == ".webp" or "sticker" in name_lower:
                    send_sticker(token, delivery_task, path, delivery_reply_id)
                elif sfx == ".gif" or (sfx == ".mp4" and "anim" in name_lower):
                    send_animation(token, delivery_task, path, delivery_reply_id)
                elif path.stat().st_size <= MAX_BOT_UPLOAD_BYTES and sfx in VIDEO_SUFFIXES:
                    send_video(token, delivery_task, path, delivery_reply_id)
                elif path.stat().st_size <= MAX_BOT_UPLOAD_BYTES:
                    send_document(token, delivery_task, path, delivery_reply_id)
                else:
                    pieces, playable = prepare_upload_parts(
                        path, path.parent / f"parts-{path.stem}", part_limit_bytes(as_owner=False, owner_premium=False)
                    )
                    for index, piece in enumerate(pieces, start=1):
                        _deliver_courier_part(
                            token,
                            delivery_task,
                            piece,
                            reply_to_message_id=delivery_reply_id if index == 1 else None,
                            caption=None if len(pieces) == 1 else f"{path.name} · часть {index}/{len(pieces)}",
                            as_video=playable,
                            require_user=False,
                        )
            if parsed.download_url:
                remove_job(job_directory(CACHE_DIR, f"llm-{task_id}"))

            archive_text = spoken_transcript
            photo_count = len(outgoing_photos)
            if photo_count:
                archive_text += f"\n[photos:{photo_count}]"
            if downloaded_files:
                archive_text += f"\n[downloads:{len(downloaded_files)}]"
            if copied_group_message_id is not None:
                archive_text += f"\n[copied-to-group:{copied_group_message_id}]"

            STATUS_BOARD.finish_job(token, chat_id, str(task_id))
            answered_watermark = max(
                int(task["message_id"]),
                max(decision.target_message_ids) if decision.target_message_ids else 0,
            )
            remote_queue(
                "complete",
                "--ids",
                ",".join(claimed_ids),
                "--response-base64",
                encoded(archive_text),
                "--flag",
                "reply",
                "--reason-base64",
                encoded(decision.reason),
                "--answered-up-to",
                str(answered_watermark),
                "--primary-id",
                str(task["id"]),
            )
            _schedule_drive_sync()
            return True

    except Exception as error:
        if "chat_id" in locals() and "task_id" in locals():
            STATUS_BOARD.finish_job(token, int(chat_id), str(task_id))
        LOGGER.exception("Task %s failed", task_id)
        remote_queue("retry", "--ids", ",".join(claimed_ids), "--error-base64", encoded(str(error)))
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Voice-first Gemini Telegram worker")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    token = read_token()
    STATUS_BOARD.cleanup_stale(token, -1003800116774)
    recovered = remote_queue("recover-processing")
    LOGGER.info("Startup processing-task recovery: %s", recovered.strip())
    next_context_sync = 0.0
    while True:
        if time.monotonic() >= next_context_sync:
            _schedule_drive_sync()
            next_context_sync = time.monotonic() + DRIVE_SYNC_INTERVAL_SECONDS
        try:
            handled = process_one(token)
        except Exception:
            LOGGER.exception("Queue poll failed; retrying without restarting the worker")
            handled = False
        if args.once:
            return
        if not handled:
            time.sleep(max(2, args.interval))


if __name__ == "__main__":
    main()
