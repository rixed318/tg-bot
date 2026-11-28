#!/usr/bin/env python3
"""Standalone Telegram ingress with structured /commands inline control panel."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import time
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatMemberStatus, ChatType, MessageEntityType
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

try:
    from tg_bot.queue_db import (
        enqueue,
        add_media_pack_item,
        clear_pending_media_action,
        create_media_pack_batch,
        get_bot_settings,
        get_pending_media_action,
        get_active_media_pack_batch,
        get_media_pack_batch,
        get_group,
        is_muted,
        remember_message,
        remember_participant,
        save_pending_media_action,
        set_media_pack_ranges,
        set_media_pack_status,
        set_bot_setting,
        set_group,
        set_muted,
    )
except ImportError:
    from joke_bot_queue import (
        enqueue,
        add_media_pack_item,
        clear_pending_media_action,
        create_media_pack_batch,
        get_bot_settings,
        get_pending_media_action,
        get_active_media_pack_batch,
        get_media_pack_batch,
        get_group,
        is_muted,
        remember_message,
        remember_participant,
        save_pending_media_action,
        set_media_pack_ranges,
        set_media_pack_status,
        set_bot_setting,
        set_group,
        set_muted,
    )

LOGGER = logging.getLogger("rixed-joke-bot")
_LOCAL_BOT_API = os.environ.get("TG_BOT_API_BASE", "https://api.telegram.org").rstrip("/") != "https://api.telegram.org"
_MAX_INCOMING_BYTES = int(os.environ.get("TG_BOT_MAX_INCOMING_MB", "1024" if _LOCAL_BOT_API else "20")) * 1024 * 1024

CHARACTER_CATALOG: list[tuple[str, str]] = [
    ("default", "Тау бао"),
    ("anya", "Аня"),
    ("artem", "Артём"),
    ("karina", "Карина"),
    ("ksyusha", "Ксюша"),
    ("katya", "Катя"),
    ("nikita", "Никита"),
    ("veronika", "Вероника"),
    ("liza", "Лиза"),
    ("serezha", "Серёжа"),
    ("alena", "Алёна (бывшая)"),
    ("fedya", "Федя"),
    ("ruslan", "Руслан"),
    ("choknutiy", "Чокнутый"),
    ("kaneki", "Канеки"),
    ("haldina", "Халдина"),
    ("arsen", "Арсен Маркарян"),
    ("demon", "Демон"),
    ("custom", "Свой голос"),
]

AI_MODELS: list[tuple[str, str]] = [
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("grok-4.7", "Grok 4.7"),
    ("grok-4.7-build-fast", "Grok 4.7 Fast"),
    ("grok-4.6", "Grok 4.6"),
]


def _label_for(catalog: list[tuple[str, str]], key: str, fallback: str) -> str:
    for cid, label in catalog:
        if cid == key:
            return label
    return fallback


def _build_main_panel() -> tuple[str, InlineKeyboardMarkup]:
    settings = get_bot_settings()
    muted = settings.get("muted") == "1"
    voice = settings.get("voice_profile", "default")
    persona = settings.get("persona", "default")
    ai_model = settings.get("ai_model", "gemini-4-hydrogen-high")
    avatar_on = settings.get("avatar_enabled", "1") == "1"
    speech_display = settings.get("speech_display", "quality")
    funny_on = speech_display == "funny"

    status_line = "🔇 На паузе (только слушает)" if muted else "🔊 Активен (отвечает в чате)"
    fmt_line = "🎬 Кружочки-аватары" if avatar_on else "🎙 Только голосовые (ГС)"
    display_line = "🤪 Ржачный" if funny_on else "✨ Обычный (качественный)"
    account_line = "🤖 Бот + Premium-функции владельца"

    text = (
        "⚙️ <b>Панель управления ботом</b>\n\n"
        f"• Режим: <b>{status_line}</b>\n"
        f"• Голос: <b>{_label_for(CHARACTER_CATALOG, voice, voice)}</b>\n"
        f"• Поведение: <b>{_label_for(CHARACTER_CATALOG, persona, persona)}</b>\n"
        f"• ИИ-модель: <b>{_label_for(AI_MODELS, ai_model, ai_model)}</b>\n"
        f"• Формат: <b>{fmt_line}</b>\n"
        f"• Отображение речи: <b>{display_line}</b>\n"
        f"• Отправка: <b>{account_line}</b>"
    )
    mute_btn = (
        InlineKeyboardButton(text="🔊 Включить (Unmute)", callback_data="cmd:mute:0")
        if muted
        else InlineKeyboardButton(text="🔇 Пауза (Mute)", callback_data="cmd:mute:1")
    )
    fmt_btn = InlineKeyboardButton(
        text="🎬 Формат: Кружочки" if avatar_on else "🎙 Формат: ГС",
        callback_data=f"cmd:avatar:{'0' if avatar_on else '1'}",
    )
    display_btn = InlineKeyboardButton(
        text="🎭 Отображение речи: Ржачный" if funny_on else "🎭 Отображение речи: Обычный",
        callback_data=f"cmd:speech_display:{'quality' if funny_on else 'funny'}",
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [mute_btn, fmt_btn],
            [display_btn],
            [
                InlineKeyboardButton(text="🎙 Голос", callback_data="cmd:menu:voice"),
                InlineKeyboardButton(text="🧠 Поведение", callback_data="cmd:menu:persona"),
            ],
            [
                InlineKeyboardButton(text="👗 Визуал", callback_data="cmd:menu:visual"),
                InlineKeyboardButton(text="🤖 Модель ИИ", callback_data="cmd:menu:ai"),
            ],
            [
                InlineKeyboardButton(text="🎮 Игры и рекорды", callback_data="cmd:menu:games"),
                InlineKeyboardButton(text="✖️ Закрыть", callback_data="cmd:close"),
            ],
        ]
    )
    return text, kb


def _build_grid_panel(
    title: str, items: list[tuple[str, str]], active_key: str, prefix: str
) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for cid, label in items:
        mark = "✅ " if cid == active_key else ""
        pair.append(InlineKeyboardButton(text=f"{mark}{label}", callback_data=f"{prefix}:{cid}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="cmd:home")])
    return title, InlineKeyboardMarkup(inline_keyboard=rows)


async def is_admin(message: Message, bot: Bot) -> bool:
    if message.from_user is None:
        return False
    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}


async def _get_chat_member_status(bot: Bot, chat_id: int, user_id: int) -> str:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        raw = getattr(member.status, "value", member.status)
        return str(raw).lower()
    except Exception:
        url = bot.session.api.api_url(bot.token, "getChatMember")
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                data={"chat_id": str(chat_id), "user_id": str(user_id)},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                payload = await resp.json(content_type=None)
        if not payload.get("ok"):
            return ""
        return str((payload.get("result") or {}).get("status") or "").lower()


async def is_configured_group_member(bot: Bot, user_id: int) -> bool:
    configured = get_group()
    if not configured:
        return False
    status = await _get_chat_member_status(bot, configured[0], user_id)
    return status in {
        ChatMemberStatus.MEMBER.value,
        ChatMemberStatus.ADMINISTRATOR.value,
        ChatMemberStatus.CREATOR.value,
        ChatMemberStatus.RESTRICTED.value,
    }


async def is_configured_group_admin(bot: Bot, user_id: int) -> bool:
    configured = get_group()
    if not configured:
        return False
    status = await _get_chat_member_status(bot, configured[0], user_id)
    return status in {ChatMemberStatus.ADMINISTRATOR.value, ChatMemberStatus.CREATOR.value}


def _extract_attachment(message: Message) -> tuple[str | None, str | None]:
    if message.photo:
        return message.photo[-1].file_id, "фотография"
    if message.audio:
        fid = message.audio.file_id if (message.audio.file_size or 0) <= _MAX_INCOMING_BYTES else None
        return fid, "аудиотрек"
    if message.voice:
        return message.voice.file_id, "голосовое сообщение"
    if message.video_note:
        fid = (
            message.video_note.file_id
            if (message.video_note.file_size or 0) <= _MAX_INCOMING_BYTES
            else None
        )
        return fid, "видеосообщение"
    if message.video:
        fid = message.video.file_id if (message.video.file_size or 0) <= _MAX_INCOMING_BYTES else None
        return fid, "видео"
    if message.animation:
        return None, "анимация/GIF"
    if (
        message.document
        and (message.document.mime_type or "").startswith("image/")
        and (message.document.file_size or 0) <= 10 * 1024 * 1024
    ):
        return message.document.file_id, "изображение-файл"
    if message.document:
        return None, "документ/файл"
    return None, None


def _has_bot_mention(message: Message, bot_username: str | None) -> bool:
    if not bot_username:
        return False
    target = f"@{bot_username.lower()}"
    raw_text = message.text or message.caption or ""
    if target in raw_text.lower():
        return True
    entities = message.entities or message.caption_entities or []
    for entity in entities:
        if entity.type == MessageEntityType.MENTION:
            fragment = raw_text[entity.offset : entity.offset + entity.length].lower()
            if fragment == target:
                return True
    return False


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is missing")
    bot_api_base = os.environ.get("TG_BOT_API_BASE", "https://api.telegram.org").rstrip("/")
    if bot_api_base == "https://api.telegram.org":
        bot = Bot(token)
    else:
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(bot_api_base, is_local=True)
        )
        bot = Bot(token, session=session)
    me = await bot.get_me()
    # Keep slash menu clean: /commands opens the full structured inline panel.
    await bot.set_my_commands(
        [
            BotCommand(command="commands", description="Панель управления (голос, характер, ИИ, мут)"),
            BotCommand(command="games", description="Все игры и мини-приложения"),
            BotCommand(command="setup", description="Привязать группу"),
            BotCommand(command="start", description="Личный диалог с ботом"),
        ]
    )
    router = Router(name="joke-gemini-bot")
    pack_finalize_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}

    try:
        from tg_bot.media_pack_flow import (
            assign_ranges_from_reply,
            format_range_request,
            is_pack_request,
            long_video_items,
            pack_kind_from_text,
            pack_title_from_text,
        )
    except ImportError:  # standalone VPS deployment
        from joke_bot_media_pack_flow import (
            assign_ranges_from_reply,
            format_range_request,
            is_pack_request,
            long_video_items,
            pack_kind_from_text,
            pack_title_from_text,
        )

    async def _queue_finished_media_pack(
        batch: dict[str, Any], *, message_id: int, sender_name: str
    ) -> None:
        set_media_pack_status(int(batch["id"]), "queued")
        enqueue(
            chat_id=int(batch["chat_id"]),
            thread_id=batch.get("thread_id"),
            message_id=message_id,
            reply_to_message_id=message_id,
            sender_id=int(batch["sender_id"]),
            sender_name=sender_name,
            text=f"__MEDIA_PACK__:{batch['id']}",
            reply_context="Создание собранного медиапака",
            photo_file_id=None,
            reply_to_is_bot=True,
            is_mention=True,
        )

    async def _finalize_media_pack(
        batch_id: int,
        *,
        anchor_message_id: int,
        sender_name: str,
        delay: float = 4.0,
    ) -> None:
        if delay:
            await asyncio.sleep(delay)
        batch = get_media_pack_batch(batch_id)
        if not batch or batch.get("status") not in ("collecting", "awaiting_ranges"):
            return
        items = list(batch.get("items") or [])
        if not items:
            await bot.send_message(
                int(batch["chat_id"]),
                "Пришли до 100 фотографий или видео для пака. Можно несколькими альбомами.",
                reply_to_message_id=anchor_message_id,
                message_thread_id=batch.get("thread_id"),
            )
            return
        long_items = long_video_items(items)
        if long_items:
            set_media_pack_status(batch_id, "awaiting_ranges")
            await bot.send_message(
                int(batch["chat_id"]),
                format_range_request(items),
                parse_mode="HTML",
                reply_to_message_id=anchor_message_id,
                message_thread_id=batch.get("thread_id"),
            )
            return
        await _queue_finished_media_pack(
            batch, message_id=anchor_message_id, sender_name=sender_name
        )

    def _schedule_media_pack_finalize(batch_id: int, message: Message) -> None:
        assert message.from_user is not None
        key = (message.chat.id, message.from_user.id)
        previous = pack_finalize_tasks.pop(key, None)
        if previous and not previous.done():
            previous.cancel()
        task = asyncio.create_task(
            _finalize_media_pack(
                batch_id,
                anchor_message_id=message.message_id,
                sender_name=message.from_user.full_name,
            )
        )
        pack_finalize_tasks[key] = task

    @router.message(Command("commands"))
    async def commands_panel(message: Message) -> None:
        if message.from_user is None:
            return
        configured = get_group()
        in_group = bool(configured and message.chat.id == configured[0])
        in_private = message.chat.type == ChatType.PRIVATE
        if not in_group and not in_private:
            return
        if not await is_configured_group_admin(bot, message.from_user.id):
            await message.answer("Панель управления доступна только администратору группы.")
            return
        text, kb = _build_main_panel()
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @router.callback_query(F.data.startswith("cmd:"))
    async def handle_panel_callback(callback: CallbackQuery) -> None:
        if callback.from_user is None or callback.message is None:
            return
        data = callback.data or ""
        is_public_game = data.startswith("cmd:game:") or data == "cmd:menu:games"
        if not is_public_game and not await is_configured_group_admin(bot, callback.from_user.id):
            await callback.answer("Только для администраторов группы.", show_alert=True)
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else "home"

        if action == "close":
            await callback.message.delete()
            await callback.answer()
            return
        if action == "mute" and len(parts) > 2:
            set_muted(parts[2] == "1")
            await callback.answer("Пауза включена" if parts[2] == "1" else "Бот активен")
        elif action == "avatar" and len(parts) > 2:
            set_bot_setting("avatar_enabled", "1" if parts[2] == "1" else "0")
            await callback.answer("Режим кружочков" if parts[2] == "1" else "Только ГС")
        elif action == "speech_display" and len(parts) > 2:
            mode = "funny" if parts[2] == "funny" else "quality"
            set_bot_setting("speech_display", mode)
            await callback.answer("Отображение речи: Ржачный" if mode == "funny" else "Отображение речи: Обычный")
        elif action == "delmsg":
            await callback.answer()
            if callback.message:
                try:
                    await callback.message.delete()
                except Exception:
                    pass
            return
        elif action == "previewvisual":
            settings = get_bot_settings()
            persona = settings.get("persona", "default")
            mode = settings.get("speech_display", "quality")
            roots = [
                Path("/opt/rixed-joke-bot/avatars_preview"),
                Path(__file__).resolve().parents[2] / "voices" / "avatars",
            ]
            preview_path: Path | None = None
            names = [persona] if persona and persona != "default" else ["anya", "default"]
            for root in roots:
                for nm in names:
                    if mode not in ("quality", "default", "normal"):
                        cand = root / f"{nm}_{mode}" / "neutral_closed.png"
                        if cand.is_file():
                            preview_path = cand
                            break
                    cand = root / nm / "neutral_closed.png"
                    if cand.is_file():
                        preview_path = cand
                        break
                if preview_path:
                    break
            if not preview_path:
                await callback.answer("Превью для этого образа пока нет", show_alert=True)
                return
            await callback.answer("Отправляю превью...")
            if callback.message:
                hide_kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🗑 Скрыть превью", callback_data="cmd:delmsg")]]
                )
                await callback.message.answer_photo(
                    FSInputFile(preview_path),
                    caption=f"👀 <b>Превью образа:</b> {persona} ({mode})",
                    parse_mode="HTML",
                    reply_markup=hide_kb,
                )
            return
        elif action == "setvisual" and len(parts) > 2:
            mode = parts[2] if parts[2] in ("quality", "street", "cyber", "cozy", "buns", "beach", "panama", "funny") else "quality"
            set_bot_setting("speech_display", mode)
            labels = {
                "quality": "Визуал: Обычный (2D)",
                "street": "Визуал: Streetwear (2D)",
                "cyber": "Визуал: Cyberpunk (2D)",
                "cozy": "Визуал: Cozy (2D)",
                "buns": "Визуал: Пучки (2D)",
                "beach": "Визуал: Купальник (2D)",
                "panama": "Визуал: Панама (2D)",
                "funny": "Визуал: Ржачный",
            }
            await callback.answer(labels[mode])
            action = "menu"
            parts = ["cmd", "menu", "visual"]
        elif action == "setvoice" and len(parts) > 2:
            cid = parts[2]
            set_bot_setting("voice_profile", cid)
            await callback.answer(f"Голос: {_label_for(CHARACTER_CATALOG, cid, cid)}")
        elif action == "setpersona" and len(parts) > 2:
            cid = parts[2]
            set_bot_setting("persona", cid)
            await callback.answer(f"Поведение: {_label_for(CHARACTER_CATALOG, cid, cid)}")
        elif action == "setai" and len(parts) > 2:
            mid = parts[2]
            set_bot_setting("ai_model", mid)
            await callback.answer(f"ИИ: {_label_for(AI_MODELS, mid, mid)}")
        elif action == "game" and len(parts) > 2 and parts[2] == "refresh":
            await _fetch_tg_games_catalog(force=True)
            await callback.answer("Каталог tg-games обновлён!")
            action = "menu"
            parts = ["cmd", "menu", "games"]
        elif action == "game" and len(parts) > 2:
            subgame = parts[2]
            arg = parts[3] if len(parts) > 3 else ""
            try:
                from tg_bot import games as gmod
            except ImportError:
                import joke_bot_games as gmod
            u = callback.from_user
            cid = callback.message.chat.id if callback.message else u.id
            uname = u.username or ""
            dname = u.full_name or str(u.id)

            if subgame == "widget" and arg:
                raw_url = f"https://raw.githubusercontent.com/{TG_GAMES_REPO}/main/{arg}/widget.html"
                async with aiohttp.ClientSession() as sess:
                    async with sess.get(raw_url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        if resp.status != 200:
                            await callback.answer("Файл widget.html не найден", show_alert=True)
                            return
                        html_body = await resp.text()
                    api_url = f"{bot_api_base}/bot{bot.token}/sendWidget"
                    async with sess.post(
                        api_url,
                        json={"chat_id": cid, "html": html_body},
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as wresp:
                        wdata = await wresp.json()
                if wdata.get("ok"):
                    await callback.answer("⚡ Виджет отправлен!")
                else:
                    await callback.answer(f"Telegram: {wdata.get('description', 'ошибка')[:120]}", show_alert=True)
                return
            elif subgame == "share":
                catalog = await _fetch_tg_games_catalog()
                srows: list[list[InlineKeyboardButton]] = []
                spair: list[InlineKeyboardButton] = []
                for item in catalog:
                    slug = item["slug"]
                    share_target = f"https://t.me/{me.username}?start=game_{slug}"
                    share_url = f"https://t.me/share/url?url={quote(share_target)}&text={quote(item['icon'] + ' Зацени игру: ' + item['title'])}"
                    spair.append(InlineKeyboardButton(text=f"📤 {item['title']}", url=share_url))
                    if len(spair) == 2:
                        srows.append(spair)
                        spair = []
                if spair:
                    srows.append(spair)
                srows.append([InlineKeyboardButton(text="⬅️ К играм", callback_data="cmd:menu:games")])
                await callback.answer()
                try:
                    await callback.message.edit_text(
                        "📤 <b>Выбери игру, чтобы отправить другу или в другой чат:</b>",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=srows),
                    )
                except Exception:
                    pass
                return
            elif subgame == "duel":
                gtext = gmod.play_dice_duel_round(user_id=u.id, username=uname, display_name=dname)
                gkb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="🎲 Ещё раз", callback_data="cmd:game:duel"),
                            InlineKeyboardButton(text="🏆 Рекорды", callback_data="cmd:game:top:dice_duel"),
                        ],
                        [InlineKeyboardButton(text="⬅️ Игры", callback_data="cmd:menu:games")],
                    ]
                )
            elif subgame == "snake":
                if arg in ("up", "down", "left", "right"):
                    gtext, alive = gmod.step_snake_game(
                        chat_id=cid, user_id=u.id, username=uname, display_name=dname, direction=arg
                    )
                else:
                    gtext, alive = gmod.start_snake_game(
                        chat_id=cid, user_id=u.id, username=uname, display_name=dname
                    )
                rows_kb = []
                if alive:
                    rows_kb = [
                        [InlineKeyboardButton(text="⬆️", callback_data="cmd:game:snake:up")],
                        [
                            InlineKeyboardButton(text="⬅️", callback_data="cmd:game:snake:left"),
                            InlineKeyboardButton(text="⬇️", callback_data="cmd:game:snake:down"),
                            InlineKeyboardButton(text="➡️", callback_data="cmd:game:snake:right"),
                        ],
                    ]
                rows_kb.append(
                    [
                        InlineKeyboardButton(text="🔄 Новая игра", callback_data="cmd:game:snake:start"),
                        InlineKeyboardButton(text="🏆 Топ Змейки", callback_data="cmd:game:top:snake"),
                    ]
                )
                rows_kb.append([InlineKeyboardButton(text="⬅️ Игры", callback_data="cmd:menu:games")])
                gkb = InlineKeyboardMarkup(inline_keyboard=rows_kb)
            elif subgame == "mafia":
                toast = ""
                if arg == "join":
                    toast = gmod.mafia_join(cid, u.id, uname, dname)
                    gtext = gmod.mafia_status_html(cid)
                elif arg == "leave":
                    toast = gmod.mafia_leave(cid, u.id)
                    gtext = gmod.mafia_status_html(cid)
                elif arg == "reset":
                    gmod.mafia_reset(cid)
                    gtext = gmod.mafia_status_html(cid)
                elif arg == "start":
                    ok, gtext, dms = gmod.mafia_start(cid)
                    if ok:
                        for pid, dm_text in dms:
                            try:
                                await bot.send_message(pid, dm_text, parse_mode="HTML")
                            except Exception:
                                pass
                    else:
                        toast = gtext
                        gtext = gmod.mafia_status_html(cid)
                elif arg == "vote" and len(parts) > 4:
                    gtext, _ = gmod.mafia_vote(cid, u.id, int(parts[4]))
                else:
                    gtext = gmod.mafia_status_html(cid)

                alive_players = gmod.mafia_get_alive_players(cid)
                if "Дневное голосование" in gtext and alive_players:
                    vote_rows = [
                        [
                            InlineKeyboardButton(
                                text=f"⚖️ @{p['username']}" if p.get("username") else f"⚖️ {p['display_name']}",
                                callback_data=f"cmd:game:mafia:vote:{p['user_id']}",
                            )
                        ]
                        for p in alive_players
                    ]
                    vote_rows.append([InlineKeyboardButton(text="🔄 Сбросить партию", callback_data="cmd:game:mafia:reset")])
                    gkb = InlineKeyboardMarkup(inline_keyboard=vote_rows)
                else:
                    gkb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text="➕ Присоединиться", callback_data="cmd:game:mafia:join"),
                                InlineKeyboardButton(text="➖ Выйти", callback_data="cmd:game:mafia:leave"),
                            ],
                            [
                                InlineKeyboardButton(text="🚀 Начать игру", callback_data="cmd:game:mafia:start"),
                                InlineKeyboardButton(text="🏆 Топ Мафии", callback_data="cmd:game:top:mafia"),
                            ],
                            [InlineKeyboardButton(text="⬅️ Игры", callback_data="cmd:menu:games")],
                        ]
                    )
                await callback.answer(toast[:180] if toast else None)
                try:
                    await callback.message.edit_text(gtext, parse_mode="HTML", reply_markup=gkb)
                except Exception:
                    pass
                return
            elif subgame == "mines":
                if arg == "tap" and len(parts) > 5:
                    gtext, grid, _ = gmod.step_mines_game(
                        chat_id=cid,
                        user_id=u.id,
                        username=uname,
                        display_name=dname,
                        row=int(parts[4]),
                        col=int(parts[5]),
                    )
                else:
                    gtext, grid, _ = gmod.start_mines_game(chat_id=cid, user_id=u.id)
                mrows = [
                    [
                        InlineKeyboardButton(
                            text=cell,
                            callback_data=f"cmd:game:mines:tap:{r_idx}:{c_idx}",
                        )
                        for c_idx, cell in enumerate(row)
                    ]
                    for r_idx, row in enumerate(grid)
                ]
                mrows.append(
                    [
                        InlineKeyboardButton(text="🔄 Новая игра", callback_data="cmd:game:mines:start"),
                        InlineKeyboardButton(text="🏆 Топ Сапёра", callback_data="cmd:game:top:mines"),
                    ]
                )
                mrows.append([InlineKeyboardButton(text="⬅️ Игры", callback_data="cmd:menu:games")])
                gkb = InlineKeyboardMarkup(inline_keyboard=mrows)
            else:
                board_game = arg if arg in ("dice_duel", "snake", "mafia", "mines") else "dice_duel"
                gtext = gmod.format_leaderboard_html(board_game)
                gkb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="🎲 Кости", callback_data="cmd:game:top:dice_duel"),
                            InlineKeyboardButton(text="🐍 Змейка", callback_data="cmd:game:top:snake"),
                        ],
                        [
                            InlineKeyboardButton(text="💣 Сапёр", callback_data="cmd:game:top:mines"),
                            InlineKeyboardButton(text="🕵️ Мафия", callback_data="cmd:game:top:mafia"),
                        ],
                        [InlineKeyboardButton(text="⬅️ Игры", callback_data="cmd:menu:games")],
                    ]
                )
            await callback.answer()
            try:
                await callback.message.edit_text(gtext, parse_mode="HTML", reply_markup=gkb)
            except Exception:
                pass
            return

        settings = get_bot_settings()
        if action == "menu" and len(parts) > 2:
            sub = parts[2]
            if sub == "visual":
                is_priv_v = callback.message is not None and callback.message.chat.type == ChatType.PRIVATE
                visual_items = [
                    ("quality", "✨ Обычный (2D)"),
                    ("street", "🧥 Streetwear (2D)"),
                    ("cyber", "🤖 Cyberpunk (2D)"),
                    ("cozy", "🧶 Cozy (2D)"),
                    ("buns", "🎀 Пучки (2D)"),
                    ("beach", "🏖 Купальник (2D)"),
                    ("panama", "🧢 Панама (2D)"),
                    ("funny", "🤪 Ржачный (фото)"),
                ]
                text, kb = _build_grid_panel(
                    "👗 <b>Выбери визуальный стиль аватара:</b>",
                    visual_items,
                    settings.get("speech_display", "quality"),
                    "cmd:setvisual",
                )
                studio_btn = (
                    InlineKeyboardButton(text="🎨 Открыть Avatar Studio", web_app=WebAppInfo(url="https://rixed.store/arcade/studio"))
                    if is_priv_v
                    else InlineKeyboardButton(text="🎨 Открыть Avatar Studio", url=f"https://t.me/{me.username}?start=studio")
                )
                kb.inline_keyboard.insert(-1, [studio_btn])
                kb.inline_keyboard.insert(
                    -1,
                    [InlineKeyboardButton(text="👀 Показать превью образа", callback_data="cmd:previewvisual")],
                )
            elif sub == "voice":
                text, kb = _build_grid_panel(
                    "🎙 <b>Выбери только голос (поведение сохранится):</b>",
                    CHARACTER_CATALOG,
                    settings.get("voice_profile", "default"),
                    "cmd:setvoice",
                )
            elif sub == "persona":
                text, kb = _build_grid_panel(
                    "🧠 <b>Выбери модель поведения (голос сохранится):</b>",
                    CHARACTER_CATALOG,
                    settings.get("persona", "default"),
                    "cmd:setpersona",
                )
            elif sub == "games":
                is_priv_chat = callback.message is not None and callback.message.chat.type == ChatType.PRIVATE
                catalog = await _fetch_tg_games_catalog()
                text = (
                    "🎮 <b>Игры и мини-приложения</b>\n\n"
                    f"• <b>🎮 Аркада (5 игр + Топ)</b> + <b>{len(catalog)}</b> игр из <code>tg-games</code>.\n"
                    + ("• Нажми на любую игру — откроется сразу здесь, или отправь другу!" if is_priv_chat else "• Нажми на любую игру — бот откроет её у тебя в личке!")
                )
                kb = _build_games_keyboard(me.username or "", callback.from_user, catalog, is_private=is_priv_chat)
            elif sub == "ai":
                text, kb = _build_grid_panel(
                    "🤖 <b>Выбери нейросеть для ответов:</b>",
                    AI_MODELS,
                    settings.get("ai_model", "gemini-4-hydrogen-high"),
                    "cmd:setai",
                )
            else:
                text, kb = _build_main_panel()
        else:
            text, kb = _build_main_panel()

        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass
        await callback.answer()

    @router.message(Command("setup"))
    async def setup(message: Message) -> None:
        if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await message.answer("Добавьте меня в группу, выдайте права администратора и вызовите /setup там.")
            return
        if not await is_admin(message, bot):
            await message.answer("Настройку может выполнить только администратор группы.")
            return
        bot_member = await bot.get_chat_member(message.chat.id, me.id)
        if bot_member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer("Сначала выдайте мне права администратора, затем повторите /setup.")
            return
        set_group(message.chat.id, message.chat.title or "Telegram-группа")
        await message.answer(
            "Готово! Управляйте голосом, поведением, моделью ИИ и режимом через /commands."
        )
        LOGGER.info("Configured group=%s title=%r", message.chat.id, message.chat.title)

    @router.message(Command("start"))
    async def start_private(message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE or message.from_user is None:
            return
        if not get_group():
            await message.answer("Сначала администратор должен настроить основную группу через /setup.")
            return
        if not await is_configured_group_member(bot, message.from_user.id):
            await message.answer("Личный диалог доступен только участникам настроенной группы.")
            return
        remember_participant(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
            can_dm=True,
        )
        arg = (message.text or "").split(maxsplit=1)[1] if len((message.text or "").split(maxsplit=1)) > 1 else ""
        arg_clean = arg.strip().lower()
        if arg_clean == "studio":
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🎨 Открыть Avatar Studio", web_app=WebAppInfo(url="https://rixed.store/arcade/studio"))]
                ]
            )
            await message.answer("🎨 <b>Avatar Studio</b> — выбирай внешность, наряды и аксессуары:", parse_mode="HTML", reply_markup=kb)
            return
        if arg_clean.startswith("game_"):
            slug = arg.strip()[5:]
            u = message.from_user
            catalog = await _fetch_tg_games_catalog()
            meta = next((c for c in catalog if c["slug"] == slug), {"slug": slug, "title": slug, "icon": "🎮", "has_widget": False})
            g_url = (
                f"https://rixed.store/arcade/ext/{slug}/index.html?uid={u.id}"
                f"&uname={quote(u.username or '')}&dname={quote(u.full_name or '')}"
            )
            share_target = f"https://t.me/{me.username}?start=game_{slug}"
            share_url = f"https://t.me/share/url?url={quote(share_target)}&text={quote(meta['icon'] + ' Зацени игру: ' + meta['title'])}"
            r_btns: list[list[InlineKeyboardButton]] = [
                [InlineKeyboardButton(text=f"🚀 Играть: {meta['icon']} {meta['title']}", web_app=WebAppInfo(url=g_url))],
                [InlineKeyboardButton(text="📤 Отправить другу", url=share_url)],
            ]
            if meta.get("has_widget"):
                r_btns.append([InlineKeyboardButton(text="⚡ Открыть как 4KB виджет", callback_data=f"cmd:game:widget:{slug}")])
            r_btns.append([InlineKeyboardButton(text="🎮 Все игры", callback_data="cmd:menu:games")])
            await message.answer(
                f"{meta['icon']} <b>{meta['title']}</b> готова к запуску!",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=r_btns),
            )
            return
        if arg_clean in ("snake", "games"):
            catalog = await _fetch_tg_games_catalog()
            kb = _build_games_keyboard(me.username or "", message.from_user, catalog, is_private=True)
            await message.answer("🎮 <b>Игры и приложения из tg-games:</b>", parse_mode="HTML", reply_markup=kb)
            return
        await message.answer(
            "Личка подключена. Настройки доступны по команде /commands."
        )

    @router.message(Command("games"))
    async def cmd_games(message: Message) -> None:
        if message.from_user is None:
            return
        is_priv = message.chat.type == ChatType.PRIVATE
        catalog = await _fetch_tg_games_catalog()
        kb = _build_games_keyboard(me.username or "", message.from_user, catalog, is_private=is_priv)
        await message.answer(
            f"🎮 <b>Игры ({len(catalog) + 5} шт.)</b>\n"
            + ("Выбирай любую игру или поделись с другом:" if is_priv else "Выбирай игру — она откроется у тебя в личке с ботом:"),
            parse_mode="HTML",
            reply_markup=kb,
        )

    @router.message(F.web_app_data)
    async def handle_webapp_data(message: Message) -> None:
        if message.from_user is None or message.web_app_data is None:
            return
        try:
            payload = json.loads(message.web_app_data.data)
            score = int(payload.get("score") or 0)
            game = str(payload.get("game") or "snake")
        except Exception:
            return
        if score <= 0:
            return
        try:
            from tg_bot import games as gmod
        except ImportError:
            import joke_bot_games as gmod
        u = message.from_user
        stats = gmod.record_game_score(
            user_id=u.id,
            username=u.username or "",
            display_name=u.full_name or str(u.id),
            game=game,
            points=score,
        )
        await message.answer(
            f"🐍 <b>Счёт сохранён!</b> +{score} очк. | Рекорд: <b>{stats['best_score']}</b>",
            parse_mode="HTML",
        )

    @router.message(Command("status"))
    async def status(message: Message) -> None:
        configured = get_group()
        allowed_private = (
            message.chat.type == ChatType.PRIVATE
            and message.from_user is not None
            and await is_configured_group_member(bot, message.from_user.id)
        )
        if configured and (message.chat.id == configured[0] or allowed_private):
            text, kb = _build_main_panel()
            await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @router.message(Command("mute"))
    async def mute(message: Message) -> None:
        configured = get_group()
        if not configured or message.chat.id != configured[0]:
            return
        if not await is_admin(message, bot):
            await message.answer("Поставить меня на паузу может только администратор.")
            return
        set_muted(True)
        await message.answer("Ушёл в режим молчаливого наблюдателя 🤐")

    @router.message(Command("unmute"))
    async def unmute(message: Message) -> None:
        configured = get_group()
        if not configured or message.chat.id != configured[0]:
            return
        if not await is_admin(message, bot):
            await message.answer("Вернуть меня в разговор может только администратор.")
            return
        set_muted(False)
        await message.answer("Я снова в эфире 😎")

    @router.message(Command("setvoice"))
    async def setvoice(message: Message) -> None:
        if message.from_user is None:
            return
        configured = get_group()
        in_group = bool(configured and message.chat.id == configured[0])
        in_private = message.chat.type == ChatType.PRIVATE
        if not in_group and not in_private:
            return
        if not await is_configured_group_admin(bot, message.from_user.id):
            await message.answer("Менять голос может только администратор группы.")
            return
        source_msg = message
        file_id, _ = _extract_attachment(message)
        if not file_id and message.reply_to_message:
            source_msg = message.reply_to_message
            file_id, _ = _extract_attachment(source_msg)
        if not file_id or not (
            source_msg.voice or source_msg.audio or source_msg.video_note or source_msg.video
        ):
            await message.answer(
                "Отправь голосовое (5–20 секунд чистой речи) с подписью /setvoice "
                "или ответь командой /setvoice на любое голосовое."
            )
            return
        remember_participant(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
            can_dm=in_private,
        )
        raw_parts = (message.text or message.caption or "").split(maxsplit=1)
        transcript_hint = raw_parts[1].strip() if len(raw_parts) == 2 else ""
        task_text = f"__SET_VOICE__:{transcript_hint}" if transcript_hint else "__SET_VOICE__"
        enqueue(
            chat_id=message.chat.id,
            thread_id=message.message_thread_id,
            message_id=message.message_id,
            reply_to_message_id=None,
            sender_id=message.from_user.id,
            sender_name=message.from_user.full_name,
            text=task_text,
            reply_context=None,
            photo_file_id=file_id,
            reply_to_is_bot=True,
            is_mention=True,
        )

    @router.message(Command("generate"))
    async def generate(message: Message) -> None:
        configured = get_group()
        if not configured or message.chat.id != configured[0] or message.from_user is None:
            return
        raw = (message.text or message.caption or "").strip()
        parts = raw.split(maxsplit=1)
        image_prompt = parts[1].strip() if len(parts) == 2 else ""
        if not image_prompt:
            await message.answer("После /generate с новой строки напишите точный промпт изображения.")
            return
        remember_participant(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
        )
        task_text = f"Сгенерируй изображение строго по этому промпту:\n{image_prompt}"
        reply = message.reply_to_message
        remember_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            sender_id=message.from_user.id,
            sender_name=message.from_user.full_name,
            text=task_text,
            reply_to_message_id=reply.message_id if reply else None,
        )
        enqueue(
            chat_id=message.chat.id,
            thread_id=message.message_thread_id,
            message_id=message.message_id,
            reply_to_message_id=reply.message_id if reply else None,
            sender_id=message.from_user.id,
            sender_name=message.from_user.full_name,
            text=task_text,
            reply_context=(reply.text or reply.caption) if reply else None,
            reply_to_is_bot=True,
            is_mention=True,
        )

    @router.message()
    async def queue_message(message: Message) -> None:
        configured = get_group()
        if not configured:
            return
        if (
            message.pinned_message is not None
            and message.from_user is not None
            and message.from_user.id == me.id
        ):
            try:
                await message.delete()
            except Exception:
                pass
            return
        if message.from_user is None or message.from_user.is_bot:
            return
        is_group = message.chat.id == configured[0]
        is_private = message.chat.type == ChatType.PRIVATE
        if not is_group and not is_private:
            return
        if is_private and not await is_configured_group_member(bot, message.from_user.id):
            await message.answer("Я отвечаю в личке только участникам настроенной группы.")
            return
        remember_participant(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
            can_dm=is_private,
        )
        text = (message.text or message.caption or "").strip()
        photo_file_id, attachment_kind = _extract_attachment(message)
        visible_text = text
        if attachment_kind:
            marker = f"[К сообщению прикреплено: {attachment_kind}]"
            text = f"{text}\n{marker}" if text else marker
        if not text or text.startswith("/"):
            return

        reply = message.reply_to_message
        reply_to_is_bot = bool(reply and reply.from_user and reply.from_user.id == me.id)
        is_mention = _has_bot_mention(message, me.username)

        remember_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            sender_id=message.from_user.id,
            sender_name=message.from_user.full_name,
            text=text,
            photo_file_id=photo_file_id,
            reply_to_message_id=reply.message_id if reply else None,
        )

        if is_group and is_muted():
            return

        # Collect complete sticker/custom-emoji packs (up to 120/200 media items)
        # before asking once for every >3 second video's individual range.
        # Do not intercept when the user asks the bot to search/download photos from the web.
        wants_web_fetch = bool(
            re.search(
                r"\b(?:скач\w*|найд\w*|поищ\w*|пинтерест\w*|pinterest|интернет\w*)\b",
                visible_text or "",
                re.IGNORECASE,
            )
        )
        pack_requested = is_pack_request(visible_text) and not (
            wants_web_fetch and not photo_file_id
        )
        active_pack = get_active_media_pack_batch(message.chat.id, message.from_user.id)
        if pack_requested:
            pack_kind = pack_kind_from_text(visible_text)
            pack_id = create_media_pack_batch(
                chat_id=message.chat.id,
                sender_id=message.from_user.id,
                thread_id=message.message_thread_id,
                title=pack_title_from_text(visible_text, pack_kind),
                pack_kind=pack_kind,
            )
            active_pack = get_media_pack_batch(pack_id)

        pack_media_kind: str | None = None
        pack_duration = 0.0
        if photo_file_id:
            if message.photo or (
                message.document and (message.document.mime_type or "").startswith("image/")
            ):
                pack_media_kind = "photo"
            elif message.video or message.video_note:
                pack_media_kind = "video"
                pack_duration = float(
                    (message.video.duration if message.video else 0)
                    or (message.video_note.duration if message.video_note else 0)
                    or 0
                )

        if active_pack and pack_media_kind and photo_file_id:
            added, ordinal = add_media_pack_item(
                batch_id=int(active_pack["id"]),
                source_message_id=message.message_id,
                file_id=photo_file_id,
                media_kind=pack_media_kind,
                duration=pack_duration,
            )
            max_pack_items = 200 if active_pack["pack_kind"] == "emoji" else 120
            if ordinal > max_pack_items:
                await message.answer(
                    f"В одном паке максимум {max_pack_items} файлов. "
                    f"Эти {max_pack_items} уже сохранены — для остальных начни новый пак."
                )
                return
            if added:
                _schedule_media_pack_finalize(int(active_pack["id"]), message)
            return

        if pack_requested and active_pack:
            await message.answer(
                "Собираю пак. Пришли до 100 фото или видео — можно 10 альбомов по 10 файлов. "
                "Когда перестанешь отправлять, я сама проверю длительности."
            )
            return

        if active_pack and active_pack.get("status") == "awaiting_ranges" and visible_text:
            batch = get_media_pack_batch(int(active_pack["id"]))
            assert batch is not None
            missing = long_video_items(list(batch.get("items") or []))
            assignments, range_error = assign_ranges_from_reply(visible_text, missing)
            if range_error:
                await message.answer(range_error, reply_to_message_id=message.message_id)
                return
            assert assignments is not None
            set_media_pack_ranges(int(batch["id"]), assignments)
            updated = get_media_pack_batch(int(batch["id"]))
            assert updated is not None
            await _queue_finished_media_pack(
                updated,
                message_id=message.message_id,
                sender_name=message.from_user.full_name,
            )
            return

        if (
            active_pack
            and active_pack.get("status") == "collecting"
            and visible_text.lower().strip() in {"готово", "всё", "все", "done"}
        ):
            await _finalize_media_pack(
                int(active_pack["id"]),
                anchor_message_id=message.message_id,
                sender_name=message.from_user.full_name,
                delay=0,
            )
            return

        # Video stickers are capped at 3 seconds. Handle the selection as a
        # durable dialog state instead of hoping that the LLM remembers to ask.
        try:
            from tg_bot.sticker_flow import (
                format_time_range,
                is_sticker_request,
                parse_time_range,
                requested_media_kind,
                validate_time_range,
            )
        except ImportError:  # standalone VPS deployment
            from joke_bot_sticker_flow import (
                format_time_range,
                is_sticker_request,
                parse_time_range,
                requested_media_kind,
                validate_time_range,
            )

        pending = get_pending_media_action(message.chat.id, message.from_user.id)
        selected_range = parse_time_range(visible_text)
        if pending is not None and selected_range is not None and photo_file_id is None:
            range_error = validate_time_range(
                selected_range,
                media_duration=float(pending["duration"]),
            )
            if range_error:
                await message.answer(range_error, reply_to_message_id=message.message_id)
                return
            normalized_range = format_time_range(selected_range)
            internal_text = (
                f"__VIDEO_STICKER__:{pending['media_kind']}:{normalized_range}"
            )
            queued = enqueue(
                chat_id=message.chat.id,
                thread_id=message.message_thread_id or pending.get("thread_id"),
                message_id=message.message_id,
                reply_to_message_id=int(pending["source_message_id"]),
                sender_id=message.from_user.id,
                sender_name=message.from_user.full_name,
                text=internal_text,
                reply_context="Выбран диапазон для ранее отправленного видео",
                photo_file_id=str(pending["file_id"]),
                reply_to_is_bot=True,
                is_mention=True,
            )
            if queued:
                clear_pending_media_action(message.chat.id, message.from_user.id)
            return

        video_duration = float(
            (message.video.duration if message.video else 0)
            or (message.video_note.duration if message.video_note else 0)
            or 0
        )
        if (
            photo_file_id
            and video_duration > 3.0
            and is_sticker_request(visible_text)
            and selected_range is not None
        ):
            range_error = validate_time_range(selected_range, media_duration=video_duration)
            if range_error:
                await message.answer(range_error, reply_to_message_id=message.message_id)
                return
            normalized_range = format_time_range(selected_range)
            enqueue(
                chat_id=message.chat.id,
                thread_id=message.message_thread_id,
                message_id=message.message_id,
                reply_to_message_id=message.message_id,
                sender_id=message.from_user.id,
                sender_name=message.from_user.full_name,
                text=f"__VIDEO_STICKER__:{requested_media_kind(visible_text)}:{normalized_range}",
                reply_context=None,
                photo_file_id=photo_file_id,
                reply_to_is_bot=True,
                is_mention=True,
            )
            return
        if (
            photo_file_id
            and video_duration > 3.0
            and is_sticker_request(visible_text)
            and selected_range is None
        ):
            save_pending_media_action(
                chat_id=message.chat.id,
                sender_id=message.from_user.id,
                source_message_id=message.message_id,
                thread_id=message.message_thread_id,
                file_id=photo_file_id,
                media_kind=requested_media_kind(visible_text),
                duration=video_duration,
            )
            await message.answer(
                f"Видео длится {video_duration:g} секунд, а стикер может быть максимум 3 секунды. "
                "Напиши нужный диапазон, например <code>5–8</code> или <code>00:05–00:08</code>.",
                parse_mode="HTML",
                reply_to_message_id=message.message_id,
            )
            return
        enqueue(
            chat_id=message.chat.id,
            thread_id=message.message_thread_id,
            message_id=message.message_id,
            reply_to_message_id=reply.message_id if reply else None,
            sender_id=message.from_user.id,
            sender_name=message.from_user.full_name,
            text=text,
            reply_context=(reply.text or reply.caption) if reply else None,
            photo_file_id=photo_file_id,
            reply_to_is_bot=reply_to_is_bot,
            is_mention=is_mention,
        )

    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    arcade_runner = await _start_arcade_server()
    await bot.delete_webhook(drop_pending_updates=False)
    try:
        await dispatcher.start_polling(bot)
    finally:
        await arcade_runner.cleanup()
        await bot.session.close()


TG_GAMES_REPO = os.environ.get("TG_GAMES_REPO", "rixed318/tg-games").strip()
_TG_GAMES_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])


def _build_games_keyboard(
    bot_username: str,
    user: Any,
    catalog: list[dict[str, Any]],
    *,
    is_private: bool,
) -> InlineKeyboardMarkup:
    arcade_url = (
        f"https://rixed.store/arcade/?uid={user.id}"
        f"&uname={quote(user.username or '')}&dname={quote(user.full_name or '')}"
    )
    miniapp_short = os.environ.get("MINIAPP_SHORT_NAME", "").strip()
    group_arcade_url = (
        f"https://t.me/{bot_username}/{miniapp_short}"
        if miniapp_short
        else f"https://t.me/{bot_username}?start=snake"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🎮 Открыть Аркаду (5 игр)", web_app=WebAppInfo(url=arcade_url))
            if is_private
            else InlineKeyboardButton(text="🎮 Открыть Аркаду (5 игр)", url=group_arcade_url)
        ]
    ]
    pair: list[InlineKeyboardButton] = []
    for item in catalog:
        slug = item["slug"]
        label = f"{item['icon']} {item['title']}"
        if is_private:
            g_url = (
                f"https://rixed.store/arcade/ext/{slug}/index.html?uid={user.id}"
                f"&uname={quote(user.username or '')}&dname={quote(user.full_name or '')}"
            )
            btn = InlineKeyboardButton(text=label, web_app=WebAppInfo(url=g_url))
        else:
            btn = InlineKeyboardButton(text=label, url=f"https://t.me/{bot_username}?start=game_{slug}")
        pair.append(btn)
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    if is_private:
        rows.append([
            InlineKeyboardButton(text="📤 Отправить другу", callback_data="cmd:game:share"),
            InlineKeyboardButton(text="🔄 Обновить", callback_data="cmd:game:refresh"),
        ])
    else:
        rows.append([InlineKeyboardButton(text="🔄 Обновить список игр", callback_data="cmd:game:refresh")])
    rows.append([
        InlineKeyboardButton(text="🏆 Рекорды", callback_data="cmd:game:top:snake"),
        InlineKeyboardButton(text="⬅️ Назад", callback_data="cmd:home"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _fetch_tg_games_catalog(*, force: bool = False) -> list[dict[str, Any]]:
    """Discover game folders in github.com/rixed318/tg-games (cached 60s)."""
    global _TG_GAMES_CACHE
    now = time.monotonic()
    if not force and _TG_GAMES_CACHE[1] and (now - _TG_GAMES_CACHE[0]) < 60.0:
        return _TG_GAMES_CACHE[1]
    url = f"https://api.github.com/repos/{TG_GAMES_REPO}/contents/"
    items: list[dict[str, Any]] = []
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(url, headers={"Accept": "application/vnd.github+json"}, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status != 200:
                    return _TG_GAMES_CACHE[1] if not force else []
                entries = await resp.json()
            if not isinstance(entries, list):
                return []
            for entry in entries:
                if entry.get("type") != "dir":
                    continue
                slug = str(entry.get("name") or "")
                if not slug or slug.startswith("."):
                    continue
                title, icon, has_widget = slug, "🕹", False
                meta_url = f"https://raw.githubusercontent.com/{TG_GAMES_REPO}/main/{slug}/meta.json"
                try:
                    async with sess.get(meta_url, timeout=aiohttp.ClientTimeout(total=3)) as mresp:
                        if mresp.status == 200:
                            mdata = json.loads(await mresp.text())
                            title = str(mdata.get("title") or slug)[:40]
                            icon = str(mdata.get("icon") or "🕹")[:4]
                            has_widget = bool(mdata.get("widget"))
                except Exception:
                    pass
                items.append({"slug": slug, "title": title, "icon": icon, "has_widget": has_widget})
    except Exception:
        return _TG_GAMES_CACHE[1] if not force else []
    _TG_GAMES_CACHE = (now, items)
    return items


async def _start_arcade_server() -> web.AppRunner:
    """Serve the <4KB HTML5 arcade mini-app and accept score submissions on 127.0.0.1:8120."""
    async def handle_index(_request: web.Request) -> web.Response:
        for cand in (
            Path("/opt/rixed-joke-bot/miniapp_games.html"),
            Path(__file__).with_name("miniapp_games.html"),
        ):
            if cand.is_file():
                return web.Response(text=cand.read_text(encoding="utf-8"), content_type="text/html")
        return web.Response(text="<h1>Arcade not found</h1>", status=404, content_type="text/html")

    async def handle_score(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            uid = int(data.get("user_id") or 0)
            score = int(data.get("score") or 0)
            game = str(data.get("game") or "snake")[:24]
            uname = str(data.get("username") or "")[:64]
            dname = str(data.get("display_name") or uid)[:64]
        except Exception:
            return web.json_response({"ok": False}, status=400)
        if uid <= 0 or score <= 0:
            return web.json_response({"ok": False}, status=400)
        try:
            from tg_bot import games as gmod
        except ImportError:
            import joke_bot_games as gmod
        stats = gmod.record_game_score(user_id=uid, username=uname, display_name=dname, game=game, points=score)
        return web.json_response({"ok": True, **stats})

    async def handle_top(request: web.Request) -> web.Response:
        game = str(request.query.get("game") or "snake")[:24]
        try:
            from tg_bot import games as gmod
        except ImportError:
            import joke_bot_games as gmod
        return web.json_response({"ok": True, "rows": gmod.get_leaderboard(game, limit=10)})

    async def handle_ext_game(request: web.Request) -> web.Response:
        slug = request.match_info.get("slug", "").strip("/")
        tail = request.match_info.get("tail", "").lstrip("/") or "index.html"
        if not slug or ".." in slug or ".." in tail:
            return web.Response(status=400, text="Bad path")
        raw_url = f"https://raw.githubusercontent.com/{TG_GAMES_REPO}/main/{slug}/{tail}"
        async with aiohttp.ClientSession() as sess:
            async with sess.get(raw_url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status != 200:
                    return web.Response(status=404, text="Not found in tg-games")
                body = await resp.read()
        ctype, _ = mimetypes.guess_type(tail)
        return web.Response(body=body, content_type=ctype or "application/octet-stream")

    async def handle_studio(_request: web.Request) -> web.Response:
        for cand in (
            Path("/opt/rixed-joke-bot/avatar_studio.html"),
            Path(__file__).with_name("avatar_studio.html"),
        ):
            if cand.is_file():
                return web.Response(text=cand.read_text(encoding="utf-8"), content_type="text/html")
        return web.Response(text="<h1>Studio not found</h1>", status=404, content_type="text/html")

    async def handle_avatar_img(request: web.Request) -> web.Response:
        folder = request.match_info.get("folder", "").strip("/")
        fname = request.match_info.get("fname", "neutral_closed.png").strip("/")
        if not folder or ".." in folder or ".." in fname:
            return web.Response(status=400)
        for root in (
            Path("/opt/rixed-joke-bot/avatars_preview"),
            Path(__file__).resolve().parents[2] / "voices" / "avatars",
        ):
            cand = root / folder / fname
            if cand.is_file():
                return web.Response(body=cand.read_bytes(), content_type="image/png")
        return web.Response(status=404)

    async def handle_get_visual(_request: web.Request) -> web.Response:
        rows = get_bot_settings()
        crops: dict[str, dict[str, float]] = {}
        for k, v in rows.items():
            if k.startswith("avatar_crop_"):
                pname = k[len("avatar_crop_") :]
                try:
                    obj = json.loads(v)
                    if isinstance(obj, dict):
                        crops[pname] = {
                            "scale": float(obj.get("scale", 1.0)),
                            "x": float(obj.get("x", 0.0)),
                            "y": float(obj.get("y", 0.0)),
                        }
                except Exception:
                    pass
        return web.json_response(
            {
                "ok": True,
                "persona": rows.get("persona", "ksyusha"),
                "speech_display": rows.get("speech_display", "quality"),
                "avatar_hair": rows.get("avatar_hair", "base"),
                "avatar_accessory": rows.get("avatar_accessory", "none"),
                "avatar_skin": rows.get("avatar_skin", "fair"),
                "avatar_height": rows.get("avatar_height", "h165"),
                "avatar_build": rows.get("avatar_build", "slim"),
                "crops": crops,
            }
        )

    async def handle_set_visual(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            persona = str(data.get("persona") or "").strip()
            mode = str(data.get("speech_display") or "quality").strip()
        except Exception:
            return web.json_response({"ok": False}, status=400)
        if persona:
            set_bot_setting("persona", persona)
        if mode in ("quality", "street", "cyber", "cozy", "buns", "beach", "panama", "funny"):
            set_bot_setting("speech_display", mode)
        for key in ("avatar_hair", "avatar_accessory", "avatar_skin", "avatar_height", "avatar_build"):
            val = str(data.get(key) or "").strip()
            if val:
                set_bot_setting(key, val[:40])
        crop = data.get("crop")
        if persona and isinstance(crop, dict):
            clean_crop = {
                "scale": round(max(0.75, min(2.2, float(crop.get("scale", 1.0)))), 3),
                "x": round(max(-0.45, min(0.45, float(crop.get("x", 0.0)))), 3),
                "y": round(max(-0.45, min(0.45, float(crop.get("y", 0.0)))), 3),
            }
            set_bot_setting(f"avatar_crop_{persona[:32]}", json.dumps(clean_crop))
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/index.html", handle_index)
    app.router.add_get("/studio", handle_studio)
    app.router.add_get("/avatar/{folder}/{fname}", handle_avatar_img)
    app.router.add_get("/ext/{slug}/{tail:.*}", handle_ext_game)
    app.router.add_post("/api/score", handle_score)
    app.router.add_get("/api/top", handle_top)
    app.router.add_get("/api/get_visual", handle_get_visual)
    app.router.add_post("/api/set_visual", handle_set_visual)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", int(os.environ.get("ARCADE_PORT", "8120")))
    await site.start()
    LOGGER.info("Arcade server listening on 127.0.0.1:%s", os.environ.get("ARCADE_PORT", "8120"))
    return runner


if __name__ == "__main__":
    asyncio.run(main())
