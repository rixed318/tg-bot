#!/usr/bin/env python3
"""Interactively authorize and lock down the owner's personal MTProto session.

Run this script directly in your local terminal so phone codes and 2FA passwords
never pass through chat logs or LLM context.
"""

from __future__ import annotations

import getpass
import os
from pathlib import Path
import sys

REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(REPO_SRC) not in sys.path:
    sys.path.insert(0, str(REPO_SRC))

from tg_bot.premium_transport import (  # noqa: E402
    STATE_DIR,
    configured_owner_id,
    harden_session_permissions,
    session_path,
    settings,
)


def main() -> int:
    os.umask(0o077)
    STATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)

    values = settings()
    api_id_raw = values.get("TELEGRAM_API_ID", "").strip()
    api_hash = values.get("TELEGRAM_API_HASH", "").strip()
    if not api_id_raw.isdigit() or not api_hash:
        print(
            f"Ошибка: в {STATE_DIR / 'env'} не найдены TELEGRAM_API_ID и TELEGRAM_API_HASH.",
            file=sys.stderr,
        )
        return 1

    target = session_path(values, require_user=True)
    harden_session_permissions(target)
    expected_owner = configured_owner_id()

    from telethon.errors import SessionPasswordNeededError
    from telethon.sync import TelegramClient

    client = TelegramClient(
        target,
        int(api_id_raw),
        api_hash,
        device_model="rixed-pc-owner",
        system_version="Linux",
        app_version="tg-bot-courier",
    )
    client.connect()
    try:
        if not client.is_user_authorized():
            default_phone = values.get("TELEGRAM_PHONE", "").strip()
            prompt = (
                "Номер телефона Telegram (Enter — использовать сохранённый в env): "
                if default_phone
                else "Номер телефона Telegram (например +79991234567): "
            )
            entered = input(prompt).strip()
            phone = entered or default_phone
            if not phone:
                print("Ошибка: номер телефона не указан.", file=sys.stderr)
                return 1
            client.send_code_request(phone)
            code = input("Код подтверждения из Telegram: ").strip()
            try:
                client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                password = getpass.getpass("Облачный пароль (2FA): ")
                client.sign_in(password=password)

        me = client.get_me()
        if me is None:
            print("Ошибка: не удалось получить профиль аккаунта.", file=sys.stderr)
            return 1
        if me.bot:
            print("Ошибка: авторизован бот, а не личный аккаунт. Отзываю сессию.", file=sys.stderr)
            client.log_out()
            return 1
        if expected_owner > 0 and int(me.id) != expected_owner:
            print(
                f"Ошибка: аккаунт id={me.id} не совпадает с TG_BOT_OWNER_ID={expected_owner}. "
                "Отзываю сессию.",
                file=sys.stderr,
            )
            client.log_out()
            return 1

        harden_session_permissions(target)
        print(
            f"Готово: сессия сохранена в {target}.session "
            f"(id={me.id}, premium={bool(me.premium)}, chmod=0600)."
        )
        return 0
    finally:
        client.disconnect()
        harden_session_permissions(target)


if __name__ == "__main__":
    raise SystemExit(main())
