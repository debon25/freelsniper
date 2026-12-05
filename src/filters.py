"""Two-level filtering (keywords/regex + optional Gemini LLM) and text utilities."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import time

import httpx

from .config import FilterConfig, LlmConfig

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"(?:https?://\S+|t\.me/\S+)", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#[\w-]+", re.UNICODE)
_BOT_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:новый\s+заказ|новый\s+проект|новая\s+задача|источник|биржа|категория|раздел|ссылка|перейти\s+к\s+заказу|подробнее\s+по\s+ссылке)\s*[:—–-]?[^\n]*",
    re.IGNORECASE | re.UNICODE,
)
_NON_WORD_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")

_CANONICAL_URL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?:^|//)(?:www\.)?fl\.ru/projects/(\d+)", re.IGNORECASE), "fl.ru/projects/{}"),
    (
        re.compile(r"(?:^|//)(?:www\.)?freelance\.ru/(?:task/view|projects)/(\d+)", re.IGNORECASE),
        "freelance.ru/task/{}",
    ),
    (re.compile(r"(?:^|//)(?:www\.)?kwork\.ru/projects/(\d+)", re.IGNORECASE), "kwork.ru/projects/{}"),
    (
        re.compile(r"(?:^|//)(?:www\.)?workspace\.ru/tenders/[^/?#]*-(\d+)(?:/|[?#]|$)", re.IGNORECASE),
        "workspace.ru/tenders/{}",
    ),
    (
        re.compile(r"(?:^|//)(?:www\.)?freelancehunt\.com/project/[^/?#]+/(\d+)\.html", re.IGNORECASE),
        "freelancehunt.com/project/{}",
    ),
    (re.compile(r"(?:^|//)(?:www\.)?kadrof\.ru/work/(\d+)", re.IGNORECASE), "kadrof.ru/work/{}"),
    (re.compile(r"(?:^|//)s\.onliner\.by/tasks/(\d+)", re.IGNORECASE), "s.onliner.by/tasks/{}"),
]

_CONTACT_USERNAME_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z][A-Za-z0-9_]{3,31})\b")

# Budget extraction patterns (fallback when LLM is disabled or fails)
_NUM = r"(?:\d{1,3}(?:[\s.,]\d{3})+|\d+)(?:[.,]\d{1,2})?"
_BUDGET_PATTERNS: list[re.Pattern[str]] = [
    # e.g. "от 10 000 до 25 000 руб", "15000 руб", "6000UAH", "15к ₽", "100$", "200 USDT"
    re.compile(
        rf"(?:(?:от|до)\s+)?(?<!\d){_NUM}"
        rf"(?:\s*(?:[-–—]|до)\s*{_NUM})?"
        r"\s*(?:[кk]\b|тыс\.?)?\s*"
        r"(?:руб(?:лей|ля|\.)?|₽|р\.?(?![а-яa-z])|\$|usdt|usd|eur|€|uah|грн\.?|долл(?:аров|\.)?)",
        re.IGNORECASE | re.UNICODE,
    ),
    # e.g. "$150", "$50-100", "€200", "₽10000"
    re.compile(
        rf"(?:[$€₽])\s*{_NUM}"
        rf"(?:\s*[-–—]\s*{_NUM})?(?:\s*[kк]\b)?",
        re.IGNORECASE | re.UNICODE,
    ),
    # e.g. "бюджет: 30000", "оплата 15000", "ставка 10к"
    re.compile(
        rf"(?:бюджет|оплата|цена|вилка)\s*[:—–-]?\s*(?:от\s+|до\s+)?(?<!\d){_NUM}"
        rf"(?:\s*[-–—]\s*{_NUM})?"
        r"(?:\s*(?:[кk]\b|тыс\.?|руб(?:лей|ля|\.)?|₽|р\.?|\$|usdt|usd|eur|€|uah|грн\.?))?",
        re.IGNORECASE | re.UNICODE,
    ),
]

_DEFAULT_LLM_PROMPT = (
    "Ты — фильтр фриланс-заказов для Python-разработчика "
    "(Telegram-боты на Python/aiogram, парсинг данных, скрипты/автоматизация, API-интеграции, AI/LLM-боты).\n"
    "Определи, является ли сообщение реальным фриланс-заказом от заказчика в этой нише.\n"
    "Отсекай вакансии в штат/офис, резюме/рекламу исполнителей, 1С, дизайн/Tilda/Figma, неоплачиваемые стажировки.\n"
    "НЕ отсекай заказы за отзыв, микро-бюджеты или заказы на английском языке.\n"
    'Ответь строго валидным JSON: {"is_order": true/false, "summary": "кратко суть в 1 строку", "budget": "бюджет или null"}.'
)


_VALID_FIT_LEVELS = frozenset({"green", "yellow", "red"})


@dataclass
class Level1Result:
    passed: bool
    reason: str
    matched_rule: str | None = None


@dataclass
class Level2Result:
    is_order: bool
    summary: str | None = None
    budget: str | None = None
    fit_level: str | None = None
    fit_reason: str | None = None
    reply_draft: str | None = None
    reason: str | None = None
    used_llm: bool = False
    fallback_reason: str | None = None


FilterResult = Level2Result


def normalize_for_dedup(text: str) -> str:
    """Normalize text for duplicate detection (lowercase, no URLs/hashtags/bot headers/emojis/punct)."""
    cleaned = _BOT_HEADER_RE.sub(" ", text)
    cleaned = cleaned.lower()
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _HASHTAG_RE.sub(" ", cleaned)
    cleaned = _NON_WORD_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("_", " ")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def compute_text_hash(text: str) -> str:
    """Compute SHA-256 hex digest of normalized order text."""
    normalized = normalize_for_dedup(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_canonical_order_key(url: str | None, text: str | None = None) -> str | None:
    """Extract canonical external order key (e.g. 'fl.ru/projects/12345') from URL or text."""
    candidates: list[str] = []
    if url:
        candidates.append(url)
    if text:
        candidates.extend(_URL_RE.findall(text))

    for candidate in candidates:
        for pattern, template in _CANONICAL_URL_PATTERNS:
            match = pattern.search(candidate)
            if match:
                return template.format(match.group(1))
    return None


def compute_canonical_hash(url: str | None, text: str | None = None) -> str | None:
    """Compute SHA-256 hash of canonical external order key for cross-post dedup."""
    key = extract_canonical_order_key(url, text=text)
    if not key:
        return None
    return hashlib.sha256(f"canonical:{key}".encode("utf-8")).hexdigest()


def extract_contact_username(text: str, exclude_username: str | None = None) -> str | None:
    """Extract first plausible Telegram @username from message text (without leading @)."""
    excluded = (exclude_username or "").lstrip("@").lower()
    for match in _CONTACT_USERNAME_RE.finditer(text):
        candidate = match.group(1)
        if excluded and candidate.lower() == excluded:
            continue
        return candidate
    return None


def extract_budget(text: str) -> str | None:
    """Best-effort regex budget extraction as a fallback when LLM is disabled."""
    for pattern in _BUDGET_PATTERNS:
        match = pattern.search(text)
        if match:
            value = _WHITESPACE_RE.sub(" ", match.group(0)).strip(" :—–-,.")
            if value:
                return value
    return None


def check_level1(text: str, cfg: FilterConfig) -> Level1Result:
    """Apply fast deterministic keyword/regex filtering (Level 1)."""
    stripped = text.strip()
    if len(stripped) < cfg.min_text_length:
        return Level1Result(passed=False, reason="too_short")

    lowered = stripped.lower()

    for kw in cfg.exclude_keywords:
        kw_clean = kw.strip().lower()
        if kw_clean and kw_clean in lowered:
            return Level1Result(passed=False, reason="exclude_keyword", matched_rule=kw)

    for pattern in cfg.exclude_regex:
        try:
            if re.search(pattern, stripped, re.IGNORECASE | re.UNICODE):
                return Level1Result(passed=False, reason="exclude_regex", matched_rule=pattern)
        except re.error as exc:
            log.warning("Invalid exclude_regex '%s': %s", pattern, exc)

    has_include_rules = bool(cfg.include_keywords or cfg.include_regex)
    if not has_include_rules:
        return Level1Result(passed=True, reason="no_include_rules")

    for kw in cfg.include_keywords:
        kw_clean = kw.strip().lower()
        if kw_clean and kw_clean in lowered:
            return Level1Result(passed=True, reason="include_keyword", matched_rule=kw)

    for pattern in cfg.include_regex:
        try:
            if re.search(pattern, stripped, re.IGNORECASE | re.UNICODE):
                return Level1Result(passed=True, reason="include_regex", matched_rule=pattern)
        except re.error as exc:
            log.warning("Invalid include_regex '%s': %s", pattern, exc)

    return Level1Result(passed=False, reason="no_include_match")


def _strip_code_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


_GEMINI_MIN_INTERVAL_SEC = 4.2
_last_gemini_call_ts: float = 0.0


async def check_level2_gemini(
    text: str,
    llm_cfg: LlmConfig,
    api_key: str | None,
    client: httpx.AsyncClient | None = None,
) -> Level2Result:
    """Validate order via Gemini API. Fail-open on any API, timeout, or JSON error."""
    global _last_gemini_call_ts
    if not llm_cfg.enabled or not api_key:
        return Level2Result(is_order=True, used_llm=False)

    # Throttle only real network calls (skip sleep when a mock client is injected in tests)
    if client is None or not isinstance(getattr(client, "_transport", None), httpx.MockTransport):
        elapsed = time.monotonic() - _last_gemini_call_ts
        if _last_gemini_call_ts > 0 and elapsed < _GEMINI_MIN_INTERVAL_SEC:
            await asyncio.sleep(_GEMINI_MIN_INTERVAL_SEC - elapsed)

    prompt = (llm_cfg.prompt or _DEFAULT_LLM_PROMPT).strip()
    full_input = f"{prompt}\n\nСообщение:\n{text[:3000]}"
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{llm_cfg.model}:generateContent"
    )
    payload = {
        "contents": [{"parts": [{"text": full_input}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
        },
    }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(llm_cfg.timeout_sec))
    try:
        resp: httpx.Response | None = None
        is_mock = isinstance(getattr(http, "_transport", None), httpx.MockTransport)
        for attempt in range(3):
            _last_gemini_call_ts = time.monotonic()
            resp = await http.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                json=payload,
                timeout=llm_cfg.timeout_sec,
            )
            if resp.status_code not in (429, 503) or attempt == 2:
                break
            await asyncio.sleep(0.01 if is_mock else 10.0 * (attempt + 1))

        assert resp is not None
        if resp.status_code != 200:
            log.warning("Gemini API HTTP %d; falling back to Level 1.", resp.status_code)
            return Level2Result(
                is_order=True,
                used_llm=False,
                fallback_reason=f"http_{resp.status_code}",
            )

        body = resp.json()
        candidates = body.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        raw_text = parts[0].get("text", "") if parts else ""
        if not raw_text:
            raise ValueError("Empty Gemini response text")

        parsed = json.loads(_strip_code_fences(raw_text))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("is_order"), bool):
            raise ValueError("Gemini JSON missing boolean 'is_order'")

        summary = parsed.get("summary")
        if summary is not None:
            summary = str(summary).strip() or None

        budget = parsed.get("budget")
        if budget is not None:
            budget_str = str(budget).strip()
            budget = None if budget_str.lower() in ("", "null", "none", "не указан") else budget_str

        raw_fit_level = parsed.get("fit_level")
        fit_level: str | None = None
        if isinstance(raw_fit_level, str):
            candidate_level = raw_fit_level.strip().lower()
            if candidate_level in _VALID_FIT_LEVELS:
                fit_level = candidate_level

        raw_fit_reason = parsed.get("fit_reason")
        fit_reason: str | None = None
        if raw_fit_reason is not None:
            cleaned_reason = _WHITESPACE_RE.sub(" ", str(raw_fit_reason)).strip()
            if cleaned_reason and cleaned_reason.lower() not in ("null", "none"):
                fit_reason = cleaned_reason

        raw_reply_draft = parsed.get("reply_draft")
        reply_draft: str | None = None
        if raw_reply_draft is not None:
            cleaned_draft = "\n".join(
                _WHITESPACE_RE.sub(" ", line).strip()
                for line in str(raw_reply_draft).splitlines()
                if line.strip()
            ).strip()
            if cleaned_draft and cleaned_draft.lower() not in ("null", "none"):
                reply_draft = cleaned_draft

        raw_reason = parsed.get("reason")
        reason: str | None = None
        if raw_reason is not None:
            cleaned_r = _WHITESPACE_RE.sub(" ", str(raw_reason)).strip()
            if cleaned_r and cleaned_r.lower() not in ("null", "none"):
                reason = cleaned_r

        return Level2Result(
            is_order=parsed["is_order"],
            summary=summary,
            budget=budget,
            fit_level=fit_level,
            fit_reason=fit_reason,
            reply_draft=reply_draft,
            reason=reason,
            used_llm=True,
        )
    except Exception as exc:
        log.warning("Gemini Level 2 failed (%s); falling back to Level 1 (fail-open).", exc)
        return Level2Result(
            is_order=True,
            used_llm=False,
            fallback_reason=type(exc).__name__,
        )
    finally:
        if owns_client:
            await http.aclose()
