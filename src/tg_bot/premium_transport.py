#!/usr/bin/env python3
"""Send large files (>50 MB) through an explicitly authorized Telegram user session."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

STATE_DIR = Path.home() / ".local" / "share" / "rixed-joke-userbot"
ENV_FILE = STATE_DIR / "env"


def settings() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def configured_owner_id() -> int:
    raw = os.environ.get("TG_BOT_OWNER_ID", "").strip()
    if not raw:
        bot_env = Path(
            os.environ.get("TG_BOT_ENV_FILE", str(Path.home() / ".config" / "rixed-joke-bot" / "env"))
        )
        if bot_env.is_file():
            for line in bot_env.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("TG_BOT_OWNER_ID="):
                    raw = stripped.split("=", 1)[1].strip()
                    break
    return int(raw) if raw.isdigit() else 0


def harden_session_permissions(session_prefix: str) -> None:
    """Keep the MTProto session directory and SQLite files owner-only."""
    base = Path(session_prefix)
    if base.parent.exists():
        os.chmod(base.parent, 0o700)
    for candidate in (base, Path(f"{session_prefix}.session"), Path(f"{session_prefix}.session-journal")):
        if candidate.is_file():
            os.chmod(candidate, 0o600)


def session_path(values: dict[str, str], *, require_user: bool) -> str:
    if require_user:
        explicit = values.get("TELEGRAM_OWNER_SESSION", "").strip()
        return explicit or str(STATE_DIR / "owner")
    explicit = values.get("TELEGRAM_SESSION", "").strip()
    return explicit or str(STATE_DIR / "premium")


def session_ready(path: str) -> bool:
    candidate = Path(path)
    return candidate.is_file() or Path(f"{path}.session").is_file()


def parse_chat(raw: str) -> int | str:
    value = raw.strip()
    if value.lstrip("-").isdigit():
        return int(value)
    if value and not value.startswith("@"):
        value = f"@{value}"
    return value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chat-id")
    parser.add_argument("--file", type=Path)
    parser.add_argument("--html-file", type=Path)
    parser.add_argument("--caption", default="")
    parser.add_argument("--video-note", action="store_true")
    parser.add_argument("--voice", action="store_true")
    parser.add_argument("--as-video", action="store_true")
    parser.add_argument("--reply-to", type=int)
    parser.add_argument("--require-bot", action="store_true")
    parser.add_argument("--require-user", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--delete-pin-service", action="store_true")
    parser.add_argument("--cleanup-stale-boards", action="store_true")
    parser.add_argument("--keep-id", type=int, default=0)
    args = parser.parse_args()
    if args.require_bot and args.require_user:
        raise SystemExit("Choose either the bot session or the owner session")
    if (
        not args.probe
        and not args.delete_pin_service
        and not args.cleanup_stale_boards
        and not args.file
        and not args.html_file
    ):
        raise SystemExit("Provide --file or --html-file")
    if not args.probe and args.chat_id is None:
        raise SystemExit("Provide --chat-id")
    values = settings()
    session = session_path(values, require_user=args.require_user)
    if args.require_user and not session_ready(session):
        raise SystemExit("owner session is not authorized")
    harden_session_permissions(session)
    from telethon.sync import TelegramClient

    with TelegramClient(
        session,
        int(values["TELEGRAM_API_ID"]),
        values["TELEGRAM_API_HASH"],
    ) as client:
        harden_session_permissions(session)
        me = client.get_me()
        if args.require_bot and not me.bot:
            raise SystemExit("delivery session is not the bot")
        if args.require_user:
            if me.bot:
                raise SystemExit("owner session is a bot account")
            expected_owner = configured_owner_id()
            if expected_owner > 0 and int(me.id) != expected_owner:
                raise SystemExit("owner session user_id does not match TG_BOT_OWNER_ID")
        if args.probe:
            print(f"bot={int(bool(me.bot))} premium={int(bool(me.premium))}")
            return
        chat = parse_chat(str(args.chat_id))
        if args.delete_pin_service or args.cleanup_stale_boards:
            from telethon.tl.types import (
                InputMessagesFilterPinned,
                MessageActionPinMessage,
                MessageService,
            )

            removed = 0
            if args.cleanup_stale_boards:
                stale_ids = [
                    m.id
                    for m in client.iter_messages(chat, filter=InputMessagesFilterPinned(), limit=30)
                    if m.id != args.keep_id and "Тау бао сейчас работает:" in (m.raw_text or "")
                ]
                for mid in stale_ids:
                    try:
                        client.unpin_message(chat, mid)
                    except Exception:
                        pass
                if stale_ids:
                    client.delete_messages(chat, stale_ids)
                    removed += len(stale_ids)

            to_del = [
                m.id
                for m in client.iter_messages(chat, limit=30)
                if isinstance(m, MessageService)
                and isinstance(m.action, MessageActionPinMessage)
            ]
            if to_del:
                client.delete_messages(chat, to_del)
                removed += len(to_del)
            print(removed)
            return
        reply_to = args.reply_to if isinstance(chat, int) and chat < 0 else None
        if args.html_file:
            html_text = args.html_file.read_text(encoding="utf-8").strip()
            message = client.send_message(
                chat,
                html_text,
                parse_mode="html",
                reply_to=reply_to,
            )
            print(message.id)
            return
        path = args.file.resolve()
        if not path.is_file() or path.stat().st_size > 4 * 1024**3:
            raise SystemExit("File is missing or exceeds 4 GiB")
        limit = 4 * 1024**3 if me.premium else 2 * 1024**3
        if path.stat().st_size > limit:
            raise SystemExit("Authorized account does not have the required Premium limit")
        caption = args.caption[:1024] if args.caption else ""
        message = client.send_file(
            chat,
            file=str(path),
            caption=caption,
            force_document=not (args.video_note or args.voice or args.as_video),
            video_note=args.video_note,
            voice_note=args.voice,
            reply_to=reply_to,
            supports_streaming=args.as_video,
        )
        print(message.id)


if __name__ == "__main__":
    main()
