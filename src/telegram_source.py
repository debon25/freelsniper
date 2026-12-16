"""Passive Telegram message collector using Telethon + StringSession."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
import random
import re
import time
from urllib.parse import urlsplit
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

from .config import MAX_ORDER_AGE_HOURS, EnvSettings, OrderItem, TelegramChatConfig, TelegramConfig
from .filters import extract_canonical_order_key, extract_contact_username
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
    candidates = []
    for row in getattr(getattr(msg, "reply_markup", None), "rows", None) or []:
        candidates.extend(getattr(button, "url", None) for button in row.buttons)
    candidates.extend(getattr(entity, "url", None) for entity in getattr(msg, "entities", None) or [])
    candidates.extend(match.group(0).rstrip(".,;:") for match in _URL_IN_TEXT_RE.finditer(text))

    best_link = None
    best_score = 0
    for url in candidates:
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        if _is_self_bot_url(url, bot_username):
            continue
        try:
            host = urlsplit(url).hostname
        except ValueError:
            continue
        if not host:
            continue
        score = 1 if host.removeprefix("www.") in {"t.me", "telegram.me"} else 2
        if extract_canonical_order_key(url):
            score = 3
        if score > best_score:
            best_link, best_score = url, score
    return best_link


def _build_message_url(entity: Any, message_id: int, msg: Any = None, text: str = "") -> str | None:
    username = getattr(entity, "username", None)
    external_url = _extract_bot_order_url(msg, text, username)
    if isinstance(entity, User):
        return external_url
    if extract_canonical_order_key(external_url):
        return external_url
    if username:
        return f"https://t.me/{username}/{message_id}"
    entity_id = getattr(entity, "id", None)
    if entity_id is not None:
        internal_id = str(entity_id).removeprefix("-100")
        if internal_id.isdigit():
            return f"https://t.me/c/{internal_id}/{message_id}"
    return None


def _extract_author_username(msg: Any, text: str, chat_username: str | None) -> str | None:
    sender = getattr(msg, "sender", None)
    if isinstance(sender, User) and getattr(sender, "username", None):
        username = str(sender.username).lstrip("@")
        if username.casefold() != (chat_username or "").casefold():
            return username
    return extract_contact_username(text, exclude_username=chat_username)


def _message_date(msg: Any) -> datetime | None:
    date = getattr(msg, "date", None)
    if date is not None and date.tzinfo is None:
        return date.replace(tzinfo=timezone.utc)
    return date


async def _fetch_single_chat(
    client: TelegramClient,
    chat_cfg: TelegramChatConfig,
    tg_cfg: TelegramConfig,
    state: StateStore,
    entity_cache: dict[str, Any],
    scan_ids: dict[str, int],
) -> list[OrderItem]:
    cache_key = chat_cfg.target.strip().lower().lstrip("@")
    entity = entity_cache[cache_key]
    chat_username = getattr(entity, "username", None)
    last_id = state.get_telegram_last_id(chat_cfg.target)

    raw_messages = []
    if last_id is None:
        async for msg in client.iter_messages(entity, limit=tg_cfg.initial_fetch_limit):
            raw_messages.append(msg)
        raw_messages.reverse()
    else:
        limit = tg_cfg.max_messages_per_chat
        async for msg in client.iter_messages(entity, min_id=last_id, limit=limit, reverse=True):
            raw_messages.append(msg)

        expiry = datetime.now(timezone.utc) - timedelta(hours=MAX_ORDER_AGE_HOURS)
        if len(raw_messages) == limit and limit > 0 and all(
            (date := _message_date(msg)) is not None and date < expiry for msg in raw_messages
        ):
            expired_id = int(raw_messages[-1].id)
            # Telethon gives an ID offset precedence over a date offset.
            # A date-only scan jumps past pages that cannot contain deliverable orders.
            raw_messages = [
                msg async for msg in client.iter_messages(entity, offset_date=expiry, limit=limit, reverse=True)
                if int(msg.id) > expired_id
            ]
            if not raw_messages:
                async for msg in client.iter_messages(entity, limit=1):
                    date = _message_date(msg)
                    if date is not None and date < expiry:
                        expired_id = max(expired_id, int(msg.id))
                scan_ids[cache_key] = expired_id
                return []

    if not raw_messages:
        return []
    max_id = max(int(msg.id) for msg in raw_messages)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=tg_cfg.initial_max_age_hours)
    items: list[OrderItem] = []

    is_user_dialog = isinstance(entity, User)

    # Process oldest to newest for natural notification order
    for msg in raw_messages:
        if is_user_dialog and getattr(msg, "out", False):
            continue
        text = (getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "").strip()
        url = _build_message_url(entity, int(msg.id), msg=msg, text=text)
        if not text:
            if not url or not extract_canonical_order_key(url):
                continue
            text = url

        msg_date = _message_date(msg)

        if last_id is None and msg_date is not None and msg_date < cutoff:
            continue

        author_username = _extract_author_username(msg, text, chat_username)
        items.append(
            OrderItem(
                source_type="telegram",
                source_title=chat_cfg.title,
                item_id=f"{chat_cfg.target}:{msg.id}",
                text=text,
                url=url,
                author_username=author_username,
                published_at=msg_date,
                telegram_target=cache_key,
                telegram_message_id=int(msg.id),
            )
        )

    scan_ids[cache_key] = max_id
    return items


_TRANSIENT_NET_ERRORS = (ConnectionError, TimeoutError, OSError)


class TelegramCollector:
    """Persistent Telethon collector that reuses connection and entity cache across shift cycles."""

    def __init__(self, tg_cfg: TelegramConfig, env: EnvSettings) -> None:
        self.tg_cfg = tg_cfg
        self.env = env
        self._client: TelegramClient | None = None
        self._authorized: bool = False
        self._dialogs_refresh_at = 0.0
        self._entity_cache: dict[str, Any] = {}
        self.unjoined_chats: list[TelegramChatConfig] = []

    async def _reset_client(self) -> None:
        client = self._client
        self._client = None
        self._authorized = False
        self._dialogs_refresh_at = 0.0
        self._entity_cache.clear()
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _warm_dialog_cache(self, client: TelegramClient) -> None:
        """Load all joined chats/channels/bots in 1 RPC to avoid ResolveUsername FloodWait."""
        if time.monotonic() < self._dialogs_refresh_at:
            return
        count = 0
        entities: dict[str, Any] = {}
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            count += 1
            username = getattr(entity, "username", None)
            if username:
                entities[username.lower()] = entity
            dialog_id = getattr(dialog, "id", None)
            if dialog_id is not None:
                entities[str(dialog_id)] = entity
        self._entity_cache = entities
        self._dialogs_refresh_at = time.monotonic() + 1800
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
                raise CriticalTelegramError("Invalid TG_STRING_SESSION format.") from exc
            self._client = TelegramClient(
                session, self.env.tg_api_id, self.env.tg_api_hash, flood_sleep_threshold=0,
            )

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

    async def fetch_items(
        self, state: StateStore, scan_ids: dict[str, int], *,
        on_batch: Callable[[list[OrderItem], dict[str, int]], None] | None = None,
        on_routed: Callable[[list[TelegramChatConfig]], None] | None = None,
    ) -> list[OrderItem]:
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

        self.unjoined_chats = enabled_chats
        if state.backoff_until("telegram:history") > time.time():
            self.unjoined_chats = [c for c in enabled_chats if c.target.lstrip("@").lower() not in self._entity_cache]
            return []

        try:
            client = await self._ensure_connected()
            await self._warm_dialog_cache(client)
        except FloodWaitError as exc:
            self._pause_after_flood(state, exc)
            return []
        except (CriticalTelegramError, *_CRITICAL_AUTH_ERRORS) as exc:
            await self._reset_client()
            if isinstance(exc, CriticalTelegramError):
                raise
            raise CriticalTelegramError(
                f"Критическая ошибка Telegram ({type(exc).__name__})."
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
            key = chat_cfg.target.strip().lower().lstrip("@")
            if key in self._entity_cache:
                joined_chats.append(chat_cfg)
            else:
                unjoined_chats.append(chat_cfg)

        self.unjoined_chats = unjoined_chats
        if on_routed is not None:
            on_routed(unjoined_chats)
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

            try:
                chat_scans = scan_ids if on_batch is None else {}
                items = await _fetch_single_chat(
                    client, chat_cfg, self.tg_cfg, state, self._entity_cache, chat_scans,
                )
                if on_batch is None:
                    all_items.extend(items)
                else:
                    on_batch(items, chat_scans)
            except _CRITICAL_AUTH_ERRORS as exc:
                await self._reset_client()
                raise CriticalTelegramError(
                    f"Критическая ошибка Telegram ({type(exc).__name__})."
                ) from exc
            except _TRANSIENT_NET_ERRORS as exc:
                log.warning("Telegram network error (%s); resetting client.", type(exc).__name__)
                await self._reset_client()
                break
            except FloodWaitError as exc:
                self._pause_after_flood(state, exc)
                break
            except (*_SKIPPABLE_CHAT_ERRORS, RPCError) as exc:
                log.warning("Cannot read Telegram source %s (%s).", chat_cfg.target, type(exc).__name__)

        return all_items

    @staticmethod
    def _pause_after_flood(state: StateStore, exc: FloodWaitError) -> None:
        wait_sec = max(1, int(exc.seconds))
        state.set_backoff("telegram:history", time.time() + wait_sec + 1)
        log.warning("Telegram FloodWait %ds; pausing Telethon until expiry.", wait_sec)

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
        return await collector.fetch_items(state, {})
    finally:
        await collector.close()
