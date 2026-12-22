"""Public Telegram channel collector via t.me/s/ web preview (no account required)."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html import unescape
import logging
import re
import time

import httpx

from .config import MAX_ORDER_AGE_HOURS, OrderItem, TelegramChatConfig, TelegramConfig
from .filters import extract_canonical_order_key, extract_contact_username
from .rss_source import html_to_text
from .state import StateStore

log = logging.getLogger(__name__)

_POST_ID_RE = re.compile(r'data-post="([^/"]+)/(\d+)"')
_TEXT_DIV_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
    flags=re.DOTALL,
)
_HREF_RE = re.compile(r'<a\b[^>]*\bhref="([^"]+)"', re.IGNORECASE)
_TIME_RE = re.compile(r'<time[^>]+datetime="([^"]+)"')


def parse_telegram_web_html(
    raw_html: str,
    username: str,
    title: str,
    last_id: int | None,
    initial_fetch_limit: int = 15,
    initial_max_age_hours: int = 24,
) -> tuple[list[OrderItem], int | None]:
    """Parse public channel posts from t.me/s/<username> HTML."""
    blocks = raw_html.split('class="tgme_widget_message_wrap')
    if len(blocks) <= 1:
        return [], last_id

    parsed_posts: dict[int, OrderItem] = {}
    seen_id = last_id
    cutoff = datetime.now(timezone.utc) - timedelta(hours=initial_max_age_hours)
    for block in blocks[1:]:
        id_match = _POST_ID_RE.search(block)
        if not id_match or id_match.group(1).casefold() != username.casefold():
            continue
        msg_id = int(id_match.group(2))
        seen_id = max(seen_id or 0, msg_id)
        if last_id is not None and msg_id <= last_id:
            continue
        text_match = _TEXT_DIV_RE.search(block)
        if not text_match:
            continue
        raw_text = text_match.group(1)
        text = html_to_text(raw_text)
        if not text:
            continue

        published_at = None
        time_match = _TIME_RE.search(block)
        if time_match:
            try:
                date = datetime.fromisoformat(time_match.group(1).replace("Z", "+00:00"))
                if date.tzinfo is not None:
                    published_at = date.astimezone(timezone.utc)
            except ValueError:
                pass
        if last_id is None and (published_at is None or published_at < cutoff):
            continue

        url = f"https://t.me/{username}/{msg_id}"
        for href in _HREF_RE.findall(raw_text):
            link = unescape(href)
            if link.startswith(("https://", "http://")) and extract_canonical_order_key(link):
                url = link
                break
        parsed_posts[msg_id] = OrderItem(
            source_type="telegram",
            source_title=title,
            item_id=f"@{username}:{msg_id}",
            text=text,
            url=url,
            author_username=extract_contact_username(text, exclude_username=username),
            published_at=published_at,
            telegram_target=username.lower(),
            telegram_message_id=msg_id,
        )

    items = [parsed_posts[msg_id] for msg_id in sorted(parsed_posts)]
    return (items[-initial_fetch_limit:] if last_id is None else items), seen_id


async def fetch_telegram_web_items(
    tg_cfg: TelegramConfig,
    state: StateStore,
    client: httpx.AsyncClient | None = None,
    scan_ids: dict[str, int] | None = None,
    *,
    on_batch: Callable[[list[OrderItem], dict[str, int]], None] | None = None,
) -> list[OrderItem]:
    """Fetch public Telegram channels via https://t.me/s/<username>."""
    enabled_chats = [
        c for c in tg_cfg.chats if c.enabled
        and re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", c.target)
        and not c.target.lower().endswith("bot")
    ]
    if not enabled_chats or state.backoff_until("telegram:web") > time.time():
        return []

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )

    all_items: list[OrderItem] = []
    attempted = 0
    with_posts = 0
    incomplete = 0
    chats = iter(enabled_chats)
    pace = asyncio.Lock()
    next_start = 0.0

    async def scan_chat(chat: TelegramChatConfig) -> None:
        nonlocal attempted, with_posts, incomplete
        username = chat.target.lstrip("@").strip()
        attempted += 1
        try:
            last_id = state.get_telegram_last_id(chat.target)
            pages: dict[int, OrderItem] = {}
            high_water = last_id
            before = None
            complete = False
            cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_ORDER_AGE_HOURS)
            for _ in range(10):
                if state.backoff_until("telegram:web") > time.time():
                    break
                try:
                    resp = await http.get(
                        f"https://t.me/s/{username}",
                        params={"before": before} if before else None,
                    )
                except httpx.HTTPError as exc:
                    log.warning("t.me public history request failed (%s).", type(exc).__name__)
                    break
                if resp.status_code == 429:
                    hint = resp.headers.get("Retry-After", "")
                    delay = max(60, int(hint)) if re.fullmatch(r"[0-9]{1,6}", hint) else 300
                    state.set_backoff("telegram:web", max(
                        state.backoff_until("telegram:web"), time.time() + delay,
                    ))
                    log.warning("t.me public preview rate limit; waiting %ds.", delay)
                    break
                if resp.status_code != 200:
                    log.warning("t.me/s/%s HTTP %d.", username, resp.status_code)
                    break
                ids = [
                    int(msg_id) for name, msg_id in _POST_ID_RE.findall(resp.text)
                    if name.casefold() == username.casefold()
                ]
                if before is None and ids:
                    with_posts += 1
                items, newest = parse_telegram_web_html(
                    resp.text, username, chat.title or chat.target, last_id,
                    tg_cfg.initial_fetch_limit, tg_cfg.initial_max_age_hours,
                )
                for item in items:
                    if item.telegram_message_id is not None:
                        pages[item.telegram_message_id] = item
                if newest is not None:
                    high_water = max(high_water or 0, newest)
                if (
                    last_id is None
                    or (ids and min(ids) <= last_id + 1)
                    or any(item.published_at and item.published_at < cutoff for item in items)
                ):
                    complete = True
                    break
                if not ids or (before is not None and min(ids) >= before):
                    break
                before = min(ids)

            chat_scans: dict[str, int] = {}
            if complete and high_water is not None:
                chat_scans[username.lower()] = high_water
                if scan_ids is not None:
                    scan_ids.update(chat_scans)
            elif pages:
                incomplete += 1
                log.warning("Incomplete t.me/s/%s history; leaving cursor unchanged.", username)
            posts = [pages[msg_id] for msg_id in sorted(pages)]
            if on_batch is None:
                all_items.extend(posts)
            else:
                on_batch(posts, chat_scans)
        except Exception as exc:
            log.warning("Failed to fetch t.me public history (%s).", type(exc).__name__)

    async def worker() -> None:
        nonlocal next_start
        loop = asyncio.get_running_loop()
        while True:
            async with pace:
                chat = next(chats, None)
                if chat is None:
                    return
                await asyncio.sleep(max(0, next_start - loop.time()))
                if state.backoff_until("telegram:web") > time.time():
                    return
                next_start = loop.time() + 0.5
            await scan_chat(chat)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(4, len(enabled_chats))):
                group.create_task(worker())
    finally:
        log.info(
            "Telegram web coverage: eligible=%d attempted=%d with_posts=%d incomplete=%d",
            len(enabled_chats), attempted, with_posts, incomplete,
        )
        if owns_client:
            await http.aclose()

    return all_items
