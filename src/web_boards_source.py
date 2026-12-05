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
    ("Workspace.ru — Приложения и ПО", "https://workspace.ru/tenders/apps-development/"),
)
PCHEL_BOARDS: tuple[tuple[str, str], ...] = (
    ("Pchel.net — Программирование", "https://pchel.net/jobs/programming/"),
    ("Pchel.net — Веб-программирование", "https://pchel.net/jobs/web-programming/"),
    ("Pchel.net — CRM/ERP", "https://pchel.net/jobs/crm-erp-development/"),
)
FREELANCER_API_URL = "https://www.freelancer.com/api/projects/0.1/projects/active/"
FREELANCER_QUERIES: tuple[str, ...] = ("python", "telegram", "scraping", "automation")
GITHUB_SEARCH_URL = "https://api.github.com/search/issues"
HN_ALGOLIA_URL = "https://hn.algolia.com/api/v1/search_by_date"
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


_PCHEL_TITLE_RE = re.compile(
    r'<div class="project-title"[^>]*>.*?<a[^>]+href="(/jobs/[^"]+?-(\d+)/)"[^>]*>(.*?)</a>',
    flags=re.DOTALL,
)
_PCHEL_PRICE_RE = re.compile(r'<div class="price"[^>]*>(.*?)</div>', flags=re.DOTALL)
_PCHEL_TEXT_RE = re.compile(r'<div class="project-text"[^>]*>(.*?)</div>', flags=re.DOTALL)


def parse_pchel_html(
    raw_html: str,
    board_url: str,
    board_title: str = "Pchel.net",
    state: StateStore | None = None,
) -> list[OrderItem]:
    """Parse open projects from Pchel.net category HTML."""
    chunks = raw_html.split('<div class="project-block-cont">')
    if len(chunks) <= 1:
        return []

    is_cold_start = state is not None and not any(
        k.startswith(f"{board_url}|") for k in state.rss_seen
    )
    items: list[OrderItem] = []
    for idx, card in enumerate(chunks[1:]):
        title_m = _PCHEL_TITLE_RE.search(card)
        if not title_m:
            continue
        rel_url, task_id, raw_title = title_m.groups()
        if state is not None and state.is_rss_seen(board_url, task_id):
            continue
        if is_cold_start and idx >= 8:
            assert state is not None
            state.mark_rss_seen(board_url, task_id)
            continue

        title = html_to_text(raw_title)
        text_m = _PCHEL_TEXT_RE.search(card)
        desc = html_to_text(text_m.group(1)) if text_m else ""
        price_m = _PCHEL_PRICE_RE.search(card)
        budget = html_to_text(price_m.group(1)) if price_m else ""

        parts = [p for p in (title, desc) if p]
        if budget and "договор" not in budget.lower():
            parts.append(f"Бюджет: {budget}")
        full_text = "\n\n".join(parts).strip()
        if not full_text:
            continue

        items.append(
            OrderItem(
                source_type="rss",
                source_title=board_title,
                item_id=f"{board_url}|{task_id}",
                text=full_text,
                url=f"https://pchel.net{rel_url}",
                title=title or None,
            )
        )
    return items


async def _fetch_freelancer_com(
    http: httpx.AsyncClient,
    state: StateStore,
) -> list[OrderItem]:
    feed_key = "freelancer.com"
    items: list[OrderItem] = []
    seen_local: set[str] = set()
    for query in FREELANCER_QUERIES:
        try:
            resp = await http.get(
                FREELANCER_API_URL,
                params={"query": query, "limit": 10, "full_description": "true"},
            )
            if resp.status_code != 200:
                log.warning("Freelancer.com (%s) returned HTTP %d; skipping.", query, resp.status_code)
                continue
            projects = (resp.json().get("result") or {}).get("projects") or []
            for proj in projects:
                proj_id = str(proj.get("id") or "").strip()
                if not proj_id or proj_id in seen_local:
                    continue
                if state.is_rss_seen(feed_key, proj_id):
                    continue
                seen_local.add(proj_id)

                title = str(proj.get("title") or "").strip()
                desc = str(proj.get("description") or proj.get("preview_description") or "").strip()
                if not title and not desc:
                    continue

                budget_obj = proj.get("budget") or {}
                curr_obj = proj.get("currency") or {}
                sign = curr_obj.get("sign") or curr_obj.get("code") or "$"
                b_min, b_max = budget_obj.get("minimum"), budget_obj.get("maximum")
                budget_line = ""
                if b_min is not None and b_max is not None:
                    budget_line = f"Budget: {sign}{int(b_min)}-{int(b_max)}"
                elif b_max is not None:
                    budget_line = f"Budget: {sign}{int(b_max)}"

                parts = [p for p in (title, desc, budget_line) if p]
                seo_url = str(proj.get("seo_url") or "").lstrip("/")
                url = f"https://www.freelancer.com/projects/{seo_url}" if seo_url else f"https://www.freelancer.com/projects/{proj_id}"

                published_at: datetime | None = None
                ts = proj.get("time_submitted")
                if ts is not None:
                    try:
                        published_at = datetime.fromtimestamp(float(ts), tz=timezone.utc)
                    except (TypeError, ValueError, OverflowError):
                        published_at = None

                items.append(
                    OrderItem(
                        source_type="rss",
                        source_title="Freelancer.com",
                        item_id=f"{feed_key}|{proj_id}",
                        text="\n\n".join(parts),
                        url=url,
                        published_at=published_at,
                        title=title or None,
                    )
                )
        except Exception as exc:
            log.warning("Failed to fetch Freelancer.com (%s): %s", query, exc)
    if items:
        log.info("Freelancer.com: %d new item(s).", len(items))
    return items


