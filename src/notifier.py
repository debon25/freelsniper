"""Telegram Bot API HTML notifier with inline buttons and dry-run console output."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import html
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import OrderItem
from .state import StateStore

log = logging.getLogger(__name__)


TELEGRAM_MAX_HTML_LENGTH = 4096
DEFAULT_BODY_MAX_LENGTH = 3200
STALE_ORDER_SECONDS = 2 * 3600

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


def _clean_contact_username(item: OrderItem) -> str | None:
    """Return valid non-bot contact @username (without leading @), excluding the source chat itself."""
    raw = (item.author_username or "").strip().lstrip("@")
    if not raw or not _USERNAME_RE.fullmatch(raw):
        return None
    low = raw.lower()
    if low.endswith("bot"):
        return None
    chat_target = (item.telegram_target or "").strip().lstrip("@").lower()
    if chat_target and low == chat_target:
        return None
    return raw

_FIT_EMOJI: dict[str, str] = {
    "green": "🟢",
    "yellow": "🟡",
    "red": "🔴",
}


def format_freshness(
    published_at: datetime | None,
    now_utc: datetime | None = None,
) -> tuple[str | None, bool]:
    """Return (freshness_badge, is_stale). Orders older than 2h get ⏳ and is_stale=True."""
    if published_at is None:
        return None, False
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    pub = published_at if published_at.tzinfo is not None else published_at.replace(tzinfo=timezone.utc)
    age_sec = max(0, int((now - pub).total_seconds()))

    if age_sec < 60:
        return "⏱ <1 мин", False
    if age_sec < 3600:
        return f"⏱ {age_sec // 60} мин", False
    if age_sec <= STALE_ORDER_SECONDS:
        return f"⏱ {age_sec // 3600} ч", False
    if age_sec < 86400:
        return f"⏳ {age_sec // 3600} ч", True
    return f"⏳ {age_sec // 86400} дн", True


def should_disable_notification(
    fit_level: str | None = None,
    used_llm: bool = True,
    llm_enabled: bool = False,
    published_at: datetime | None = None,
    now_utc: datetime | None = None,
    tz_offset_hours: int = 3,
    night_start_hour: int = 2,
    night_end_hour: int = 9,
) -> bool:
    """Return True if Telegram notification should be delivered silently."""
    if (fit_level or "").strip().lower() == "red":
        return True
    if llm_enabled and not used_llm:
        return True
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_hour = (now.astimezone(timezone.utc) + timedelta(hours=tz_offset_hours)).hour
    if night_start_hour <= local_hour < night_end_hour:
        return True
    _, is_stale = format_freshness(published_at, now_utc=now)
    if is_stale:
        return True
    return False


def truncate_text(text: str, max_length: int) -> str:
    """Truncate text cleanly to max_length characters, appending an ellipsis if shortened."""
    cleaned = text.strip()
    if max_length <= 0:
        return ""
    if len(cleaned) <= max_length:
        return cleaned
    limit = max(1, max_length - 1)
    cut = cleaned[:limit]
    last_space = cut.rfind(" ")
    if last_space > int(limit * 0.75):
        cut = cut[:last_space]
    return cut.rstrip(" ,.;:\n\t") + "…"


def _truncate_for_html_budget(text: str, max_chars: int, max_escaped_len: int) -> str:
    """Truncate raw text so both raw length <= max_chars and html.escape length <= max_escaped_len."""
    if max_escaped_len <= 0 or max_chars <= 0:
        return ""
    limit = min(max_chars, len(text.strip()))
    candidate = truncate_text(text, limit)
    escaped = html.escape(candidate, quote=False)
    while len(escaped) > max_escaped_len and limit > 1:
        overflow = len(escaped) - max_escaped_len
        step = max(1, overflow // 2)
        limit = max(1, limit - step)
        candidate = truncate_text(text, limit)
        escaped = html.escape(candidate, quote=False)
    if len(escaped) > max_escaped_len:
        return ""
    return escaped


def is_english_order(text: str) -> bool:
    """Return True if order text is predominantly in English (Latin letters >= 65%)."""
    latin = sum(1 for ch in text if ("a" <= ch <= "z") or ("A" <= ch <= "Z"))
    cyrillic = sum(1 for ch in text if ("\u0400" <= ch <= "\u04ff"))
    total = latin + cyrillic
    return latin >= 20 and total > 0 and (latin / total) >= 0.65


def format_order_html(
    item: OrderItem,
    summary: str | None = None,
    budget: str | None = None,
    max_text_length: int = DEFAULT_BODY_MAX_LENGTH,
    fit_level: str | None = None,
    fit_reason: str | None = None,
    reply_draft: str | None = None,
    ai_fallback: bool = False,
    now_utc: datetime | None = None,
) -> str:
    """Render a scannable 2-second Telegram HTML card with <blockquote expandable> and <=4096 cap."""
    header_lines: list[str] = []

    # Line 1: Budget first (if specified by client) + Verdict / AI-fallback
    emoji = _FIT_EMOJI.get((fit_level or "").strip().lower())
    budget_clean = truncate_text(budget, 80) if budget else None
    line1_parts: list[str] = []
    if budget_clean:
        line1_parts.append(f"💰 <b>{html.escape(budget_clean, quote=False)}</b>")
    if emoji:
        if fit_reason and fit_reason.strip():
            line1_parts.append(f"{emoji} {html.escape(truncate_text(fit_reason, 120), quote=False)}")
        else:
            line1_parts.append(emoji)
    elif ai_fallback:
        line1_parts.append("⚪ Без AI-разбора")

    if line1_parts:
        header_lines.append(" · ".join(line1_parts))

    # Line 2: Language badge (if English) + Source + Freshness
    lang_prefix = "🇬🇧 EN · " if is_english_order(item.text) else ""
    source_line = f"<b>📌 {lang_prefix}{html.escape(truncate_text(item.source_title, 120), quote=False)}</b>"
    freshness, _ = format_freshness(item.published_at, now_utc=now_utc)
    if freshness:
        source_line += f" · {html.escape(freshness, quote=False)}"
    header_lines.append(source_line)

    # Line 3 (optional): Direct client contact @username (no need to join chat)
    contact = _clean_contact_username(item)
    if contact:
        header_lines.append(f"<b>👤 Контакт:</b> @{html.escape(contact, quote=False)}")

    # Line 4: AI Breakdown
    if summary and summary.strip():
        header_lines.append(f"<b>🤖 Разбор:</b> {html.escape(truncate_text(summary, 240), quote=False)}")

    header = "\n".join(header_lines)

    # Expandable native blockquote with full order text (tap to expand without opening chat)
    bq_open = "<blockquote expandable>"
    bq_close = "</blockquote>"
    remaining_for_body = TELEGRAM_MAX_HTML_LENGTH - len(header) - 2 - len(bq_open) - len(bq_close)
    body_cap = min(max(max_text_length, DEFAULT_BODY_MAX_LENGTH), DEFAULT_BODY_MAX_LENGTH)
    escaped_body = _truncate_for_html_budget(item.text, body_cap, remaining_for_body)

    parts = [header]
    if escaped_body:
        parts.append(f"{bq_open}{escaped_body}{bq_close}")
    return "\n\n".join(parts)


TELEGRAM_COPY_TEXT_MAX = 256


def build_reply_markup(
    item: OrderItem,
    reply_draft: str | None = None,
) -> dict[str, Any] | None:
    """Build inline keyboard: Open Order + direct Write to @author + Copy Reply."""
    rows: list[list[dict[str, Any]]] = []
    nav_row: list[dict[str, Any]] = []
    if item.url and len(item.url) <= 2048:
        try:
            url = urlsplit(item.url)
            if url.scheme in {"http", "https"} and url.hostname and not url.username:
                nav_row.append({"text": "🔗 Открыть заказ", "url": item.url})
        except ValueError:
            pass
    contact = _clean_contact_username(item)
    if contact:
        nav_row.append({"text": f"✉️ Написать @{contact}", "url": f"https://t.me/{contact}"})
    if nav_row:
        rows.append(nav_row)
    if reply_draft and reply_draft.strip():
        copy_payload = truncate_text(reply_draft.strip(), TELEGRAM_COPY_TEXT_MAX)
        if copy_payload:
            rows.append(
                [
                    {
                        "text": "📋 Скопировать отклик",
                        "copy_text": {"text": copy_payload},
                    }
                ]
            )
    if not rows:
        return None
    return {"inline_keyboard": rows}


def format_order_console(
    item: OrderItem,
    summary: str | None = None,
    budget: str | None = None,
    max_text_length: int = 700,
    fit_level: str | None = None,
    fit_reason: str | None = None,
    reply_draft: str | None = None,
) -> str:
    """Render human-readable card for --dry-run console output."""
    parts = ["=" * 60]
    emoji = _FIT_EMOJI.get((fit_level or "").strip().lower())
    if emoji:
        parts.append(f"Оценка: {emoji} {fit_reason.strip()}" if fit_reason else f"Оценка: {emoji}")
    parts.append(f"Источник: {item.source_title} ({item.source_type})")
    if summary:
        parts.append(f"Суть: {summary.strip()}")
    if budget:
        parts.append(f"Бюджет: {budget.strip()}")
    if item.url:
        parts.append(f"Ссылка: {item.url}")
    parts.append("-" * 60)
    parts.append(truncate_text(item.text, max_text_length))
    if reply_draft and reply_draft.strip():
        parts.append("-" * 60)
        parts.append("Черновик отклика:")
        parts.append(reply_draft.strip())
    parts.append("=" * 60)
    return "\n".join(parts)


class TelegramNotifier:
    """Sends HTML notifications and critical alerts via Telegram Bot API."""

    def __init__(
        self,
        bot_token: str | None,
        target_chat_id: str | None,
        max_text_length: int = 700,
        dry_run: bool = False,
        show_dry_run_cards: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.target_chat_id = target_chat_id
        self.max_text_length = max_text_length
        self.dry_run = dry_run
        self.show_dry_run_cards = show_dry_run_cards
        self._client = client
        self._owns_client = client is None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _send_html(
        self,
        html_text: str,
        reply_markup: dict[str, Any] | None = None,
        disable_notification: bool = False,
    ) -> bool:
        if not self.bot_token or not self.target_chat_id:
            log.error("BOT_TOKEN or TARGET_CHAT_ID is not set; cannot send Telegram message.")
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.target_chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if disable_notification:
            payload["disable_notification"] = True
        if reply_markup:
            payload["reply_markup"] = reply_markup

        client = await self._http()
        for attempt in range(2):
            try:
                resp = await client.post(url, json=payload, follow_redirects=False)
            except httpx.HTTPError as exc:
                log.error("Telegram Bot API network error: %s", type(exc).__name__)
                return False

            if resp.status_code == 200:
                try:
                    if resp.json().get("ok") is True:
                        return True
                except (ValueError, AttributeError):
                    pass
                log.error("Telegram Bot API did not confirm delivery.")
                return False

            if resp.status_code == 429 and attempt == 0:
                retry_after = 5
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except (ValueError, TypeError, AttributeError):
                    pass
                if 0 < retry_after <= 30:
                    log.warning("Telegram Bot API rate limit; sleeping %ds.", retry_after)
                    await asyncio.sleep(retry_after + 1)
                    continue

            log.error("Telegram Bot API error HTTP %d.", resp.status_code)
            return False

        return False

    async def send_order(
        self,
        item: OrderItem,
        summary: str | None = None,
        budget: str | None = None,
        fit_level: str | None = None,
        fit_reason: str | None = None,
        reply_draft: str | None = None,
        used_llm: bool = True,
        llm_enabled: bool = False,
        tz_offset_hours: int = 3,
    ) -> bool:
        """Send an order card to Telegram (or print to console in dry-run mode)."""
        ai_fallback = bool(llm_enabled and not used_llm)
        silent = should_disable_notification(
            fit_level=fit_level,
            used_llm=used_llm,
            llm_enabled=llm_enabled,
            published_at=item.published_at,
            tz_offset_hours=tz_offset_hours,
        )

        if self.dry_run:
            if not self.show_dry_run_cards:
                return True
            print(
                format_order_console(
                    item,
                    summary=summary,
                    budget=budget,
                    max_text_length=self.max_text_length,
                    fit_level=fit_level,
                    fit_reason=fit_reason,
                    reply_draft=reply_draft,
                )
            )
            return True

        html_text = format_order_html(
            item,
            summary=summary,
            budget=budget,
            max_text_length=self.max_text_length,
            fit_level=fit_level,
            fit_reason=fit_reason,
            reply_draft=reply_draft,
            ai_fallback=ai_fallback,
        )
        reply_markup = build_reply_markup(item, reply_draft=reply_draft)
        return await self._send_html(
            html_text,
            reply_markup=reply_markup,
            disable_notification=silent,
        )

    async def send_lead(self, item: OrderItem, summary: str | None) -> bool:
        """Send an individual silent notification for a potential client with full expandable text."""
        title = _truncate_for_html_budget(item.source_title, 60, 200)
        detail = _truncate_for_html_budget(summary or item.text, 200, 400)
        lines = [f"<b>Возможный клиент из Telegram</b>", f"<b>📌 {title}</b>"]
        contact = _clean_contact_username(item)
        if contact:
            lines.append(f"<b>👤 Контакт:</b> @{html.escape(contact, quote=False)}")
        if detail:
            lines.append(f"<b>🤖 Суть:</b> {detail}")
        header = "\n".join(lines)
        bq_open = "<blockquote expandable>"
        bq_close = "</blockquote>"
        remaining = TELEGRAM_MAX_HTML_LENGTH - len(header) - 2 - len(bq_open) - len(bq_close)
        body = _truncate_for_html_budget(item.text, DEFAULT_BODY_MAX_LENGTH, remaining)
        content = f"{header}\n\n{bq_open}{body}{bq_close}" if body else header
        if self.dry_run:
            if self.show_dry_run_cards:
                print(content)
            return True
        return await self._send_html(content, reply_markup=build_reply_markup(item), disable_notification=True)

    async def send_critical_alert(
        self,
        alert_key: str,
        message: str,
        state: StateStore,
    ) -> bool:
        """Send a deduplicated critical alert (respects 24h cooldown per alert_key)."""
        if not state.should_send_critical_alert(alert_key):
            log.info("Critical alert '%s' already sent recently; suppressing duplicate.", alert_key)
            return False

        if self.dry_run:
            if self.show_dry_run_cards:
                print(f"[DRY-RUN CRITICAL ALERT] ({alert_key}): {message}")
            state.record_critical_alert(alert_key)
            return True

        html_text = (
            "<b>⚠️ Критическая ошибка бота-монитора</b>\n\n"
            f"{html.escape(message, quote=False)}"
        )
        sent = await self._send_html(html_text)
        if sent:
            state.record_critical_alert(alert_key)
        return sent
