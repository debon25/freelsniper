"""HTML collector for Freelance.ru open tasks (https://freelance.ru/task)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re

import httpx

from .config import OrderItem
from .rss_source import html_to_text
from .state import StateStore

log = logging.getLogger(__name__)

FREELANCE_RU_URL = "https://freelance.ru/task"

_CARD_RE = re.compile(r'<article class="task-card">(.*?)</article>', flags=re.DOTALL)
_TITLE_LINK_RE = re.compile(
    r'<a[^>]+class="task-card__title-link"[^>]+href="(/task/view/(\d+))"[^>]*>(.*?)</a>',
    flags=re.DOTALL,
)
_DESC_RE = re.compile(r'<p class="task-card__desc"[^>]*>(.*?)</p>', flags=re.DOTALL)
_BUDGET_RE = re.compile(r'<div class="task-card__budget"[^>]*>(.*?)</div>', flags=re.DOTALL)
_DATE_TITLE_RE = re.compile(r'class="task-card__foot-item"\s+title="(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2})"')


def parse_freelance_ru_html(
    raw_html: str,
    state: StateStore | None = None,
) -> list[OrderItem]:
    """Parse open task cards from Freelance.ru HTML."""
    items: list[OrderItem] = []
    for card_html in _CARD_RE.findall(raw_html):
        title_match = _TITLE_LINK_RE.search(card_html)
        if not title_match:
            continue
        rel_url, task_id, raw_title = title_match.groups()
        if state is not None and state.is_rss_seen(FREELANCE_RU_URL, task_id):
            continue

        title = html_to_text(raw_title)
        desc_match = _DESC_RE.search(card_html)
        desc = html_to_text(desc_match.group(1)) if desc_match else ""

        budget_match = _BUDGET_RE.search(card_html)
        budget_text = html_to_text(budget_match.group(1)) if budget_match else ""

        parts = [p for p in (title, desc) if p]
        if budget_text and "договор" not in budget_text.lower():
            parts.append(f"Бюджет: {budget_text}")
        full_text = "\n\n".join(parts).strip()
        if not full_text:
            continue

        published_at: datetime | None = None
        date_m = _DATE_TITLE_RE.search(card_html)
        if date_m:
            try:
                dt = datetime.strptime(date_m.group(1), "%d.%m.%Y %H:%M")
                published_at = dt.replace(tzinfo=timezone(timedelta(hours=3))).astimezone(timezone.utc)
            except ValueError:
                published_at = None

        items.append(
            OrderItem(
                source_type="rss",
                source_title="Freelance.ru",
                item_id=f"{FREELANCE_RU_URL}|{task_id}",
                text=full_text,
                url=f"https://freelance.ru{rel_url}",
                published_at=published_at,
                title=title or None,
            )
        )
    return items


async def fetch_freelance_ru_items(
    state: StateStore,
    client: httpx.AsyncClient | None = None,
) -> list[OrderItem]:
    """Fetch open tasks from Freelance.ru."""
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
            )
        },
    )
    try:
        resp = await http.get(FREELANCE_RU_URL)
        if resp.status_code != 200:
            log.warning("Freelance.ru returned HTTP %d; skipping.", resp.status_code)
            return []
        items = parse_freelance_ru_html(resp.text, state=state)
        log.info("Freelance.ru: %d new item(s).", len(items))
        return items
    except Exception as exc:
        log.warning("Failed to fetch/parse Freelance.ru: %s", exc)
        return []
    finally:
        if owns_client:
            await http.aclose()