async def _fetch_github_bounties(
    http: httpx.AsyncClient,
    state: StateStore,
    github_token: str | None = None,
) -> list[OrderItem]:
    feed_key = "github:bounties"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "freelsniper-monitor"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    queries = (
        'is:issue is:open "algora.io"',
        'is:issue is:open label:"💎 Bounty" language:python',
    )
    items: list[OrderItem] = []
    seen_local: set[str] = set()
    for q in queries:
        try:
            resp = await http.get(
                GITHUB_SEARCH_URL,
                params={"q": q, "sort": "created", "order": "desc", "per_page": 10},
                headers=headers,
            )
            if resp.status_code != 200:
                log.warning("GitHub bounties search returned HTTP %d; skipping.", resp.status_code)
                continue
            for issue in resp.json().get("items") or []:
                issue_id = str(issue.get("id") or "").strip()
                if not issue_id or issue_id in seen_local or state.is_rss_seen(feed_key, issue_id):
                    continue
                seen_local.add(issue_id)
                title = str(issue.get("title") or "").strip()
                body = str(issue.get("body") or "").strip()[:1000]
                url = str(issue.get("html_url") or "").strip() or None
                published_at: datetime | None = None
                created = issue.get("created_at")
                if isinstance(created, str) and created:
                    try:
                        published_at = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(timezone.utc)
                    except ValueError:
                        published_at = None
                full_text = f"[GitHub Bounty] {title}\n\n{body}".strip()
                items.append(
                    OrderItem(
                        source_type="rss",
                        source_title="GitHub Bounties",
                        item_id=f"{feed_key}|{issue_id}",
                        text=full_text,
                        url=url,
                        published_at=published_at,
                        title=title or None,
                    )
                )
        except Exception as exc:
            log.warning("Failed to fetch GitHub bounties: %s", exc)
    if items:
        log.info("GitHub Bounties: %d new item(s).", len(items))
    return items


async def _fetch_hackernews_freelance(
    http: httpx.AsyncClient,
    state: StateStore,
) -> list[OrderItem]:
    feed_key = "hn:freelancer"
    items: list[OrderItem] = []
    try:
        story_resp = await http.get(
            HN_ALGOLIA_URL,
            params={"query": '"Seeking freelancer"', "tags": "story", "hitsPerPage": 1},
        )
        if story_resp.status_code != 200:
            return []
        hits = story_resp.json().get("hits") or []
        if not hits:
            return []
        story_id = str(hits[0].get("objectID") or "").strip()
        if not story_id:
            return []

        comm_resp = await http.get(
            HN_ALGOLIA_URL,
            params={"tags": f"comment,story_{story_id}", "query": "python", "hitsPerPage": 15},
        )
        if comm_resp.status_code != 200:
            return []
        for hit in comm_resp.json().get("hits") or []:
            cid = str(hit.get("objectID") or "").strip()
            if not cid or state.is_rss_seen(feed_key, cid):
                continue
            text = html_to_text(str(hit.get("comment_text") or ""))
            if not text or "seeking work" in text.lower()[:120]:
                state.mark_rss_seen(feed_key, cid)
                continue
            published_at: datetime | None = None
            created = hit.get("created_at")
            if isinstance(created, str) and created:
                try:
                    published_at = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(timezone.utc)
                except ValueError:
                    published_at = None
            items.append(
                OrderItem(
                    source_type="rss",
                    source_title="Hacker News Freelance",
                    item_id=f"{feed_key}|{cid}",
                    text=text,
                    url=f"https://news.ycombinator.com/item?id={cid}",
                    published_at=published_at,
                )
            )
    except Exception as exc:
        log.warning("Failed to fetch Hacker News freelance: %s", exc)
    if items:
        log.info("Hacker News Freelance: %d new item(s).", len(items))
    return items


async def fetch_web_boards_items(
    state: StateStore,
    client: httpx.AsyncClient | None = None,
    github_token: str | None = None,
) -> list[OrderItem]:
    """Fetch open orders from Workspace.ru, Kadrof.ru, Onliner, Pchel.net, Freelancer.com, GitHub Bounties, and HN."""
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

        # 2. Pchel.net
        for board_title, board_url in PCHEL_BOARDS:
            try:
                resp = await http.get(board_url)
                if resp.status_code != 200:
                    log.warning("%s returned HTTP %d; skipping.", board_title, resp.status_code)
                    continue
                pc_items = parse_pchel_html(
                    resp.text,
                    board_url=board_url,
                    board_title=board_title,
                    state=state,
                )
                log.info("%s: %d new item(s).", board_title, len(pc_items))
                all_items.extend(pc_items)
            except Exception as exc:
                log.warning("Failed to fetch/parse %s: %s: %s", board_title, type(exc).__name__, exc)

        # 3. Kadrof.ru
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

        # 4. Onliner Услуги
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

        # 5. Freelancer.com Official JSON API
        all_items.extend(await _fetch_freelancer_com(http, state))

        # 6. GitHub Open Bounties
        all_items.extend(await _fetch_github_bounties(http, state, github_token=github_token))

        # 7. Hacker News (Seeking freelancer)
        all_items.extend(await _fetch_hackernews_freelance(http, state))
    finally:
        if owns_client:
            await http.aclose()

    return all_items
