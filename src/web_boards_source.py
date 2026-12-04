"""HTML collectors for Workspace.ru, Kadrof.ru, and Onliner Услуги."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re

import httpx

from .config import OrderItem
from .rss_source import html_to_text
from .state import StateStore

log = logging.getLogger(__name__)

WORKSPACE_BOARDS: tuple[tuple[str, str], ...] = (
    ("Workspace.ru — CRM", "https://workspace.ru/tenders/crm/"),
    ("Workspace.ru — Разработка", "https://workspace.ru/tenders/web-development/"),
)
KADROF_URL = "https://www.kadrof.ru/work"
ONLINER_URL = "https://s.onliner.by/tasks"

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

_RU_MONTHS: dict[str, int] = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}

# --- Workspace.ru ---
_WS_TITLE_RE = re.compile(
    r'<div class="b-tender__title[^"]*">\s*<a[^>]+href="(/tenders/[^"]+-(\d+)/)"[^>]*>(.*?)</a>',
    flags=re.DOTALL,
)
_WS_BLOCK_TITLE_RE = re.compile(
    r'<div class="b-tender__block--title">(.*?)<div class="b-tender__info">',
    flags=re.DOTALL,
)
_WS_INFO_TEXT_RE = re.compile(
    r'<div class="b-tender__info-item-text"[^>]*>(.*?)</div>',
    flags=re.DOTALL,
)
_WS_PUB_RE = re.compile(
    r'<div class="b-tender__info-item-title">\s*Опубликован\s*</div>\s*'
    r'<div class="b-tender__info-item-text"[^>]*>(.*?)</div>',
    flags=re.DOTALL,
)
_WS_RUB_SPAN_RE = re.compile(r'<span[^>]+class="[^"]*\brub\b[^"]*"[^>]*></span>', re.IGNORECASE)

# --- Kadrof.ru ---
_KADROF_DATE_RE = re.compile(r'<div class="date">\s*(\d{2}\.\d{2}\.\d{4})\s+в\s+(\d{2}:\d{2})\s*</div>')
_KADROF_TITLE_RE = re.compile(
    r'<h6>\s*<a[^>]+href="(/work/(\d+)[^"]*)"[^>]*>(.*?)</a>\s*</h6>',
    flags=re.DOTALL,
)
_KADROF_BUDGET_RE = re.compile(r'<div class="budget"[^>]*>(.*?)</div>', flags=re.DOTALL)
_KADROF_DESC_RE = re.compile(
    r'<div class="clear"></div>(.*?)<div class="project-info">',
    flags=re.DOTALL,
)

# --- Onliner.by ---
_ONLINER_LINK_RE = re.compile(r'href="(/tasks/(\d+))"')
_ONLINER_NAME_RE = re.compile(r'<span class="service-offers__name"[^>]*>(.*?)</span>', flags=re.DOTALL)
_ONLINER_DESC_RE = re.compile(
    r'<span class="service-offers__description[^"]*"[^>]*>(.*?)</span>',
    flags=re.DOTALL,
)
_ONLINER_TIME_RE = re.compile(r'<span class="service-offers__time"[^>]*>(.*?)</span>', flags=re.DOTALL)
_ONLINER_CAT_RE = re.compile(
    r'<a[^>]+class="[^"]*service-offers__details-item_briefcase[^"]*"[^>]*>(.*?)</a>',
    flags=re.DOTALL,
)
_ONLINER_PRICE_RE = re.compile(r'<div class="service-offers__price"[^>]*>(.*?)</div>', flags=re.DOTALL)


def _parse_ru_date(text: str) -> datetime | None:
    parts = text.strip().lower().split()
    if len(parts) != 3:
        return None
    try:
        day = int(parts[0])
        month = _RU_MONTHS.get(parts[1])
        year = int(parts[2])
        if not month:
            return None
        return datetime(year, month, day, tzinfo=timezone(timedelta(hours=3))).astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_relative_ru_time(text: str, now_utc: datetime) -> datetime | None:
    low = text.strip().lower()
    if not low:
        return None
    if "только что" in low or "секунд" in low:
        return now_utc
    m_min = re.search(r"(\d+)\s*мин", low)
    if m_min:
        return now_utc - timedelta(minutes=int(m_min.group(1)))
    m_hour = re.search(r"(\d+)\s*час", low)
    if m_hour:
        return now_utc - timedelta(hours=int(m_hour.group(1)))
    m_day = re.search(r"(\d+)\s*(?:дн|ден)", low)
    if m_day:
        return now_utc - timedelta(days=int(m_day.group(1)))
    if "вчера" in low:
        return now_utc - timedelta(days=1)
    return None


def parse_workspace_html(
    raw_html: str,
    board_url: str,
    board_title: str = "Workspace.ru",
    state: StateStore | None = None,
) -> list[OrderItem]:
    """Parse open tenders from Workspace.ru category HTML."""
    chunks = raw_html.split('<div class="vacancies__card _tender"')
    if len(chunks) <= 1:
        return []

    items: list[OrderItem] = []
    for card in chunks[1:]:
        if 'data-change-status-text="close"' in card or "_finished" in card:
            continue

        title_m = _WS_TITLE_RE.search(card)
        if not title_m:
            continue
        rel_url, tender_id, raw_title = title_m.groups()
        if state is not None and state.is_rss_seen(board_url, tender_id):
            continue

        title = html_to_text(raw_title)
        if not title:
            continue

        budget_text = ""
        block_m = _WS_BLOCK_TITLE_RE.search(card)
        if block_m:
            budget_m = _WS_INFO_TEXT_RE.search(block_m.group(1))
            if budget_m:
                raw_budget = _WS_RUB_SPAN_RE.sub(" ₽", budget_m.group(1))
                budget_text = html_to_text(raw_budget)

        published_at: datetime | None = None
        pub_m = _WS_PUB_RE.search(card)
        if pub_m:
            published_at = _parse_ru_date(html_to_text(pub_m.group(1)))

        parts = [title]
        if budget_text and "договор" not in budget_text.lower():
            parts.append(f"Бюджет: {budget_text}")
        full_text = "\n\n".join(parts)

        items.append(
            OrderItem(
                source_type="rss",
                source_title=board_title,
                item_id=f"{board_url}|{tender_id}",
                text=full_text,
                url=f"https://workspace.ru{rel_url}",
                published_at=published_at,
                title=title,
            )
        )
    return items


def parse_kadrof_html(
    raw_html: str,
    state: StateStore | None = None,
) -> list[OrderItem]:
    """Parse open projects from Kadrof.ru HTML."""
    chunks = raw_html.split('<div class="post project-list">')
    if len(chunks) <= 1:
        return []

    msk = timezone(timedelta(hours=3))
    items: list[OrderItem] = []
    for card in chunks[1:]:
        title_m = _KADROF_TITLE_RE.search(card)
        if not title_m:
            continue
        rel_url, task_id, raw_title = title_m.groups()
        if state is not None and state.is_rss_seen(KADROF_URL, task_id):
            continue

        title = html_to_text(raw_title)
        desc_m = _KADROF_DESC_RE.search(card)
        desc = html_to_text(desc_m.group(1)) if desc_m else ""

        budget_m = _KADROF_BUDGET_RE.search(card)
        budget_text = html_to_text(budget_m.group(1)) if budget_m else ""

        published_at: datetime | None = None
        date_m = _KADROF_DATE_RE.search(card)
        if date_m:
            try:
                dt = datetime.strptime(f"{date_m.group(1)} {date_m.group(2)}", "%d.%m.%Y %H:%M")
                published_at = dt.replace(tzinfo=msk).astimezone(timezone.utc)
            except ValueError:
                published_at = None

        parts = [p for p in (title, desc) if p]
        if budget_text and "дог" not in budget_text.lower():
            parts.append(f"Бюджет: {budget_text}")
        full_text = "\n\n".join(parts).strip()
        if not full_text:
            continue

        items.append(
            OrderItem(
                source_type="rss",
                source_title="Kadrof.ru",
                item_id=f"{KADROF_URL}|{task_id}",
                text=full_text,
                url=f"https://www.kadrof.ru{rel_url}",
                published_at=published_at,
                title=title or None,
            )
        )
    return items


def parse_onliner_html(
    raw_html: str,
    state: StateStore | None = None,
    now_utc: datetime | None = None,
) -> list[OrderItem]:
    """Parse tasks from Onliner Услуги (https://s.onliner.by/tasks) HTML."""
    chunks = raw_html.split('<div class="service-offers__unit">')
    if len(chunks) <= 1:
        return []

    now = now_utc or datetime.now(timezone.utc)
    items: list[OrderItem] = []
    for card in chunks[1:]:
        link_m = _ONLINER_LINK_RE.search(card)
        if not link_m:
            continue
        rel_url, task_id = link_m.groups()
        if state is not None and state.is_rss_seen(ONLINER_URL, task_id):
            continue

        name_m = _ONLINER_NAME_RE.search(card)
        title = html_to_text(name_m.group(1)) if name_m else ""
        desc_m = _ONLINER_DESC_RE.search(card)
        desc = html_to_text(desc_m.group(1)) if desc_m else ""
        cat_m = _ONLINER_CAT_RE.search(card)
        category = html_to_text(cat_m.group(1)) if cat_m else ""
        price_m = _ONLINER_PRICE_RE.search(card)
        price_text = html_to_text(price_m.group(1)) if price_m else ""

        published_at: datetime | None = None
        time_m = _ONLINER_TIME_RE.search(card)
        if time_m:
            published_at = _parse_relative_ru_time(html_to_text(time_m.group(1)), now)

        parts = [p for p in (title, desc) if p]
        if category:
            parts.append(f"Категория: {category}")
        if price_text and "договор" not in price_text.lower():
            parts.append(f"Бюджет: {price_text}")
        full_text = "\n\n".join(parts).strip()
        if not full_text:
            continue

        items.append(
            OrderItem(
                source_type="rss",
                source_title="Onliner Услуги",
                item_id=f"{ONLINER_URL}|{task_id}",
                text=full_text,
                url=f"https://s.onliner.by{rel_url}",
                published_at=published_at,
                title=title or None,
            )
        )
    return items


async def fetch_web_boards_items(
    state: StateStore,
    client: httpx.AsyncClient | None = None,
) -> list[OrderItem]:
    """Fetch open orders from Workspace.ru, Kadrof.ru, and Onliner Услуги."""
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        headers=_BROWSER_HEADERS,
    )

    all_items: list[OrderItem] = []
    try:
        # 1. Workspace.ru
        for board_title, board_url in WORKSPACE_BOARDS:
            try:
                resp = await http.get(board_url)
                if resp.status_code != 200:
                    log.warning("%s returned HTTP %d; skipping.", board_title, resp.status_code)
                    continue
                ws_items = parse_workspace_html(
                    resp.text,
                    board_url=board_url,
                    board_title=board_title,
                    state=state,
                )
                log.info("%s: %d new item(s).", board_title, len(ws_items))
                all_items.extend(ws_items)
            except Exception as exc:
                log.warning("Failed to fetch/parse %s: %s: %s", board_title, type(exc).__name__, exc)

        # 2. Kadrof.ru
        try:
            resp = await http.get(KADROF_URL)
            if resp.status_code == 200:
                kd_items = parse_kadrof_html(resp.text, state=state)
                log.info("Kadrof.ru: %d new item(s).", len(kd_items))
                all_items.extend(kd_items)
            else:
                log.warning("Kadrof.ru returned HTTP %d; skipping.", resp.status_code)
        except Exception as exc:
            log.warning("Failed to fetch/parse Kadrof.ru: %s: %s", type(exc).__name__, exc)

        # 3. Onliner Услуги
        try:
            resp = await http.get(ONLINER_URL)
            if resp.status_code == 200:
                on_items = parse_onliner_html(resp.text, state=state)
                log.info("Onliner Услуги: %d new item(s).", len(on_items))
                all_items.extend(on_items)
            else:
                log.warning("Onliner Услуги returned HTTP %d; skipping.", resp.status_code)
        except Exception as exc:
            log.warning("Failed to fetch/parse Onliner Услуги: %s: %s", type(exc).__name__, exc)
    finally:
        if owns_client:
            await http.aclose()

    return all_items
