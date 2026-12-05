"""Passive Telegram message collector using Telethon + StringSession."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import random
import re
from typing import Any

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    PeerIdInvalidError,
    RPCError,
    SessionExpiredError,
    SessionRevokedError,
    UnauthorizedError,
    UserDeactivatedBanError,
    UserDeactivatedError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl.types import User

from .config import EnvSettings, OrderItem, TelegramChatConfig, TelegramConfig
from .filters import extract_contact_username
from .state import StateStore

log = logging.getLogger(__name__)

_CRITICAL_AUTH_ERRORS = (
    AuthKeyUnregisteredError,
    AuthKeyDuplicatedError,
    SessionRevokedError,
    SessionExpiredError,
    UserDeactivatedError,
    UserDeactivatedBanError,
    UnauthorizedError,
)

_SKIPPABLE_CHAT_ERRORS = (
    ChannelPrivateError,
    ChatAdminRequiredError,
    UsernameNotOccupiedError,
    UsernameInvalidError,
    PeerIdInvalidError,
    ValueError,
)


class CriticalTelegramError(RuntimeError):
    """Raised when Telegram session is invalid, revoked, or banned."""


def _parse_target(target: str) -> str | int:
    cleaned = target.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return cleaned


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")


def _is_self_bot_url(url: str, bot_username: str | None) -> bool:
    if not bot_username:
        return False
    bot_low = bot_username.lower().lstrip("@")
    if not bot_low:
        return False
    return bool(
        re.search(
            rf"(?:^|//)(?:www\.)?(?:t\.me|telegram\.me)/{re.escape(bot_low)}(?:$|[/?#])",
            url,
            re.IGNORECASE,
        )
    )


def _extract_bot_order_url(msg: Any, text: str, bot_username: str | None) -> str | None:
    """Extract the real external/order URL from a bot message (buttons, text entities, or raw text)."""
    # 1. Inline URL buttons (skip links pointing back to the aggregator bot itself)
    reply_markup = getattr(msg, "reply_markup", None)
    rows = getattr(reply_markup, "rows", None) if reply_markup is not None else None
    if rows:
        for row in rows:
            for btn in getattr(row, "buttons", None) or []:
                btn_url = getattr(btn, "url", None)
                if (
                    isinstance(btn_url, str)
                    and btn_url.startswith(("http://", "https://"))
                    and not _is_self_bot_url(btn_url, bot_username)
                ):
                    return btn_url

    # 2. Hidden hyperlinks in message entities (MessageEntityTextUrl)
    entities = getattr(msg, "entities", None) or []
    for ent in entities:
        ent_url = getattr(ent, "url", None)
        if (
            isinstance(ent_url, str)
            and ent_url.startswith(("http://", "https://"))
            and not _is_self_bot_url(ent_url, bot_username)
        ):
            return ent_url

    # 3. Plain URLs in message text
    for match in _URL_IN_TEXT_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:")
        if not _is_self_bot_url(candidate, bot_username):
            return candidate

    return None


def _build_message_url(entity: Any, message_id: int, msg: Any = None, text: str = "") -> str | None:
    if isinstance(entity, User):
        return _extract_bot_order_url(msg, text, getattr(entity, "username", None))
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    entity_id = getattr(entity, "id", None)
    if entity_id is not None:
        internal_id = str(entity_id).removeprefix("-100")
        if internal_id.isdigit():
            return f"https://t.me/c/{internal_id}/{message_id}"
    return None


async def _extract_author_username(
    msg: Any,
    text: str,
    chat_username: str | None,
) -> str | None:
    sender = getattr(msg, "sender", None)
    if sender is None:
        try:
            sender = await msg.get_sender()
        except Exception:
            sender = None

    if isinstance(sender, User) and getattr(sender, "username", None):
        return str(sender.username).lstrip("@")

    return extract_contact_username(text, exclude_username=chat_username)


async def _fetch_single_chat(
    client: TelegramClient,
    chat_cfg: TelegramChatConfig,
    tg_cfg: TelegramConfig,
    state: StateStore,
    entity_cache: dict[str, Any] | None = None,
) -> list[OrderItem]:
    cache_key = chat_cfg.target.strip().lower()
    entity = entity_cache.get(cache_key) if entity_cache is not None else None
    if entity is None:
        entity = await client.get_entity(_parse_target(chat_cfg.target))
        if entity_cache is not None:
            entity_cache[cache_key] = entity
    chat_username = getattr(entity, "username", None)
    last_id = state.get_telegram_last_id(chat_cfg.target)

    raw_messages: list[Any] = []
    if last_id is None:
        # Cold start: fetch last N messages, keep only those within initial_max_age_hours
        async for msg in client.iter_messages(entity, limit=tg_cfg.initial_fetch_limit):
            raw_messages.append(msg)
    else:
        async for msg in client.iter_messages(
            entity,
            min_id=last_id,
            limit=tg_cfg.max_messages_per_chat,
        ):
            raw_messages.append(msg)

    if not raw_messages:
        return []

    max_id = max(int(m.id) for m in raw_messages if getattr(m, "id", None) is not None)
    if max_id > 0:
        state.set_telegram_last_id(chat_cfg.target, max_id)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=tg_cfg.initial_max_age_hours)
    items: list[OrderItem] = []

    is_user_dialog = isinstance(entity, User)

    # Process oldest to newest for natural notification order
    for msg in reversed(raw_messages):
        if is_user_dialog and getattr(msg, "out", False):
            continue
        text = (getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "").strip()
        if not text:
            continue

        msg_date: datetime | None = getattr(msg, "date", None)
        if msg_date is not None and msg_date.tzinfo is None:
            msg_date = msg_date.replace(tzinfo=timezone.utc)

        if last_id is None and msg_date is not None and msg_date < cutoff:
            continue

        author_username = await _extract_author_username(msg, text, chat_username)
        items.append(
            OrderItem(
                source_type="telegram",
                source_title=chat_cfg.title,
                item_id=f"{chat_cfg.target}:{msg.id}",
                text=text,
                url=_build_message_url(entity, int(msg.id), msg=msg, text=text),
                author_username=author_username,
                published_at=msg_date,
            )
        )

    return items


_TRANSIENT_NET_ERRORS = (ConnectionError, TimeoutError, OSError)


class TelegramCollector:
    """Persistent Telethon collector that reuses connection and entity cache across shift cycles."""

    def __init__(self, tg_cfg: TelegramConfig, env: EnvSettings) -> None:
        self.tg_cfg = tg_cfg
        self.env = env
        self._client: TelegramClient | None = None
        self._authorized: bool = False
        self._dialogs_loaded: bool = False
        self._entity_cache: dict[str, Any] = {}
        self.unjoined_chats: list[TelegramChatConfig] = []

    async def _reset_client(self) -> None:
        client = self._client
        self._client = None
        self._authorized = False
        self._dialogs_loaded = False
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _warm_dialog_cache(self, client: TelegramClient) -> None:
        """Load all joined chats/channels/bots in 1 RPC to avoid ResolveUsername FloodWait."""
        if self._dialogs_loaded:
            return
        count = 0
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            count += 1
            username = getattr(entity, "username", None)
            if username:
                self._entity_cache[f"@{username.lower()}"] = entity
                self._entity_cache[username.lower()] = entity
            dialog_id = getattr(dialog, "id", None)
            if dialog_id is not None:
                self._entity_cache[str(dialog_id)] = entity
        self._dialogs_loaded = True
        log.info("Loaded %d Telegram dialogs into local entity cache (0 ResolveUsername calls).", count)

    async def _ensure_connected(self) -> TelegramClient:
        if self._client is not None and self._client.is_connected() and self._authorized:
            return self._client

        assert self.env.tg_api_id is not None
        assert self.env.tg_api_hash is not None
        assert self.env.tg_string_session is not None

        if self._client is None:
            try:
                session = StringSession(self.env.tg_string_session)
            except Exception as exc:
                raise CriticalTelegramError(f"Invalid TG_STRING_SESSION format: {exc}") from exc
            self._client = TelegramClient(session, self.env.tg_api_id, self.env.tg_api_hash)

        if not self._client.is_connected():
            await self._client.connect()

        if not self._authorized:
            if not await self._client.is_user_authorized():
                raise CriticalTelegramError(
                    "Telegram сессия не авторизована (отозвана или устарела). "
                    "Перевыпустите TG_STRING_SESSION через generate_session.py."
                )
            self._authorized = True

        return self._client

    async def fetch_items(self, state: StateStore) -> list[OrderItem]:
        """Collect new messages from enabled Telegram chats passively."""
        enabled_chats = [c for c in self.tg_cfg.chats if c.enabled]
        if not enabled_chats:
            log.info("No enabled Telegram chats in config; skipping Telegram.")
            return []

        if not self.env.has_telegram_credentials:
            log.warning(
                "Telegram credentials (TG_API_ID, TG_API_HASH, TG_STRING_SESSION) are not set; "
                "skipping Telegram source."
            )
            return []

        try:
            client = await self._ensure_connected()
            await self._warm_dialog_cache(client)
        except _CRITICAL_AUTH_ERRORS as exc:
            await self._reset_client()
            raise CriticalTelegramError(
                f"Критическая ошибка Telegram ({type(exc).__name__}): {exc}"
            ) from exc
        except _TRANSIENT_NET_ERRORS as exc:
            log.warning(
                "Transient Telegram connection error (%s); will reconnect next cycle.",
                type(exc).__name__,
            )
            await self._reset_client()
            return []

        joined_chats: list[TelegramChatConfig] = []
        unjoined_chats: list[TelegramChatConfig] = []
        for chat_cfg in enabled_chats:
            key = chat_cfg.target.strip().lower()
            if key in self._entity_cache or key.lstrip("@") in self._entity_cache:
                joined_chats.append(chat_cfg)
            else:
                unjoined_chats.append(chat_cfg)

        self.unjoined_chats = unjoined_chats
        log.info(
            "Telegram routing: %d joined chat(s) via Telethon, %d unjoined -> public t.me/s/ fallback.",
            len(joined_chats),
            len(unjoined_chats),
        )

        all_items: list[OrderItem] = []
        lo, hi = self.tg_cfg.pause_between_chats_sec
        for idx, chat_cfg in enumerate(joined_chats):
            if idx > 0 and hi > 0:
                await asyncio.sleep(random.uniform(lo, hi))

            for attempt in range(2):
                try:
                    chat_items = await _fetch_single_chat(
                        client,
                        chat_cfg,
                        self.tg_cfg,
                        state,
                        entity_cache=self._entity_cache,
                    )
                    log.info(
                        "Telegram chat '%s' (%s): %d new message(s).",
                        chat_cfg.title,
                        chat_cfg.target,
                        len(chat_items),
                    )
                    all_items.extend(chat_items)
                    break
                except _CRITICAL_AUTH_ERRORS as exc:
                    await self._reset_client()
                    raise CriticalTelegramError(
                        f"Критическая ошибка Telegram ({type(exc).__name__}): {exc}"
                    ) from exc
                except _TRANSIENT_NET_ERRORS as exc:
                    log.warning(
                        "Transient Telegram network error on '%s' (%s); resetting client.",
                        chat_cfg.target,
                        type(exc).__name__,
                    )
                    await self._reset_client()
                    return all_items
                except FloodWaitError as exc:
                    wait_sec = int(getattr(exc, "seconds", 0))
                    if attempt == 0 and wait_sec <= 60:
                        log.warning(
                            "FloodWait %ds on '%s'; sleeping and retrying once.",
                            wait_sec,
                            chat_cfg.target,
                        )
                        await asyncio.sleep(wait_sec + 1)
                        continue
                    log.warning(
                        "FloodWait %ds on '%s' is too long; pausing remaining Telethon chats this cycle.",
                        wait_sec,
                        chat_cfg.target,
                    )
                    return all_items
                except _SKIPPABLE_CHAT_ERRORS as exc:
                    log.warning(
                        "Cannot access Telegram chat '%s' (%s): %s. Skipping.",
                        chat_cfg.title,
                        chat_cfg.target,
                        exc,
                    )
                    break
                except RPCError as exc:
                    log.warning(
                        "Telegram RPC error on '%s' (%s): %s. Skipping.",
                        chat_cfg.title,
                        chat_cfg.target,
                        exc,
                    )
                    break

        return all_items

    async def close(self) -> None:
        await self._reset_client()


async def fetch_telegram_items(
    tg_cfg: TelegramConfig,
    env: EnvSettings,
    state: StateStore,
) -> list[OrderItem]:
    """One-shot wrapper around TelegramCollector for standalone callers."""
    collector = TelegramCollector(tg_cfg, env)
    try:
        return await collector.fetch_items(state)
    finally:
        await collector.close()
