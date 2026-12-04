"""Interactive local utility to generate TG_STRING_SESSION and list Telegram chats."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


def _get_api_credentials() -> tuple[int, str]:
    load_dotenv(override=False)

    raw_id = (os.getenv("TG_API_ID") or "").strip()
    if not raw_id:
        raw_id = input("Введите TG_API_ID (с https://my.telegram.org/apps): ").strip()
    try:
        api_id = int(raw_id)
    except ValueError:
        print("Ошибка: TG_API_ID должен быть целым числом.", file=sys.stderr)
        sys.exit(1)

    api_hash = (os.getenv("TG_API_HASH") or "").strip()
    if not api_hash:
        api_hash = input("Введите TG_API_HASH: ").strip()
    if not api_hash:
        print("Ошибка: TG_API_HASH не может быть пустым.", file=sys.stderr)
        sys.exit(1)

    return api_id, api_hash


async def _print_chats(client: TelegramClient) -> None:
    print("\n--- Ваши группы и каналы ---")
    found = 0
    async for dialog in client.iter_dialogs():
        if not (dialog.is_group or dialog.is_channel):
            continue
        entity = dialog.entity
        username = getattr(entity, "username", None)
        target = f"@{username}" if username else str(dialog.id)
        kind = "канал" if dialog.is_channel and not dialog.is_group else "чат"
        print(f"  [{kind}] {dialog.name} -> target: {target} (id: {dialog.id})")
        found += 1
    if found == 0:
        print("  Группы и каналы не найдены.")
    print("----------------------------\n")


async def _run(list_only: bool) -> None:
    api_id, api_hash = _get_api_credentials()

    if list_only:
        session_str = (os.getenv("TG_STRING_SESSION") or "").strip()
        if not session_str:
            session_str = input("Введите TG_STRING_SESSION: ").strip()
        if not session_str:
            print("Ошибка: TG_STRING_SESSION не задана.", file=sys.stderr)
            sys.exit(1)

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                print("Ошибка: сессия не авторизована. Запустите без --list-chats для создания новой.", file=sys.stderr)
                sys.exit(1)
            await _print_chats(client)
        finally:
            await client.disconnect()
        return

    client = TelegramClient(StringSession(), api_id, api_hash)
    try:
        await client.start()
        session_str = client.session.save()
        print("\n" + "=" * 64)
        print("ГОТОВО! Ваша TG_STRING_SESSION (никому не передавайте):")
        print(session_str)
        print("=" * 64)
        print("Скопируйте эту строку в локальный .env и в GitHub Secrets (TG_STRING_SESSION).\n")

        answer = input("Показать список ваших чатов и каналов с @username и chat_id? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes", "д", "да"):
            await _print_chats(client)
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Генерация TG_STRING_SESSION для Telethon и просмотр списка чатов."
    )
    parser.add_argument(
        "--list-chats",
        action="store_true",
        help="Использовать существующую TG_STRING_SESSION и вывести список чатов/каналов.",
    )
    args = parser.parse_args()
    asyncio.run(_run(list_only=args.list_chats))


if __name__ == "__main__":
    main()
