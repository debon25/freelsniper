"""Two-level filtering (keywords/regex + optional Gemini LLM) and text utilities."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import json
import logging
import re
import time
from urllib.parse import urlsplit

import httpx

from .config import FilterConfig, LlmConfig
from .state import StateStore

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"(?:https?://\S+|t\.me/\S+)", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#[\w-]+", re.UNICODE)
_BOT_HEADER_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:(?:новый\s+заказ|новый\s+проект|новая\s+задача)[ \t]*(?=$|\n)|"
    r"(?:источник|биржа|категория|раздел|ссылка|перейти\s+к\s+заказу|подробнее\s+по\s+ссылке)"
    r"[ \t]*[:—–-][^\n]*)",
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
    (re.compile(r"(?:^|//)(?:www\.)?pchel\.net/jobs/[^?#]+-(\d+)(?:/|$)", re.I), "pchel.net/jobs/{}"),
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
        r"(?:руб(?:лей|ля|\.)?|₽|р\.?|\$|usdt|usd|eur|€|byn|uah|грн\.?|долл(?:аров|\.)?)(?![^\W\d_])",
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
        r"(?:\s*(?:[кk]\b|тыс\.?|руб(?:лей|ля|\.)?|₽|р\.?|\$|usdt|usd|eur|€|byn|uah|грн\.?)(?![^\W\d_]))?",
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


_HIRING_INTENT_RE = re.compile(
    r"\[\s*(?:hiring|task)\s*\]|"
    r"\b(?:нуж(?:ен|на|но|ны)|требуется|ищ(?:у|ем)|закажу|сделайте|разработать|написать|сделать|"
    r"кто\s+(?:может|возьм[её]тся|сделает|поможет)|"
    r"необходимо|тз|бюджет|оплач(?:у|иваем)|"
    r"looking\s+for|need(?:s|ed)?|seek(?:ing)?|want\s+to\s+hire|"
    r"can\s+(?:you|someone)|budget|commission)\b",
    re.IGNORECASE,
)
_ADVICE_RE = re.compile(
    r"\b(?:подскажите|посоветуйте|как\s+(?:мне|самому|вам|подключить|настроить|сделать|написать|"
    r"починить|исправить|перенести|объединить|сопоставить|извлечь|переименовать|сжать))\b",
    re.IGNORECASE,
)
_PAID_REQUEST_RE = re.compile(
    r"\b(?:бюджет|оплач(?:у|иваем)|закажу|ищу\s+(?:разработчик|исполнител|спец|программист|фрилансер|мастер|человек)\w*|"
    r"(?:посоветуйте|подскажите|нуж(?:ен|на|ны))\s+(?:разработчик|исполнител|спец|программист|фрилансер|мастер|человек|ребят)\w*|"
    r"кто\s+(?:может\s+)?(?:сделает|сделать|напишет|написать|разработает|возьм[её]тся|"
    r"починит|починить|исправит|исправить|доработает|доработать|перенес[её]т|перенести))\b",
    re.IGNORECASE,
)
_CRYPTO_PAYMENT_RE = re.compile(r"\b(?:usdt|usdc|bitcoin|btc|eth|crypto(?:currency)?|крипт\w*)\b", re.I)


_PAIN_TRIGGER_RE = re.compile(
    r"\b(?:как\s+(?:можно|бы|вы|автоматически|быстро|сделать|настроить|выгрузить|спарсить|отследить|свести)"
    r"|чем\s+(?:вы\s+)?(?:парсите|выгружаете|отслеживаете|сводите|собираете|автоматизируете)"
    r"|подскажите|посоветуйте|вручную|руками|задолбал\w*|достало|устал\w*"
    r"|есть\s+ли\s+(?:способ|скрипт|бот|парсер|решение)"
    r"|кто\s+как\s+(?:делает|выгружает|парсит|сводит|отслеживает))\b",
    re.IGNORECASE,
)
_PAIN_DOMAIN_RE = re.compile(
    r"\b(?:выгрузк\w*|отч[её]т\w*|прайс\w*|гугл\s*таблиц\w*|google\s*sheets|excel|эксел\w*"
    r"|остатк\w*|мониторинг\w*\s+цен|цен\w*\s+конкурент\w*|парс\w*|сбор\w*\s+(?:баз|данных)"
    r"|юнит[\s-]?экономик\w*|синхронизац\w*|автоответ\w*"
    r"|уведомлени\w*\s+(?:в\s+тг|в\s+телеграм|о\s+заявк)"
    r"|связк\w*\s+(?:с\s+)?(?:crm|срм|getcourse|геткурс|таблиц))\b",
    re.IGNORECASE,
)
_OPERATION_RE = re.compile(
    r"\b(?:заявк\w*|заказ\w*|оплат\w*|возврат\w*|остатк\w*|цен\w*|отч[её]т\w*|"
    r"счет\w*|счёт\w*|товар\w*|каталог\w*|артикул\w*|таблиц\w*|форм[ауые]|"
    r"клиент\w*|покупк\w*|ведомост\w*|продаж\w*|"
    r"файл\w*|фото\w*|excel|csv|pdf|crm|телеграм\w*|telegram)\b", re.I,
)
_WORK_ACTION_RE = re.compile(
    r"\b(?:свер\w*|сопостав\w*|сравн\w*|свести|свожу|свод\w*|перен\w*|выгруж\w*|выгруз\w*|"
    r"собир\w*|собрать|отслеж\w*|отслед\w*|копир\w*|занос\w*|уведом\w*|пересыл\w*|"
    r"отправ\w*|поступа\w*|приход\w*|попада\w*|уход\w*|напомин\w*|напомн\w*|"
    r"почин\w*|исправ\w*|подключ\w*|настро\w*|посчит\w*|расч[её]т\w*|"
    r"сжать|извлеч\w*|убрать\s+дубли|достать|теря\w*|не\s+работа\w*)\b", re.I,
)
_CLIENT_REQUEST_RE = re.compile(
    r"\b(?:ищ[уе]м?|кто\s+(?:может|сможет|поможет|возьм[её]тся|подключит|настроит|исправит|доработает)|"
    r"надо|нуж(?:ен|на|но|ны)|требуется|сделайте|настройте|помогите\s+(?:настроить|починить|подключить))\b", re.I,
)
_OWN_WORK_RE = re.compile(
    r"\b(?:как|чем|у\s+кого\s+как|можно\s+ли|подскажите|вручную|руками|каждый\s+день|"
    r"устал\w*|достало|задолбал\w*|хочу\s+чтобы|хочется\s+чтобы)\b", re.I,
)
_DISCUSSION_ONLY_RE = re.compile(
    r"\b(?:бесплатный\s+урок|открытый\s+урок|приглашаем\s+на\s+вебинар|"
    r"для\s+курсовой|для\s+школы|просто\s+интересно|порекоменд\w*\s+готовый\s+сервис|"
    r"какие\s+отч[её]ты\b[^.!?\n]{0,18}\bнужны|"
    r"где\s+в\s+(?:личном\s+)?кабинете\b[^.!?\n]{0,28}\bскачать)\b", re.I,
)
_UNPAID_WORK_RE = re.compile(
    r"(?:^|[.!?;\n])\s*без\s+оплаты\s*(?:$|[.!?,;\n])|"
    r"\b(?:работа|задача|заказ|проект|выполнить|сделать|поработать|выполнение|тестовое)\s+"
    r"(?:будет\s+)?без\s+оплаты\b|\bбез\s+оплаты\s+(?:работы|исполнител\w*|тестового)\b", re.I,
)


def has_business_pain_intent(text: str) -> bool:
    """Detect business/seller pain points about manual routine that can be solved with a script/bot."""
    if len(text.strip()) < 35:
        return False
    return bool(_PAIN_TRIGGER_RE.search(text) and _PAIN_DOMAIN_RE.search(text))


def telegram_intent(text: str, *, allow_indirect: bool) -> str | None:
    """Find explicit client work or a concrete workflow problem in a permitted chat."""
    if _DISCUSSION_ONLY_RE.search(text):
        return "discussion"
    action = _WORK_ACTION_RE.search(text)
    concrete = bool(action and _OPERATION_RE.search(text))
    if concrete and _CLIENT_REQUEST_RE.search(text) and has_hiring_intent(text, specific_task=True):
        return "direct_order"
    if allow_indirect and action and (
        has_business_pain_intent(text) or (concrete and _OWN_WORK_RE.search(text))
    ):
        return "potential_client"
    return None


def has_hiring_intent(text: str, *, specific_task: bool = False) -> bool:
    paid = bool(_PAID_REQUEST_RE.search(text))
    return (specific_task or paid or bool(_HIRING_INTENT_RE.search(text))) and (
        not _ADVICE_RE.search(text) or paid
    )


def mentions_crypto_payment(text: str) -> bool:
    return any(
        _CRYPTO_PAYMENT_RE.search(line) and re.search(
            r"\b(?:budget|pay(?:ment|ing|able)?|reward|compensation|bounty|бюджет|оплат\w*|\d+)\b",
            line, re.I,
        )
        for line in text.splitlines()
    )


_VALID_FIT_LEVELS = frozenset({"green", "yellow", "red"})


@dataclass
class Level1Result:
    passed: bool
    reason: str
    matched_rule: str | None = None
    intent: str | None = None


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
    intent: str | None = None
    model: str | None = None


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
        try:
            url_parts = urlsplit(candidate.rstrip(".,;:)]"))
            if url_parts.scheme not in {"https", "http"} or not url_parts.hostname:
                continue
        except ValueError:
            continue
        candidate_path = url_parts.hostname + url_parts.path
        for pattern, template in _CANONICAL_URL_PATTERNS:
            match = pattern.match(candidate_path)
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


def check_level1(
    text: str, cfg: FilterConfig, url: str | None = None, *,
    telegram: bool = False, allow_indirect: bool = False,
) -> Level1Result:
    """Apply fast deterministic keyword/regex filtering (Level 1)."""
    stripped = text.strip()
    excluded_input = f"{stripped}\n{url}" if url else stripped
    lowered = stripped.lower()
    lowered_for_exclusions = excluded_input.lower()

    for kw in cfg.exclude_keywords:
        kw_clean = kw.strip().lower()
        if kw_clean and kw_clean in lowered_for_exclusions:
            if kw_clean == "без оплаты" and not _UNPAID_WORK_RE.search(stripped):
                continue
            if kw_clean == "в штат" and not re.search(r"\bв\s+штат\b", re.sub(r"\bне\s+в\s+штат\b", "", lowered)):
                continue
            return Level1Result(passed=False, reason="exclude_keyword", matched_rule=kw)

    for pattern in cfg.exclude_regex:
        try:
            if re.search(pattern, excluded_input, re.IGNORECASE | re.UNICODE):
                return Level1Result(passed=False, reason="exclude_regex", matched_rule=pattern)
        except re.error as exc:
            log.warning("Invalid exclude_regex '%s': %s", pattern, exc)

    intent = telegram_intent(stripped, allow_indirect=allow_indirect) if telegram else None
    if intent == "discussion":
        return Level1Result(passed=False, reason="discussion")

    for pattern in cfg.task_patterns:
        try:
            if re.search(pattern, stripped, re.IGNORECASE):
                return Level1Result(passed=True, reason="task_pattern", matched_rule=pattern, intent=intent)
        except re.error as exc:
            log.warning("Invalid task pattern '%s': %s", pattern, exc)

    for kw in cfg.website_platform_exclude_keywords:
        if kw.strip() and kw.strip().lower() in lowered_for_exclusions:
            return Level1Result(passed=False, reason="exclude_website_platform", matched_rule=kw)

    if intent:
        return Level1Result(passed=True, reason=intent, intent=intent)

    if extract_canonical_order_key(url, text=stripped) and len(normalize_for_dedup(stripped)) < cfg.min_text_length:
        return Level1Result(passed=True, reason="linked_order")
    if len(stripped) < cfg.min_text_length and not has_hiring_intent(stripped):
        return Level1Result(passed=False, reason="too_short")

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


def _gemini_payload(
    text: str, llm_cfg: LlmConfig, order_key: str | None = None, *,
    intent_hint: str | None = None,
) -> dict:
    prompt = (llm_cfg.prompt or _DEFAULT_LLM_PROMPT).strip()
    prompt += (
        "\nУказывай бюджет и способ оплаты только при наличии в сообщении. "
        "Ссылка на карточку подтверждает тип источника, но не тему, требования или оплату заказа. "
        "Если в сообщении недостаточно данных о сути задачи, верни is_order: false. "
        "Подходят разовые задачи по обработке файлов и таблиц, настройке обмена данными между "
        "сервисами, переносу существующего сайта и доработке его функций: форм, фильтров, "
        "калькуляторов, платежных уведомлений. Tilda, Wix и WordPress допустимы для таких задач. "
        "Проверяй цель и объём работ. Чистая вёрстка, дизайн, ручной ввод данных и регулярные "
        "обязанности сами по себе не подходят."
        "\nДобавь поле lead_type со значением direct_order, potential_client или rejected. "
        "Для direct_order и potential_client ставь is_order: true, для rejected — false. "
        "potential_client разрешён только при подсказке potential_client: конкретная задача или "
        "повторяющаяся проблема автора, которую можно решить кодом. Не предполагай, что такой "
        "человек уже ищет исполнителя или готов платить. Для него используй мягкий черновик. "
        "Вопрос о кнопке в интерфейсе, общий совет, учебный пример и реклама получают rejected."
    )
    full_input = f"Подсказка фильтра: {intent_hint or 'direct_order'}\n\nСообщение:\n{text[:3000]}"
    if order_key:
        full_input += f"\nПлощадка и идентификатор карточки: {order_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": prompt}]},
        "contents": [{"parts": [{"text": full_input}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
        },
    }

    return payload


def _parse_gemini_response(resp: httpx.Response) -> Level2Result:
    body = resp.json()
    candidates = body.get("candidates") or []
    candidate = candidates[0] if candidates else {}
    if candidate.get("finishReason", "STOP") != "STOP":
        raise ValueError("Gemini did not finish its response")
    parts = (candidate.get("content") or {}).get("parts") or []
    raw_text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    if not raw_text:
        raise ValueError("Empty Gemini response text")

    parsed = json.loads(_strip_code_fences(raw_text))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("is_order"), bool):
        raise ValueError("Gemini JSON missing boolean 'is_order'")
    intent = parsed.get("lead_type")
    if intent is not None and (
        not isinstance(intent, str)
        or intent not in {"direct_order", "potential_client", "rejected"}
        or parsed["is_order"] != (intent != "rejected")
    ):
        raise ValueError("Gemini JSON contains inconsistent lead type")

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
        intent=intent,
    )


def _gemini_cooldown(response: httpx.Response, now: float) -> tuple[str, float, str]:
    retry_after = response.headers.get("Retry-After", "")
    hints = []
    try:
        error = response.json().get("error") or {}
        for detail in error.get("details") or []:
            retry_after = detail.get("retryDelay") or retry_after
            for violation in detail.get("violations") or []:
                hints.extend(str(violation.get(key, "")) for key in ("quotaId", "quotaMetric"))
        message = str(error.get("message", ""))
    except (ValueError, AttributeError, TypeError):
        message = response.text[:1000]

    delay = 0.0
    if isinstance(retry_after, str) and re.fullmatch(r"\d{1,8}(?:\.\d{1,9})?s?", retry_after):
        delay = float(retry_after.removesuffix("s"))
    metric = " ".join(hints) + " " + message
    detail_summary = ", ".join(
        hint for hint in hints if re.fullmatch(r"[a-zA-Z0-9._/-]{1,120}", hint)
    )[:240]

    if response.status_code == 429:
        if re.search(r"per[ _-]?day|daily|\bRPD\b", metric, re.I):
            pacific = datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles"))
            reset = (pacific + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return "rpd", max(delay, reset.timestamp() - now), detail_summary
        if re.search(r"per[ _-]?minute|\b(?:RPM|TPM)\b", metric, re.I):
            return "minute_quota", max(delay, 60), detail_summary
        return "quota_429", max(delay, 120), detail_summary
    minimum = 3600 if response.status_code in {400, 401, 403, 404} else 60
    return f"http_{response.status_code}", max(delay, minimum), detail_summary


async def check_level2_gemini(
    text: str,
    llm_cfg: LlmConfig,
    api_key: str | None,
    client: httpx.AsyncClient | None = None,
    state: StateStore | None = None,
    *,
    order_key: str | None = None,
    intent_hint: str | None = None,
) -> Level2Result:
    """Try configured Gemini models once each, honoring persisted provider backoff."""
    global _last_gemini_call_ts
    if not llm_cfg.enabled:
        return Level2Result(is_order=False, fallback_reason="disabled")
    if not api_key:
        return Level2Result(is_order=False, fallback_reason="missing_api_key")

    owns_client = client is None
    http = client or httpx.AsyncClient()
    last_reason = "cooldown"
    try:
        for model in dict.fromkeys((llm_cfg.model, *llm_cfg.fallback_models)):
            key = f"gemini:{model}"
            if state is not None and state.backoff_until(key) > time.time():
                continue
            elapsed = time.monotonic() - _last_gemini_call_ts
            if _last_gemini_call_ts > 0 and elapsed < _GEMINI_MIN_INTERVAL_SEC:
                await asyncio.sleep(_GEMINI_MIN_INTERVAL_SEC - elapsed)
            _last_gemini_call_ts = time.monotonic()
            try:
                response = await http.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": api_key},
                    json=_gemini_payload(text, llm_cfg, order_key, intent_hint=intent_hint),
                    timeout=llm_cfg.timeout_sec,
                    follow_redirects=False,
                )
                if response.status_code == 200:
                    result = _parse_gemini_response(response)
                    result.model = model
                    return result
                last_reason, delay, details = _gemini_cooldown(response, time.time())
                log.warning("Gemini %s HTTP %d (%s; backoff %.0fs; quota metadata: %s).",
                            model, response.status_code, last_reason, delay, details or "unavailable")
            except (httpx.HTTPError, ValueError, AttributeError, TypeError, IndexError) as exc:
                last_reason = type(exc).__name__
                log.warning("Gemini %s failed (%s).", model, last_reason)
                # Malformed output can be specific to the candidate.
                delay = 60 if isinstance(exc, httpx.HTTPError) else 0
            if state is not None and delay:
                state.set_backoff(key, time.time() + delay)
        return Level2Result(is_order=False, fallback_reason=last_reason)
    finally:
        if owns_client:
            await http.aclose()
