"""Public Telegram channel collector via t.me/s/ web preview (no account required)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re

import httpx

from .config import OrderItem, TelegramConfig
from .rss_source import html_to_text
from .state import StateStore

log = logging.getLogger(__name__)

_POST_ID_RE = re.compile(r'data-post="([^/"]+)/(\d+)"')
_TEXT_DIV_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
    flags=re.DOTALL,
)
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

    parsed_posts: list[tuple[int, str, datetime | None]] = []
    for block in blocks[1:]:
        id_match = _POST_ID_RE.search(block)
        if not id_match:
            continue
        msg_id = int(id_match.group(2))

        text_match = _TEXT_DIV_RE.search(block)
        if not text_match:
            continue
        text = html_to_text(text_match.group(1))
        if not text:
            continue

        published_at: datetime | None = None
        time_match = _TIME_RE.search(block)
        if time_match:
            try:
                published_at = datetime.fromisoformat(
                    time_match.group(1).replace("Z", "+00:00")
                ).astimezone(timezone.utc)
            except ValueError:
                published_at = None

        parsed_posts.append((msg_id, text, published_at))

    if not parsed_posts:
        return [], last_id

    parsed_posts.sort(key=lambda p: p[0])
    max_seen_id = max(p[0] for p in parsed_posts)
    new_last_id = max(last_id or 0, max_seen_id)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=initial_max_age_hours)
    items: list[OrderItem] = []

    if last_id is None:
        # Cold start: only last N posts not older than initial_max_age_hours
        candidates = parsed_posts[-initial_fetch_limit:]
        for msg_id, text, published_at in candidates:
            if published_at is not None and published_at < cutoff:
                continue
            items.append(
                OrderItem(
                    source_type="telegram",
                    source_title=title,
                    item_id=f"@{username}:{msg_id}",
                    text=text,
                    url=f"https://t.me/{username}/{msg_id}",
                    published_at=published_at,
                )
            )
    else:
        for msg_id, text, published_at in parsed_posts:
            if msg_id <= last_id:
                continue
            items.append(
                OrderItem(
                    source_type="telegram",
                    source_title=title,
                    item_id=f"@{username}:{msg_id}",
                    text=text,
                    url=f"https://t.me/{username}/{msg_id}",
                    published_at=published_at,
                )
            )

    return items, new_last_id


async def fetch_telegram_web_items(
    tg_cfg: TelegramConfig,
    state: StateStore,
    client: httpx.AsyncClient | None = None,
) -> list[OrderItem]:
    """Fetch public Telegram channels via https://t.me/s/<username>."""
    enabled_chats = [c for c in tg_cfg.chats if c.enabled and c.target.startswith("@")]
    if not enabled_chats:
        return []

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )

    all_items: list[OrderItem] = []
    try:
        for idx, chat in enumerate(enabled_chats):
            username = chat.target.lstrip("@").strip()
            if not username:
                continue
            try:
                resp = await http.get(f"https://t.me/s/{username}")
                if resp.status_code != 200:
                    log.debug("t.me/s/%s returned HTTP %d; skipping.", username, resp.status_code)
                    continue
                last_id = state.get_telegram_last_id(chat.target)
                items, new_last_id = parse_telegram_web_html(
                    resp.text,
                    username=username,
                    title=chat.title or chat.target,
                    last_id=last_id,
                    initial_fetch_limit=tg_cfg.initial_fetch_limit,
                    initial_max_age_hours=tg_cfg.initial_max_age_hours,
                )
                if new_last_id is not None:
                    state.set_telegram_last_id(chat.target, new_last_id)
                if items:
                    log.info("Telegram web '@%s': %d new post(s).", username, len(items))
                    all_items.extend(items)
            except Exception as exc:
                log.warning("Failed to fetch t.me/s/%s: %s", username, exc)

            if idx < len(enabled_chats) - 1:
                await asyncio.sleep(0.5)
    finally:
        if owns_client:
            await http.aclose()

    return all_items
