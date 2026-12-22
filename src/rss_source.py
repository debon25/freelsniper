"""RSS feed collector with HTML-to-text cleanup."""
from __future__ import annotations

from collections.abc import Callable
from calendar import timegm
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import logging
import time
import re

import feedparser
import httpx

from .config import MAX_ORDER_AGE_HOURS, OrderItem, RssFeedConfig
from .filters import extract_contact_username
from .state import StateStore

log = logging.getLogger(__name__)

_BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_LINE_SPACES_RE = re.compile(r"[ \t]+")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style"):
            self._skip_depth += 1
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts).replace("\xa0", " ")
        lines = [_LINE_SPACES_RE.sub(" ", line).strip() for line in raw.splitlines()]
        joined = "\n".join(lines)
        return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def html_to_text(raw_html: str) -> str:
    """Convert HTML snippet to clean plain text."""
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def parse_rss_bytes(
    xml_bytes: bytes,
    feed: RssFeedConfig,
    state: StateStore | None = None,
    max_age_hours: int | None = None,
) -> list[OrderItem]:
    """Parse RSS/Atom XML bytes into unseen OrderItem objects."""
    parsed = feedparser.parse(xml_bytes)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"Malformed RSS feed '{feed.name}': {parsed.bozo_exception}")

    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        if max_age_hours is not None
        else None
    )
    items: list[OrderItem] = []
    for entry in parsed.entries:
        entry_id = str(entry.get("id") or entry.get("guid") or entry.get("link") or "").strip()
        if not entry_id:
            continue
        if state is not None and state.is_rss_seen(feed.url, entry_id):
            continue

        title = html_to_text(str(entry.get("title") or ""))
        raw_desc = str(entry.get("summary") or entry.get("description") or "")
        if not raw_desc and entry.get("content"):
            content_list = entry.get("content")
            if isinstance(content_list, list) and content_list:
                raw_desc = str(content_list[0].get("value") or "")
        body = html_to_text(raw_desc)

        if title and body:
            if body.lower().startswith(title.lower()):
                full_text = body
            else:
                full_text = f"{title}\n\n{body}"
        else:
            full_text = title or body

        if not full_text:
            continue

        published_at: datetime | None = None
        parsed_time = entry.get("published_parsed") or entry.get("updated_parsed")
        if parsed_time:
            try:
                published_at = datetime.fromtimestamp(timegm(parsed_time), tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                published_at = None

        if cutoff is not None and published_at is not None and published_at < cutoff:
            if state is not None:
                state.mark_rss_seen(feed.url, entry_id)
            continue

        link = str(entry.get("link") or "").strip() or None
        author_username = extract_contact_username(full_text)

        items.append(
            OrderItem(
                source_type="rss",
                source_title=feed.name,
                item_id=f"{feed.url}|{entry_id}",
                text=full_text,
                url=link,
                author_username=author_username,
                published_at=published_at,
                title=title or None,
            )
        )

    return items


async def fetch_rss_items(
    feeds: list[RssFeedConfig],
    state: StateStore,
    client: httpx.AsyncClient | None = None,
    *,
    on_batch: Callable[[list[OrderItem]], None] | None = None,
) -> list[OrderItem]:
    """Fetch all enabled RSS feeds. Logs and skips individual feed errors."""
    enabled_feeds = [f for f in feeds if f.enabled]
    if not enabled_feeds:
        return []

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        },
    )

    all_items: list[OrderItem] = []
    try:
        for feed in enabled_feeds:
            if state.backoff_until(f"rss:{feed.url}") > time.time():
                continue
            try:
                resp = await http.get(feed.url)
                if resp.status_code != 200:
                    if resp.status_code in {403, 429}:
                        state.set_backoff(f"rss:{feed.url}", time.time() + 3600)
                    log.warning("RSS feed '%s' HTTP %d.", feed.name, resp.status_code)
                    continue
                feed_items = parse_rss_bytes(
                    resp.content,
                    feed,
                    state=state,
                    max_age_hours=MAX_ORDER_AGE_HOURS,
                )
                log.info("RSS feed '%s': %d new item(s).", feed.name, len(feed_items))
                if on_batch is None:
                    all_items.extend(feed_items)
                else:
                    on_batch(feed_items)
            except Exception as exc:
                log.warning("Failed to fetch/parse RSS feed '%s' (%s): %s", feed.name, feed.url, exc)
    finally:
        if owns_client:
            await http.aclose()

    return all_items
