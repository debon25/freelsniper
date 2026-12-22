"""Reddit freelance hiring collector via Arctic Shift public API (no OAuth required)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re
import time

import httpx

from .config import MAX_ORDER_AGE_HOURS, OrderItem
from .state import StateStore

log = logging.getLogger(__name__)

REDDIT_SUBREDDITS: tuple[str, ...] = (
    "forhire",
    "slavelabour",
    "DoneDirtCheap",
    "Jobs4Bitcoins",
    "PythonJobs",
    "remotepython",
)

_NO_TAG_REQUIRED_SUBS = frozenset({"pythonjobs", "remotepython"})

ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"

_HIRING_TAG_RE = re.compile(r"\[\s*(?:hiring|task)\s*\]", re.IGNORECASE)
_OFFER_TAG_RE = re.compile(r"\[\s*(?:for\s*hire|offer)\s*\]", re.IGNORECASE)


def parse_reddit_posts(
    posts: list[dict],
    subreddit: str,
    state: StateStore | None = None,
) -> list[OrderItem]:
    """Parse Arctic Shift post dicts into OrderItem objects, keeping only [Hiring]/[Task] posts."""
    feed_key = f"reddit:r/{subreddit}"
    items: list[OrderItem] = []

    for post in posts:
        if not isinstance(post, dict):
            continue
        post_id = str(post.get("id") or "").strip()
        if not post_id:
            continue
        if state is not None and state.is_rss_seen(feed_key, post_id):
            continue

        title = str(post.get("title") or "").strip()
        if not title:
            continue

        # Strictly keep client hiring/task posts and skip freelancer offers/resumes
        needs_tag = subreddit.lower() not in _NO_TAG_REQUIRED_SUBS
        if _OFFER_TAG_RE.search(title) or (needs_tag and not _HIRING_TAG_RE.search(title)):
            if state is not None:
                state.mark_rss_seen(feed_key, post_id)
            continue

        selftext = str(post.get("selftext") or "").strip()
        if selftext in ("[removed]", "[deleted]"):
            selftext = ""

        full_text = f"{title}\n\n{selftext}".strip() if selftext else title
        permalink = str(post.get("permalink") or "").strip()
        if permalink.startswith("/"):
            url = f"https://www.reddit.com{permalink}"
        elif permalink.startswith(("http://", "https://")):
            url = permalink
        else:
            url = f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/"

        published_at: datetime | None = None
        created_utc = post.get("created_utc")
        if created_utc is not None:
            try:
                published_at = datetime.fromtimestamp(float(created_utc), tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                published_at = None
        if published_at is None:
            continue

        items.append(
            OrderItem(
                source_type="rss",
                source_title=f"Reddit r/{subreddit}",
                item_id=f"{feed_key}|{post_id}",
                text=full_text,
                url=url,
                published_at=published_at,
                title=title,
            )
        )

    return items


async def fetch_reddit_items(
    state: StateStore,
    client: httpx.AsyncClient | None = None,
    subreddits: tuple[str, ...] = REDDIT_SUBREDDITS,
) -> list[OrderItem]:
    """Fetch recent [Hiring]/[Task] posts from freelance subreddits via Arctic Shift."""
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (compatible; FreelanceMonitor/1.0)"},
    )

    all_items: list[OrderItem] = []
    try:
        for idx, sub in enumerate(subreddits):
            key = f"reddit:{sub.casefold()}"
            if state.backoff_until(key) > time.time():
                continue
            if idx > 0:
                await asyncio.sleep(0.5)
            try:
                resp = await http.get(
                    ARCTIC_SHIFT_URL,
                    params={"subreddit": sub, "limit": 50, "sort": "desc", "after": f"{MAX_ORDER_AGE_HOURS}h"},
                )
                if resp.status_code != 200:
                    if resp.status_code in {404, 422, 429, 503}:
                        state.set_backoff(key, time.time() + 1800)
                    log.warning("Arctic Shift r/%s HTTP %d.", sub, resp.status_code)
                    continue
                payload = resp.json()
                posts = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(posts, list):
                    continue
                items = parse_reddit_posts(posts, sub, state=state)
                if items:
                    log.info("Reddit r/%s: %d new hiring/task post(s).", sub, len(items))
                all_items.extend(items)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("Failed to fetch Reddit r/%s (%s).", sub, type(exc).__name__)

    finally:
        if owns_client:
            await http.aclose()

    return all_items
