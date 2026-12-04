"""Telegram Bot API HTML notifier with inline buttons and dry-run console output."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

import httpx

from .config import OrderItem
from .state import StateStore

log = logging.getLogger(__name__)


TELEGRAM_MAX_HTML_LENGTH = 4096

_FIT_EMOJI: dict[str, str] = {
    "green": "🟢",
    "yellow": "🟡",
    "red": "🔴",
}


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


def format_order_html(
    item: OrderItem,
    summary: str | None = None,
    budget: str | None = None,
    max_text_length: int = 700,
    fit_level: str | None = None,
    fit_reason: str | None = None,
    reply_draft: str | None = None,
) -> str:
    """Render a compact Telegram HTML card with strict escaping and 4096-char guarantee."""
    header_lines: list[str] = []
    emoji = _FIT_EMOJI.get((fit_level or "").strip().lower())
    if emoji:
        if fit_reason and fit_reason.strip():
            header_lines.append(f"{emoji} {html.escape(fit_reason.strip(), quote=False)}")
        else:
            header_lines.append(emoji)

    header_lines.append(f"<b>📌 {html.escape(item.source_title, quote=False)}</b>")
    if summary and summary.strip():
        header_lines.append(f"<b>Суть:</b> {html.escape(summary.strip(), quote=False)}")
    if budget and budget.strip():
        header_lines.append(f"<b>Бюджет:</b> {html.escape(budget.strip(), quote=False)}")
    header = "\n".join(header_lines)

    footer = ""
    if reply_draft and reply_draft.strip():
        draft_prefix = "💬 <b>Черновик отклика</b> (тапните, чтобы скопировать):\n<code>"
        draft_suffix = "</code>"
        # Reserve space for header + minimal separator; cap draft if it alone is huge
        max_draft_escaped = max(
            0,
            TELEGRAM_MAX_HTML_LENGTH - len(header) - len(draft_prefix) - len(draft_suffix) - 4,
        )
        escaped_draft = _truncate_for_html_budget(
            reply_draft.strip(),
            len(reply_draft.strip()),
            max_draft_escaped,
        )
        if escaped_draft:
            footer = f"{draft_prefix}{escaped_draft}{draft_suffix}"

    # Calculate remaining HTML budget for order body (preserving header & reply_draft)
    separator_overhead = 2 + (2 if footer else 0)
    remaining_for_body = TELEGRAM_MAX_HTML_LENGTH - len(header) - len(footer) - separator_overhead
    escaped_body = _truncate_for_html_budget(item.text, max_text_length, remaining_for_body)

    parts = [header]
    if escaped_body:
        parts.append(escaped_body)
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def build_reply_markup(item: OrderItem) -> dict[str, Any] | None:
    """Build inline keyboard with a single URL button to open the original order."""
    if item.url and item.url.startswith(("http://", "https://")):
        return {"inline_keyboard": [[{"text": "Открыть заказ", "url": item.url}]]}
    return None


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
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.target_chat_id = target_chat_id
        self.max_text_length = max_text_length
        self.dry_run = dry_run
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
        if reply_markup:
            payload["reply_markup"] = reply_markup

        client = await self._http()
        for attempt in range(2):
            try:
                resp = await client.post(url, json=payload)
            except httpx.HTTPError as exc:
                log.error("Telegram Bot API network error: %s", type(exc).__name__)
                return False

            if resp.status_code == 200:
                return True

            if resp.status_code == 429 and attempt == 0:
                retry_after = 5
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    pass
                if retry_after <= 30:
                    log.warning("Telegram Bot API rate limit; sleeping %ds.", retry_after)
                    await asyncio.sleep(retry_after + 1)
                    continue

            log.error(
                "Telegram Bot API error HTTP %d: %s",
                resp.status_code,
                resp.text[:300],
            )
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
    ) -> bool:
        """Send an order card to Telegram (or print to console in dry-run mode)."""
        if self.dry_run:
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
        )
        reply_markup = build_reply_markup(item)
        return await self._send_html(html_text, reply_markup=reply_markup)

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
            print(f"[DRY-RUN CRITICAL ALERT] ({alert_key}): {message}")
            return True

        html_text = (
            "<b>⚠️ Критическая ошибка бота-монитора</b>\n\n"
            f"{html.escape(message, quote=False)}"
        )
        sent = await self._send_html(html_text)
        if sent:
            state.record_critical_alert(alert_key)
        return sent
