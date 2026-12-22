"""Unit and integration tests for the freelance order monitor."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import time

import httpx
import pytest

from src.config import FilterConfig, LlmConfig, MAX_ORDER_AGE_HOURS, OrderItem, RssFeedConfig, load_config
from src.filters import (
    check_level1,
    check_level2_gemini,
    compute_canonical_hash,
    compute_text_hash,
    extract_budget,
    extract_canonical_order_key,
    extract_contact_username,
    normalize_for_dedup,
)
from src.freelance_ru_source import parse_freelance_ru_html
from src.notifier import (
    TELEGRAM_MAX_HTML_LENGTH,
    TelegramNotifier,
    build_reply_markup,
    format_freshness,
    format_order_html,
    should_disable_notification,
    truncate_text,
)
from src.rss_source import fetch_rss_items, html_to_text, parse_rss_bytes
from src.state import GitHubStateSync, StateError, StateStore
from src.telegram_web_source import parse_telegram_web_html
from src.web_boards_source import (
    KADROF_URL,
    ONLINER_URL,
    parse_kadrof_html,
    parse_onliner_html,
    parse_workspace_html,
)

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Filters: Level 1, normalization, budget, contacts, Level 2 Gemini
# ---------------------------------------------------------------------------


def test_normalize_and_hash_dedup() -> None:
    a = "Новый заказ\nИсточник: FL.ru\n🔥 Нужен Telegram-бот на Python! #python #бот Пишите: https://t.me/some_link"
    b = "нужен telegram бот на python пишите t.me/other_link!!!"
    assert normalize_for_dedup(a) == normalize_for_dedup(b)
    assert compute_text_hash(a) == compute_text_hash(b)


def test_canonical_url_dedup() -> None:
    assert (
        extract_canonical_order_key("https://www.fl.ru/projects/5531477/razrabotka-bota.html?utm=1")
        == "fl.ru/projects/5531477"
    )
    assert (
        extract_canonical_order_key("https://freelance.ru/task/view/123456")
        == "freelance.ru/task/123456"
    )
    assert (
        extract_canonical_order_key("https://kwork.ru/projects/998877/view")
        == "kwork.ru/projects/998877"
    )
    assert (
        extract_canonical_order_key("https://workspace.ru/tenders/ii-agent-19137/")
        == "workspace.ru/tenders/19137"
    )
    assert (
        extract_canonical_order_key(
            "https://t.me/some_channel/42",
            text="Новый заказ: https://fl.ru/projects/5531477/test.html",
        )
        == "fl.ru/projects/5531477"
    )
    h1 = compute_canonical_hash("https://www.fl.ru/projects/5531477/slug-one.html")
    h2 = compute_canonical_hash("https://fl.ru/projects/5531477/slug-two.html?ref=bot")
    assert h1 is not None and h1 == h2


def test_extract_budget_variants() -> None:
    assert extract_budget("Сделать бота, бюджет 15 000 руб.") == "15 000 руб"
    assert extract_budget("Сделать бота, 15000 руб") == "15000 руб"
    assert extract_budget("Разработка бота - 6000UAH") == "6000UAH"
    assert extract_budget("Парсинг базы - 1798UAH") == "1798UAH"
    assert extract_budget("Скрипт на Python, оплата ₽10000") == "₽10000"
    assert extract_budget("Нужен бот, бюджет: 30000") == "бюджет: 30000"
    assert extract_budget("Need a scraper, budget $150") == "$150"
    assert extract_budget("Парсер WB, оплата 200 USDT") == "200 USDT"
    assert extract_budget("Нужен скрипт, 15к ₽") == "15к ₽"
    assert extract_budget("Бюджет обсуждается, пишите в лс") is None


def test_extract_contact_username() -> None:
    text = "Пишите в лс @client_dev или в канал @freelance_chat"
    assert extract_contact_username(text) == "client_dev"
    assert extract_contact_username(text, exclude_username="@client_dev") == "freelance_chat"
    assert extract_contact_username("Без контактов, email test@example.com") is None


def test_level1_basic_rules() -> None:
    cfg = FilterConfig(
        min_text_length=20,
        include_keywords=["python", "парсер"],
        include_regex=[r"\bбот\w*\b"],
        exclude_keywords=["ищу работу", "tilda"],
        exclude_regex=[r"\b1[сc]\b"],
    )
    assert not check_level1("коротко", cfg).passed
    assert check_level1("Нужен парсер цен с сайта на Python срочно", cfg).passed
    assert check_level1("Требуется доработать бота для магазина", cfg).passed
    assert not check_level1("Ищу работу Python разработчиком, пишу парсеры", cfg).passed
    assert not check_level1("Нужен специалист по 1С и интеграции с ботом", cfg).passed
    assert not check_level1("Сделайте красивый лендинг на Tilda с формой", cfg).passed
    assert not check_level1("Просто длинное сообщение без единого совпадения по теме", cfg).passed


def test_filter_cases_dataset() -> None:
    cases_path = ROOT / "tests" / "filter_cases.json"
    config_path = ROOT / "config.json"
    if not cases_path.exists() or not config_path.exists():
        pytest.skip("config.json or tests/filter_cases.json not present yet")

    cfg = load_config(config_path)
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    assert isinstance(cases, list) and len(cases) > 0

    failures: list[str] = []
    for case in cases:
        res = check_level1(case["text"], cfg.filters)
        expected = bool(case["expected_pass"])
        if res.passed != expected:
            failures.append(
                f"{case.get('id')}: expected={expected}, got={res.passed} "
                f"(reason={res.reason}, rule={res.matched_rule})"
            )

    assert not failures, "Filter case mismatches:\n" + "\n".join(failures)


def test_level2_gemini_responses_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('src.filters._GEMINI_MIN_INTERVAL_SEC', 0)
    llm_cfg = LlmConfig(enabled=True, model="gemini-2.5-flash-lite", timeout_sec=5.0, prompt="Test")

    async def _run() -> None:
        # 1. Valid positive response with fit_level, fit_reason, reply_draft
        def handler_ok(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("x-goog-api-key") == "secret-key"
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "is_order": True,
                                            "summary": "Парсер Wildberries в Google Sheets",
                                            "budget": "15 000 руб",
                                            "fit_level": "GREEN",
                                            "fit_reason": "  Понятный парсер с нуля  ",
                                            "reply_draft": "  Привет! Сделаю парсер WB с выгрузкой в Google Таблицы. Сколько артикулов нужно отслеживать?  ",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_ok)) as client:
            res = await check_level2_gemini("Нужен парсер WB", llm_cfg, "secret-key", client=client)
            assert res.is_order is True
            assert res.used_llm is True
            assert res.summary == "Парсер Wildberries в Google Sheets"
            assert res.budget == "15 000 руб"
            assert res.fit_level == "green"
            assert res.fit_reason == "Понятный парсер с нуля"
            assert res.reply_draft == (
                "Привет! Сделаю парсер WB с выгрузкой в Google Таблицы. "
                "Сколько артикулов нужно отслеживать?"
            )

        # 1b. Invalid fit_level -> None
        def handler_bad_fit(request: httpx.Request) -> httpx.Response:
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "is_order": True,
                                            "summary": "Бот",
                                            "budget": None,
                                            "fit_level": "purple",
                                            "fit_reason": "null",
                                            "reply_draft": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_fit)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "secret-key", client=client)
            assert res.is_order is True
            assert res.fit_level is None
            assert res.fit_reason is None
            assert res.reply_draft is None

        # 2. Valid negative response
        def handler_reject(request: httpx.Request) -> httpx.Response:
            body = {
                "candidates": [
                    {"content": {"parts": [{"text": '{"is_order": false, "summary": null, "budget": null}'}]}}
                ]
            }
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_reject)) as client:
            res = await check_level2_gemini("Ищу работу", llm_cfg, "secret-key", client=client)
            assert res.is_order is False
            assert res.used_llm is True

        # 3. HTTP 500 -> deferred without AI approval
        def handler_err(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Internal Server Error")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_err)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "secret-key", client=client)
            assert res.is_order is False
            assert res.used_llm is False
            assert res.fallback_reason == "http_500"
            assert res.fit_level is None
            assert res.fit_reason is None
            assert res.reply_draft is None

        # 4. Malformed JSON -> deferred without AI approval
        def handler_bad_json(request: httpx.Request) -> httpx.Response:
            body = {"candidates": [{"content": {"parts": [{"text": "not valid json"}]}}]}
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_json)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "secret-key", client=client)
            assert res.is_order is False
            assert res.used_llm is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# StateStore & GitHubStateSync
# ---------------------------------------------------------------------------


def test_state_store_cold_start_dedup_ttl_and_alerts(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = StateStore(state_file)
    store.load()
    assert store.sequence == 0
    assert store.telegram_last_ids == {}

    # Monotonic telegram last_id
    store.set_telegram_last_id("@TestChat", 100)
    store.set_telegram_last_id("@testchat", 50)
    assert store.get_telegram_last_id("@TESTCHAT") == 100

    # Dedup hashes with 7-day TTL
    now = 1_700_000_000.0
    old_ts = now - 8 * 86400
    fresh_ts = now - 2 * 86400
    store.mark_hash_seen("old_hash", now=old_ts)
    store.mark_hash_seen("fresh_hash", now=fresh_ts)
    removed = store.prune(ttl_days=7, now=now)
    assert removed == 1
    assert not store.is_hash_seen("old_hash")
    assert store.is_hash_seen("fresh_hash")

    # Critical alert cooldown
    assert store.should_send_critical_alert("telegram_auth", now=now)
    store.record_critical_alert("telegram_auth", now=now)
    assert not store.should_send_critical_alert("telegram_auth", now=now + 3600)
    assert store.should_send_critical_alert("telegram_auth", now=now + 25 * 3600)
    store.clear_critical_alert("telegram_auth")
    assert store.should_send_critical_alert("telegram_auth", now=now + 10)

    # Save & reload
    assert store.save() is True
    assert store.sequence == 1
    reloaded = StateStore(state_file)
    reloaded.load()
    assert reloaded.sequence == 1
    assert reloaded.get_telegram_last_id("@testchat") == 100
    assert reloaded.is_hash_seen("fresh_hash")


def test_github_state_sync_cold_start_fail_closed_and_publish(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Cold start (404 release)
        store = StateStore(tmp_path / "cold.json")

        def handler_404(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "Not Found"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_404)) as client:
            sync = GitHubStateSync("owner/repo", "tok", store, client=client)
            await sync.restore()
            assert store.sequence == 0

        # 2. Fail-closed on 500 error during restore
        def handler_500(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Server error")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as client:
            sync = GitHubStateSync("owner/repo", "tok", store, client=client)
            with pytest.raises(StateError):
                await sync.restore()

        # 3. Publish + cleanup keeping 2 previous backups
        store.sequence = 3
        store.set_telegram_last_id("@chat", 42)
        store.save()
        deleted_ids: list[str] = []

        existing_assets = [
            {"id": 103, "name": "state-00000000000000000003-aaaaaaaaaaaa.json", "size": 10},
            {"id": 102, "name": "state-00000000000000000002-bbbbbbbbbbbb.json", "size": 10},
            {"id": 101, "name": "state-00000000000000000001-cccccccccccc.json", "size": 10},
        ]

        def handler_publish(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/releases/tags/monitor-state"):
                return httpx.Response(200, json={"id": 999, "assets": existing_assets})
            if request.method == "POST" and "/releases/999/assets" in request.url.path:
                body = request.content
                return httpx.Response(
                    201,
                    json={
                        "id": 104,
                        "size": len(body),
                        "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
                    },
                )
            if request.method == "DELETE" and "/releases/assets/" in request.url.path:
                deleted_ids.append(request.url.path.rsplit("/", 1)[-1])
                return httpx.Response(204)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_publish)) as client:
            sync = GitHubStateSync("owner/repo", "tok", store, client=client)
            await sync.publish()
            # Keeps new + 2 previous (103, 102), deletes 101
            assert deleted_ids == ["101"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Notifier: HTML formatting, escaping, truncation, buttons
# ---------------------------------------------------------------------------


def test_notifier_formatting_escaping_and_buttons() -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    item = OrderItem(
        source_type="telegram",
        source_title="Чат <Python & Bots>",
        item_id="@chat:10",
        text="Нужен бот <script>alert(1)</script> & API " + ("слово " * 200),
        url="https://t.me/testchat/10",
        author_username="client_user",
        published_at=now - timedelta(minutes=4),
    )
    rendered = format_order_html(
        item,
        summary="Бот <aiogram> & БД",
        budget="10 000 ₽",
        max_text_length=120,
        fit_level="green",
        fit_reason="3/10 — Понятный бот <с нуля> & БД",
        reply_draft="Привет! Сделаю бота на <aiogram> & SQLite. Какая нагрузка ожидается?",
        now_utc=now,
    )
    assert rendered.startswith("💰 <b>10 000 ₽</b> · 🟢 3/10 — Понятный бот &lt;с нуля&gt; &amp; БД\n")
    assert "<b>📌 Чат &lt;Python &amp; Bots&gt;</b> · ⏱ 4 мин" in rendered
    assert "<b>👤 Контакт:</b> @client_user" in rendered
    assert "<b>🤖 Разбор:</b> Бот &lt;aiogram&gt; &amp; БД" in rendered
    assert "🔗 Ссылка:" not in rendered
    assert "<blockquote expandable>" in rendered
    assert "</blockquote>" in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "<code>" not in rendered
    assert len(rendered) <= TELEGRAM_MAX_HTML_LENGTH

    # AI fallback badge (budget first, then fallback)
    rendered_fallback = format_order_html(
        item,
        budget="5 000 ₽",
        ai_fallback=True,
        now_utc=now,
    )
    assert rendered_fallback.startswith("💰 <b>5 000 ₽</b> · ⚪ Без AI-разбора\n")

    # Yellow & red traffic lights
    rendered_yellow = format_order_html(item, fit_level="yellow", fit_reason="Размытое ТЗ", now_utc=now)
    assert rendered_yellow.startswith("🟡 Размытое ТЗ\n")
    rendered_red = format_order_html(item, fit_level="red", fit_reason="Правка legacy", now_utc=now)
    assert rendered_red.startswith("🔴 Правка legacy\n")

    # Telegram 4096-char hard limit with heavy HTML escaping preserves header and summary
    huge_item = OrderItem(
        source_type="rss",
        source_title="Биржа",
        item_id="99",
        text="<&>" * 2000,
        url="https://example.com/99",
    )
    rendered_huge = format_order_html(
        huge_item,
        summary="Краткий разбор задачи и сложности",
        max_text_length=4000,
        fit_level="green",
        fit_reason="Отличный проект",
    )
    assert len(rendered_huge) <= TELEGRAM_MAX_HTML_LENGTH
    assert rendered_huge.startswith("🟢 Отличный проект\n")
    assert "<b>🤖 Разбор:</b> Краткий разбор задачи и сложности" in rendered_huge
    assert "<blockquote expandable>" in rendered_huge and rendered_huge.endswith("</blockquote>")

    # Inline buttons: Open Order URL + direct Write @author + optional Copy Reply (copy_text <= 256 chars)
    markup_url_only = build_reply_markup(item)
    assert markup_url_only == {
        "inline_keyboard": [[
            {"text": "🔗 Открыть заказ", "url": "https://t.me/testchat/10"},
            {"text": "✉️ Написать @client_user", "url": "https://t.me/client_user"},
        ]]
    }

    long_draft = "Привет! " + ("Соберу бота на aiogram с БД. " * 20)
    markup_both = build_reply_markup(item, reply_draft=long_draft)
    assert markup_both is not None
    assert len(markup_both["inline_keyboard"]) == 2
    assert markup_both["inline_keyboard"][0] == [
        {"text": "🔗 Открыть заказ", "url": "https://t.me/testchat/10"},
        {"text": "✉️ Написать @client_user", "url": "https://t.me/client_user"},
    ]
    copy_btn = markup_both["inline_keyboard"][1][0]
    assert copy_btn["text"] == "📋 Скопировать отклик"
    assert len(copy_btn["copy_text"]["text"]) <= 256

    no_url_with_contact = OrderItem(
        source_type="rss",
        source_title="RSS",
        item_id="1",
        text="text",
        author_username="some_user",
    )
    assert build_reply_markup(no_url_with_contact) == {
        "inline_keyboard": [[{"text": "✉️ Написать @some_user", "url": "https://t.me/some_user"}]]
    }
    no_btn_item = OrderItem(
        source_type="rss",
        source_title="RSS",
        item_id="1b",
        text="text",
    )
    assert build_reply_markup(no_btn_item) is None
    bad_url_item = OrderItem(
        source_type="rss",
        source_title="RSS",
        item_id="2",
        text="text",
        url="ftp://invalid.example.com/task",
    )
    assert build_reply_markup(bad_url_item) is None
    assert truncate_text("короткий текст", 100) == "короткий текст"


def test_freshness_and_smart_disable_notification() -> None:
    day_utc = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)  # 14:00 UTC+3
    night_utc = datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc)  # 04:00 UTC+3

    assert format_freshness(day_utc - timedelta(minutes=5), now_utc=day_utc) == ("⏱ 5 мин", False)
    assert format_freshness(day_utc - timedelta(hours=1), now_utc=day_utc) == ("⏱ 1 ч", False)
    assert format_freshness(day_utc - timedelta(hours=3), now_utc=day_utc) == ("⏳ 3 ч", True)
    assert format_freshness(day_utc - timedelta(days=2), now_utc=day_utc) == ("⏳ 2 дн", True)

    fresh_pub = day_utc - timedelta(minutes=10)
    stale_pub = day_utc - timedelta(hours=3)

    # Normal green fresh daytime order -> loud (disable_notification=False)
    assert not should_disable_notification(
        fit_level="green", used_llm=True, llm_enabled=True, published_at=fresh_pub, now_utc=day_utc
    )
    # Red -> silent
    assert should_disable_notification(
        fit_level="red", used_llm=True, llm_enabled=True, published_at=fresh_pub, now_utc=day_utc
    )
    # Night (04:00 UTC+3) -> silent
    assert should_disable_notification(
        fit_level="green", used_llm=True, llm_enabled=True, published_at=night_utc - timedelta(minutes=5), now_utc=night_utc
    )
    # AI fallback -> silent
    assert should_disable_notification(
        fit_level=None, used_llm=False, llm_enabled=True, published_at=fresh_pub, now_utc=day_utc
    )
    # Stale (>2h) -> silent
    assert should_disable_notification(
        fit_level="green", used_llm=True, llm_enabled=True, published_at=stale_pub, now_utc=day_utc
    )

    # Verify TelegramNotifier sends disable_notification=True in payload
    captured: list[dict] = []

    def handler_tg(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    async def _send() -> None:
        item = OrderItem(
            source_type="rss",
            source_title="FL.ru",
            item_id="1",
            text="Нужен бот",
            url="https://www.fl.ru/projects/1/",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_tg)) as client:
            notifier = TelegramNotifier("tok", "123", client=client)
            ok = await notifier.send_order(
                item, fit_level="red", fit_reason="Legacy", used_llm=True, llm_enabled=True
            )
            assert ok is True

    asyncio.run(_send())
    assert captured and captured[0].get("disable_notification") is True


# ---------------------------------------------------------------------------
# RSS Source: XML parsing & HTML cleaning
# ---------------------------------------------------------------------------


def test_rss_parsing_and_html_cleaning(tmp_path: Path) -> None:
    raw_html = "<p>Нужен <b>парсер</b> Wildberries.<br/>Бюджет: 10&nbsp;000&nbsp;₽</p><script>bad()</script>"
    cleaned = html_to_text(raw_html)
    assert "парсер" in cleaned
    assert "<b>" not in cleaned
    assert "bad()" not in cleaned

    sample_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Test Freelance</title>
        <item>
          <guid>https://example.com/task/1</guid>
          <title>Telegram-bot on Python</title>
          <link>https://example.com/task/1</link>
          <description>&lt;p&gt;Need aiogram bot. Contact @boss_client&lt;/p&gt;</description>
        </item>
        <item>
          <guid>https://example.com/task/2</guid>
          <title>Old seen task</title>
          <link>https://example.com/task/2</link>
          <description>Already processed</description>
        </item>
      </channel>
    </rss>
    """
    feed = RssFeedConfig(name="Test RSS", url="https://example.com/rss", enabled=True)
    state = StateStore(tmp_path / "rss_state.json")
    state.mark_rss_seen(feed.url, "https://example.com/task/2", now=time.time())

    items = parse_rss_bytes(sample_rss, feed, state=state)
    assert len(items) == 1
    assert items[0].source_title == "Test RSS"
    assert items[0].url == "https://example.com/task/1"
    assert items[0].author_username == "boss_client"
    assert "<p>" not in items[0].text
    assert "Telegram-bot on Python" in items[0].text


def test_compute_sleep_seconds_day_and_night() -> None:
    from datetime import datetime, timezone
    from src.main import compute_sleep_seconds

    # 14:00 UTC+3 (11:00 UTC) -> day interval 30s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)) == 30
    # 01:30 UTC+3 (22:30 UTC) -> still day interval 30s
    assert compute_sleep_seconds(datetime(2026, 12, 4, 22, 30, tzinfo=timezone.utc)) == 30
    # 03:00 UTC+3 (00:00 UTC) -> night interval 30s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)) == 30
    # 08:40 UTC+3 (05:40 UTC) -> capped to 20 min (1200s) until 09:00
    assert compute_sleep_seconds(datetime(2026, 12, 5, 5, 40, tzinfo=timezone.utc), night_interval_sec=3600) == 1200
    # 09:00 UTC+3 (06:00 UTC) -> day interval 30s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)) == 30


@pytest.mark.parametrize("bot", [
    "KworkPulseBot", "FL_StarBot", "Freelance_find_bot", "Zafyr_bot",
    "golubin_bot", "LeadRadarBot", "oruntbot",
])
def test_extract_bot_order_url_from_entities_and_skip_self_bot(bot: str) -> None:
    from types import SimpleNamespace
    from src.telegram_source import _extract_bot_order_url

    msg_with_entity = SimpleNamespace(
        reply_markup=SimpleNamespace(
            rows=[
                SimpleNamespace(
                    buttons=[SimpleNamespace(url=f"https://t.me/{bot}?start=ref")]
                )
            ]
        ),
        entities=[
            SimpleNamespace(url=f"https://t.me/{bot}"),
            SimpleNamespace(url="https://kwork.ru/projects/123456/view"),
        ],
    )
    assert (
        _extract_bot_order_url(msg_with_entity, "Новый заказ! Открыть проект", bot)
        == "https://kwork.ru/projects/123456/view"
    )

    msg_only_self = SimpleNamespace(
        reply_markup=None,
        entities=[SimpleNamespace(url=f"https://t.me/{bot}")],
    )
    assert _extract_bot_order_url(msg_only_self, "Текст без внешней ссылки", bot) is None

    # Strict regex: FL_StarBot must NOT match FL_StarBot_extra
    msg_similar_name = SimpleNamespace(
        reply_markup=None,
        entities=[SimpleNamespace(url=f"https://t.me/{bot}_extra/10")],
    )
    assert (
        _extract_bot_order_url(msg_similar_name, "Заказ", bot)
        == f"https://t.me/{bot}_extra/10"
    )


@pytest.mark.parametrize(("quota_id", "expected_delay"), [
    ("GenerateRequestsPerDayPerProjectPerModel-FreeTier", 3605),
    ("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", 75),
])
def test_gemini_quota_fallback_survives_shift(
    quota_id: str, expected_delay: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog,
) -> None:
    now = datetime(2026, 12, 6, 7, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("src.filters.time.time", lambda: now)
    monkeypatch.setattr("src.filters._GEMINI_MIN_INTERVAL_SEC", 0)
    cfg = LlmConfig(enabled=True, model="primary", fallback_models=["reserve"])
    state = StateStore(tmp_path / "state.json")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        calls.append(model)
        if model == "primary":
            return httpx.Response(429, json={"error": {
                "message": "do not log this sensitive body sample",
                "details": [
                    {"violations": [{"quotaId": quota_id}]},
                    {"retryDelay": f"{expected_delay}s"},
                ],
            }})
        return httpx.Response(503)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await check_level2_gemini("Текст", cfg, "test-key", client, state)
            assert not result.is_order and result.fallback_reason == "http_503"
            assert state.backoff_until("gemini:primary") == now + expected_delay
            assert state.backoff_until("gemini:reserve") == now + 60
            assert quota_id in caplog.text
            assert "sensitive body" not in caplog.text

            state.save()
            restored = StateStore(state.path)
            restored.load()
            result = await check_level2_gemini("Другой текст", cfg, "test-key", client, restored)
            assert not result.used_llm and result.fallback_reason == "cooldown"

    asyncio.run(run())
    assert calls == ["primary", "reserve"]


def test_gemini_day_without_retry_hint_resets_at_pacific_midnight() -> None:
    from src.filters import _gemini_cooldown

    now = datetime(2026, 7, 5, 6, tzinfo=timezone.utc).timestamp()
    response = httpx.Response(429, json={"error": {"message": "daily request limit exceeded"}})
    category, delay, _ = _gemini_cooldown(response, now)
    assert (category, delay) == ("rpd", 3600)


def test_rss_keeps_max_age_window_after_start_and_restart(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_str = (now - timedelta(hours=MAX_ORDER_AGE_HOURS - 2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    old_str = (now - timedelta(hours=MAX_ORDER_AGE_HOURS + 4)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Feed</title>
      <item><guid>id-new</guid><title>Fresh task</title><link>https://example.com/1</link><pubDate>{recent_str}</pubDate></item>
      <item><guid>id-old</guid><title>Old task</title><link>https://example.com/2</link><pubDate>{old_str}</pubDate></item>
    </channel></rss>
    """.encode("utf-8")

    feed = RssFeedConfig(name="Feed", url="https://example.com/rss", enabled=True)
    state = StateStore(tmp_path / "rss_cold.json")

    def handler_rss(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=rss_xml)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_rss)) as client:
            # An item within MAX_ORDER_AGE_HOURS remains eligible on cold start.
            items = await fetch_rss_items([feed], state, client=client)
            assert [i.title for i in items] == ["Fresh task"]
            assert state.is_rss_seen(feed.url, "id-old")

            state2 = StateStore(tmp_path / "rss_warm.json")
            state2.mark_rss_seen(feed.url, "id-already-seen")
            items_warm = await fetch_rss_items([feed], state2, client=client)
            assert [i.title for i in items_warm] == ["Fresh task"]

    asyncio.run(_run())


def test_telegram_web_source_parsing() -> None:
    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    html_doc = f"""
    <div class="tgme_widget_message_wrap">
      <div data-post="python_jobs/100">
        <div class="tgme_widget_message_text">Старый пост</div>
        <time datetime="{old_iso}"></time>
      </div>
    </div>
    <div class="tgme_widget_message_wrap">
      <div data-post="python_jobs/101">
        <div class="tgme_widget_message_text">Нужен <b>Telegram-бот</b> на Python</div>
        <time datetime="{now_iso}"></time>
      </div>
    </div>
    """
    items, last_id = parse_telegram_web_html(html_doc, "python_jobs", "Python Jobs", last_id=None)
    assert last_id == 101
    assert len(items) == 1
    assert items[0].url == "https://t.me/python_jobs/101"
    assert "Telegram-бот" in items[0].text

    # Warm run with last_id=101 returns nothing new
    items2, last_id2 = parse_telegram_web_html(html_doc, "python_jobs", "Python Jobs", last_id=101)
    assert items2 == []
    assert last_id2 == 101


def test_freelance_ru_source_parsing(tmp_path: Path) -> None:
    sample_html = """
    <article class="task-card">
      <a class="task-card__title-link" href="/task/view/555111">Парсер Wildberries на Python</a>
      <p class="task-card__desc">Нужно собирать цены и остатки раз в час.</p>
      <div class="task-card__budget">12 000 руб.</div>
    </article>
    <article class="task-card">
      <a class="task-card__title-link" href="/task/view/555112">Уже просмотренный заказ</a>
      <p class="task-card__desc">Описание</p>
      <div class="task-card__budget">Договорная</div>
    </article>
    """
    state = StateStore(tmp_path / "flru.json")
    state.mark_rss_seen("https://freelance.ru/task", "555112")
    items = parse_freelance_ru_html(sample_html, state=state)
    assert len(items) == 1
    assert items[0].url == "https://freelance.ru/task/view/555111"
    assert "Бюджет: 12 000 руб." in items[0].text


def test_web_boards_sources_parsing(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "boards.json")

    # 1. Workspace.ru (skips closed tenders, parses open)
    ws_html = """
    <div class="vacancies__card _tender" data-tender-card>
      <div class="tendercart-type__status-public" data-change-status-text="open">Идет прием заявок</div>
      <div class="b-tender__block--title">
        <div class="b-tender__title _wide">
          <a href="/tenders/ii-agent-dlya-crm-19137/">ИИ-агент для CRM</a>
        </div>
        <div class="b-tender__info-item-text">до&nbsp;150 000&nbsp;<span class="rub _bold"></span></div>
      </div>
      <div class="b-tender__info">
        <div class="b-tender__info-item-title">Опубликован</div>
        <div class="b-tender__info-item-text">02 декабря 2026</div>
      </div>
    </div>
    <div class="vacancies__card _tender" data-tender-card>
      <div class="tendercart-type__status-public _finished" data-change-status-text="close">Завершён</div>
      <div class="b-tender__block--title">
        <div class="b-tender__title _wide"><a href="/tenders/old-19000/">Старый тендер</a></div>
      </div>
      <div class="b-tender__info"></div>
    </div>
    """
    ws_items = parse_workspace_html(ws_html, "https://workspace.ru/tenders/crm/", "Workspace.ru — CRM", state=state)
    assert len(ws_items) == 1
    assert ws_items[0].url == "https://workspace.ru/tenders/ii-agent-dlya-crm-19137/"
    assert "150 000 ₽" in ws_items[0].text
    assert ws_items[0].published_at is not None

    # 2. Kadrof.ru
    kd_html = """
    <div class="post project-list">
      <div class="date">03.12.2026 в 23:35</div>
      <div class="project-title">
        <h6><a href="/work/112395">Сделать Telegram-бота</a></h6>
        <div class="budget">25 000 руб.</div>
      </div>
      <div class="clear"></div>
      Нужен бот на aiogram с интеграцией в Google Sheets.
      <div class="project-info"></div>
    </div>
    """
    kd_items = parse_kadrof_html(kd_html, state=state)
    assert len(kd_items) == 1
    assert kd_items[0].item_id == f"{KADROF_URL}|112395"
    assert kd_items[0].url == "https://www.kadrof.ru/work/112395"
    assert "25 000 руб." in kd_items[0].text
    assert kd_items[0].published_at is not None

    # 3. Onliner Услуги
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    on_html = """
    <div class="service-offers__unit">
      <a href="/tasks/1458984" class="service-offers__link">
        <span class="service-offers__name">Парсер товаров с сайта</span>
        <span class="service-offers__time">15 минут назад</span>
        <span class="service-offers__description">Собрать каталог в Excel на Python</span>
      </a>
      <a class="service-offers__details-item service-offers__details-item_briefcase">Программирование</a>
      <div class="service-offers__price"><span>200 р.</span></div>
    </div>
    """
    on_items = parse_onliner_html(on_html, state=state, now_utc=now)
    assert len(on_items) == 1
    assert on_items[0].item_id == f"{ONLINER_URL}|1458984"
    assert on_items[0].url == "https://s.onliner.by/tasks/1458984"
    assert "200 р." in on_items[0].text
    assert on_items[0].published_at == now - timedelta(minutes=15)


def test_english_order_badge_in_card() -> None:
    from src.notifier import is_english_order

    en_item = OrderItem(
        source_type="telegram",
        source_title="Web3 Jobs",
        item_id="@web3hiring:1",
        text="Looking for a Python developer to build a Telegram bot with aiogram and SQLite. Budget $200.",
        url="https://t.me/web3hiring/1",
    )
    assert is_english_order(en_item.text) is True
    html_en = format_order_html(en_item, fit_level="green", fit_reason="2/10 — простой бот")
    assert "<b>📌 🇬🇧 EN · Web3 Jobs</b>" in html_en

    ru_item = OrderItem(
        source_type="telegram",
        source_title="Python Job",
        item_id="@job_python:1",
        text="Нужен Telegram-бот на Python aiogram с базой данных для приема заявок.",
        url="https://t.me/job_python/1",
    )
    assert is_english_order(ru_item.text) is False
    html_ru = format_order_html(ru_item, fit_level="green", fit_reason="2/10 — простой бот")
    assert "🇬🇧 EN" not in html_ru


def test_reddit_source_keeps_only_hiring_and_task(tmp_path: Path) -> None:
    from src.reddit_source import parse_reddit_posts

    state = StateStore(tmp_path / "reddit_state.json")
    posts = [
        {
            "id": "abc1",
            "title": "[Hiring] Need Python Telegram bot with SQLite ($150)",
            "selftext": "Looking for a dev to build a bot.",
            "permalink": "/r/forhire/comments/abc1/need_python_bot/",
            "created_utc": 1796420000,
        },
        {
            "id": "abc2",
            "title": "[For Hire] Python developer available",
            "selftext": "I can build bots.",
            "permalink": "/r/forhire/comments/abc2/for_hire/",
            "created_utc": 1796420000,
        },
        {
            "id": "abc3",
            "title": "[TASK] Scrape 1000 product prices to Google Sheets ($50)",
            "selftext": "Need a quick script.",
            "permalink": "/r/slavelabour/comments/abc3/scrape/",
            "created_utc": 1796420100,
        },
    ]
    items = parse_reddit_posts(posts, "forhire", state=state)
    assert len(items) == 2
    assert items[0].source_title == "Reddit r/forhire"
    assert items[0].url == "https://www.reddit.com/r/forhire/comments/abc1/need_python_bot/"
    assert items[1].item_id == "reddit:r/forhire|abc3"
    assert state.is_rss_seen("reddit:r/forhire", "abc2") is True


def test_chat_intent_and_url_exclusions() -> None:
    from src.filters import has_hiring_intent, mentions_crypto_payment

    cfg = load_config()
    for message in (
        "Вчера интеграция через API упала, сегодня вроде поднялась",
        "Кто пользуется дашбордом? Хочу понять есть ли там API",
        "Подскажите, нужен парсер, чтобы быстро посмотреть данные. Есть готовые?",
    ):
        assert check_level1(message, cfg.filters).passed
        assert not has_hiring_intent(message)
    assert has_hiring_intent("Подскажите, кто сделает бота на Python?")
    assert not has_hiring_intent("Как сделать парсер на Python самому?")
    assert has_hiring_intent("[Hiring] Build an automation script, payment 150 USDT")
    assert mentions_crypto_payment("Automation script\nPayment 150 USDT")
    assert not mentions_crypto_payment("Build a cryptocurrency dashboard\nBudget 150 USD")
    assert not check_level1("Нужно написать парсер данных на Python", cfg.filters, "https://shop.ua/task").passed
    assert compute_canonical_hash("https://example.com/?target=https://www.fl.ru/projects/12") is None
    assert compute_text_hash("Новый заказ: Настроить Python") != compute_text_hash("Новый заказ: Настроить aiogram")


def test_short_and_link_only_orders_reach_l2() -> None:
    cfg = load_config()
    assert check_level1("Нужен бот для заявок", cfg.filters).passed
    result = check_level1("", cfg.filters, "https://freelance.ru/task/view/123")
    assert result.passed and result.reason == "linked_order"
    assert not check_level1("", cfg.filters, "https://example.com/123").passed
    assert not check_level1("", cfg.filters, "https://kwork.ru/projects/123").passed
    assert check_level1(
        "Сопоставить товары в таблицах XLS по фотографиям",
        cfg.filters, "https://www.fl.ru/projects/123/catalog.html",
    ).passed
    assert not check_level1(
        "Разработка дизайна интерьера частного дома под ключ",
        cfg.filters, "https://www.fl.ru/projects/124/interior.html",
    ).passed
    assert extract_budget("Обработать 3 рубрики в каталоге") is None
    assert extract_budget("Бюджет: 150 BYN") == "150 BYN"


@pytest.mark.parametrize("text", [
    "Сопоставить товары в таблицах XLS по фотографиям",
    "Нужно починить формулы и выпадающий список в Excel",
    "В Excel формулы перестали считать итоговую сумму",
    "В таблице нужно исправить формулу расчёта скидки",
    "Перенести товары из одного CSV в другой по артикулу",
    "Объединить PDF по папкам и извлечь номера счетов",
    "Переименовать и уменьшить 400 фото для каталога",
    "Форма заказа WooCommerce перестала отправлять заявки на почту",
    "Форма на сайте не отправляет письма",
    "Доработать сайт на Tilda\nДоработать таблицу на сайте с фильтрами по категориям",
    "Нужно исправить JS-фильтр таблицы на Tilda",
    "Перенести сайт. Он сделан на Wix, перенос нужен на мой домен",
    "Настроить уведомление клиенту после оплаты и напоминание при неоплате",
    "Настроить оплату на сайте на Tilda: отправлять уведомление через RuSender",
    "Передавать данные из формы в Telegram",
    "Заявки из формы должны попадать в Telegram",
    "Подключить коллтрекинг и передавать звонки в Яндекс Метрику",
    "Пакетно расшифровать аудиофайлы в текст",
])
def test_plain_language_task_patterns(text: str) -> None:
    result = check_level1(text, load_config().filters)
    assert result.passed and result.reason == "task_pattern"


@pytest.mark.parametrize("text", [
    "Стильный сайт на Tilda по готовому макету, нужна чистая вёрстка",
    "Нужно создать лендинг на Tilda и отрисовать логотип",
    "Нужен бытовой фильтр для питьевой воды, помогите выбрать",
    "Ищу работу: могу настроить оплату и уведомления клиентам",
    "Нужен специалист в штат: починить формы и фильтры на сайте",
    "Перенести товары из одного CSV в другой. Оплата 700 грн",
    "Починить формулы в Excel, заявку подайте через Upwork",
    "Доработать фильтр карточек на сайте Kwork",
    "Переписать скрипт интеграции с 1С и настроить уведомления об оплате",
])
def test_task_patterns_respect_exclusions(text: str) -> None:
    assert not check_level1(text, load_config().filters).passed


def test_plain_language_task_and_advice_in_telegram() -> None:
    from src.filters import has_hiring_intent

    cfg = load_config()
    for text, expected in (
        ("Сопоставить товары в таблицах XLS по фото", True),
        ("Форма заказа WooCommerce перестала отправлять заявки на почту", True),
        ("Подскажите, кто исправит фильтр таблицы на Tilda?", True),
        ("Подскажите, как починить фильтр таблицы на Tilda?", False),
        ("Как самому объединить PDF и разложить по папкам?", False),
    ):
        l1 = check_level1(text, cfg.filters)
        assert l1.reason == "task_pattern"
        assert has_hiring_intent(text, specific_task=True) is expected


def test_gemini_discards_unfinished_output_and_uses_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.filters._GEMINI_MIN_INTERVAL_SEC", 0)
    cfg = LlmConfig(enabled=True, model="primary", fallback_models=["reserve"])
    calls = []

    def handler(request):
        body = json.loads(request.content)
        assert "freelance.ru/task/123" in body["contents"][0]["parts"][0]["text"]
        assert "бюджет" in body["systemInstruction"]["parts"][0]["text"]
        assert "Tilda, Wix и WordPress допустимы" in body["systemInstruction"]["parts"][0]["text"]
        calls.append(request.url.path)
        first = len(calls) == 1
        return httpx.Response(200, json={"candidates": [{
            "finishReason": "MAX_TOKENS" if first else "STOP",
            "content": {"parts": [
                {"thought": True, "text": "consider the request"},
                {"text": '{"is_order":'},
                {"text": "true}" if first else "false}"},
            ]},
        }]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await check_level2_gemini(
                "Нужен бот для заявок", cfg, "test-key", client=client,
                order_key="freelance.ru/task/123",
            )
        assert result.used_llm and not result.is_order

    asyncio.run(run())
    assert len(calls) == 2 and "/reserve:" in calls[-1]


def test_collectors_retry_without_losing_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import EnvSettings
    from src.filters import Level2Result
    from src.main import _run_one_cycle

    state = StateStore(tmp_path / "cycle.json")
    cfg = load_config()
    env = EnvSettings(None, None, None, None, None, "test-key", None, None)
    pub = datetime.now(timezone.utc)
    alerts = []
    sends = []
    requests = []
    online = False
    delivery_ok = False

    def tg_item(message_id, text):
        return OrderItem(
            "telegram", "Тест", f"@chat:{message_id}", text,
            url=f"https://t.me/chat/{message_id}", published_at=pub,
            telegram_target="chat", telegram_message_id=message_id,
        )

    class Notifier:
        async def send_order(self, item, **kwargs):
            sends.append(item.item_id)
            return delivery_ok or item.item_id == "@chat:13"

        async def send_critical_alert(self, key, message, store):
            if store.should_send_critical_alert(key):
                alerts.append(key)
                store.record_critical_alert(key)

    async def fetch_web(config, store, client, scan_ids, *, on_batch):
        scan_ids["chat"] = 14
        return [
            item for item in (
                    tg_item(10, "Как самому починить форму заявок на сайте с дашбордом?"),
                    tg_item(11, "Сопоставить товары в таблицах XLS по фотографиям"),
                tg_item(13, "Ищу разработчика парсера цен на Playwright"),
            ) if item.telegram_message_id > (store.get_telegram_last_id("chat") or 0)
        ]

    async def fetch_rss(feeds, store, client, *, on_batch):
        if store.is_rss_seen("feed", "19"):
            return []
        return [OrderItem("rss", "Тест", "feed|19", "Сделать бота для сбора заявок в Telegram", published_at=pub)]

    async def empty(*args, **kwargs):
        return []

    async def llm(text, *args, **kwargs):
        requests.append(text)
        if not online:
            return Level2Result(False, fallback_reason="rpd")
        return Level2Result(True, used_llm=True)

    for target, mock in {
        "fetch_telegram_web_items": fetch_web, "fetch_rss_items": fetch_rss,
        "fetch_freelance_ru_items": empty, "fetch_web_boards_items": empty,
        "fetch_reddit_items": empty, "check_level2_gemini": llm,
    }.items():
        monkeypatch.setattr("src.main." + target, mock)

    async def run():
        nonlocal state, online, delivery_ok
        async with httpx.AsyncClient() as client:
            for _ in range(2):
                await _run_one_cycle(cfg, env, state, Notifier(), client, None, dry_run=True)
                assert state.get_telegram_last_id("@chat") == 10
                assert not state.is_rss_seen("feed", "19")
                state.save()
                state = StateStore(state.path)
                state.load()
            assert alerts == ["gemini_unavailable"]
            assert sends == []
            assert all("дашборд" not in text for text in requests)
            online = True
            await _run_one_cycle(cfg, env, state, Notifier(), client, None, dry_run=True)
            assert sorted(sends) == ["@chat:11", "@chat:13", "feed|19"]
            assert state.get_telegram_last_id("chat") == 10
            assert not state.is_rss_seen("feed", "19")
            state.save()
            state = StateStore(state.path)
            state.load()
            delivery_ok = True
            await _run_one_cycle(cfg, env, state, Notifier(), client, None, dry_run=True)
            assert sorted(sends[3:]) == ["@chat:11", "feed|19"]
            assert state.get_telegram_last_id("chat") == 14
            assert state.is_rss_seen("feed", "19")

    asyncio.run(run())


def test_distinct_catalog_orders_with_same_text_get_independent_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import EnvSettings
    from src.filters import Level2Result
    from src.main import _run_one_cycle

    text = "Нужен скрипт Python, чтобы свести выгрузки из двух разных каталогов"
    published_at = datetime.now(timezone.utc)
    callbacks = []

    class Notifier:
        async def send_order(self, item, **kwargs):
            callbacks.append((item.item_id, kwargs["budget"]))
            return True

    async def fetch(*args, **kwargs):
        return [
            OrderItem(
                "rss", "Тест", f"feed|{n}", text,
                url=f"https://www.fl.ru/projects/{n}/catalog.html", published_at=published_at,
            )
            for n in (1, 2)
        ]

    async def empty(*args, **kwargs):
        return []

    async def llm(*args, order_key, **kwargs):
        return Level2Result(order_key.endswith("/2"), budget="100 USDT", used_llm=True)

    for name in (
        "fetch_telegram_web_items", "fetch_freelance_ru_items", "fetch_web_boards_items", "fetch_reddit_items",
    ):
        monkeypatch.setattr("src.main." + name, empty)
    monkeypatch.setattr("src.main.fetch_rss_items", fetch)
    monkeypatch.setattr("src.main.check_level2_gemini", llm)

    async def run():
        async with httpx.AsyncClient() as client:
            await _run_one_cycle(
                load_config(), EnvSettings(None, None, None, None, None, "test-key", None, None),
                StateStore(tmp_path / "state.json"), Notifier(), client, None, dry_run=True,
            )

    asyncio.run(run())
    assert callbacks == [("feed|2", None)]


def test_telethon_reads_oldest_unseen_first_and_stages_cursor(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from src.config import TelegramChatConfig, TelegramConfig
    from src.telegram_source import _fetch_single_chat

    state = StateStore(tmp_path / "state.json")
    state.set_telegram_last_id("@cHaT", 10)
    calls = []
    scans = {}

    class Client:
        async def iter_messages(self, entity, **kwargs):
            calls.append(kwargs)
            yield SimpleNamespace(id=11, raw_text="Нужен бот", sender=None)
            yield SimpleNamespace(id=12, raw_text="", sender=None)

    items = asyncio.run(_fetch_single_chat(
        Client(), TelegramChatConfig("@Chat", "Чат"), TelegramConfig(max_messages_per_chat=2),
        state, {"chat": SimpleNamespace(username="chat")}, scans,
    ))
    assert calls == [{"min_id": 10, "limit": 2, "reverse": True}]
    assert [item.telegram_message_id for item in items] == [11]
    assert scans == {"chat": 12}
    assert state.get_telegram_last_id("chat") == 10


@pytest.mark.parametrize("fresh_available", [True, False])
def test_telethon_skips_expired_pages_without_skipping_recent_messages(fresh_available):
    from types import SimpleNamespace
    from src.config import MAX_ORDER_AGE_HOURS, TelegramChatConfig, TelegramConfig
    from src.telegram_source import _fetch_single_chat

    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=MAX_ORDER_AGE_HOURS + 1)
    state = StateStore()
    state.set_telegram_last_id("chat", 10)
    calls = []
    scans = {}

    def message(id, date):
        return SimpleNamespace(id=id, date=date, raw_text="Нужен бот", sender=None)

    class Client:
        async def iter_messages(self, entity, **kwargs):
            calls.append(kwargs)
            if "min_id" in kwargs:
                yield message(11, old)
                yield message(12, old)
            elif "offset_date" in kwargs:
                if fresh_available:
                    yield message(1000, now)
                    yield message(1001, now)
            else:
                yield message(999, old)

    items = asyncio.run(_fetch_single_chat(
        Client(), TelegramChatConfig("@chat", "Чат"), TelegramConfig(max_messages_per_chat=2),
        state, {"chat": SimpleNamespace(username="chat")}, scans,
    ))
    assert calls[0] == {"min_id": 10, "limit": 2, "reverse": True}
    assert set(calls[1]) == {"offset_date", "limit", "reverse"}
    assert calls[1]["offset_date"] <= now - timedelta(hours=MAX_ORDER_AGE_HOURS) + timedelta(seconds=1)
    assert [item.telegram_message_id for item in items] == ([1000, 1001] if fresh_available else [])
    assert scans == {"chat": 1001 if fresh_available else 999}
    assert state.get_telegram_last_id("chat") == 10


def test_tme_web_catches_up_and_shares_canonical_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import TelegramChatConfig, TelegramConfig
    from src.telegram_web_source import fetch_telegram_web_items

    state = StateStore(tmp_path / "state.json")
    state.set_telegram_last_id("chat", 10)
    now = datetime.now(timezone.utc).isoformat()
    scans = {}
    seen_before = []

    def handler(request):
        before = request.url.params.get("before")
        seen_before.append(before)
        ids = [12, 13] if before is None else [10, 11]
        return httpx.Response(200, text="".join(
            f'<div class="tgme_widget_message_wrap"><div data-post="Chat/{mid}">'
            f'<div class="tgme_widget_message_text">Нужен <a href="https://kwork.ru/projects/{mid}">бот</a></div>'
            f'<time datetime="{now}"></time></div></div>' for mid in ids
        ))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_telegram_web_items(
                TelegramConfig(chats=[TelegramChatConfig("@Chat", "Чат")]), state, client, scans,
            )
        assert [item.telegram_message_id for item in items] == [11, 12, 13]
        assert items[0].url == "https://kwork.ru/projects/11"

    asyncio.run(run())
    assert seen_before == [None, "12"]
    assert scans == {"chat": 13} and state.get_telegram_last_id("@CHAT") == 10


@pytest.mark.parametrize("second_page", [429, 503, 200])
def test_tme_public_partial_history_keeps_items_without_cursor(tmp_path: Path, second_page: int) -> None:
    from src.config import TelegramChatConfig, TelegramConfig
    from src.telegram_web_source import fetch_telegram_web_items

    state = StateStore(tmp_path / "state.json")
    state.set_telegram_last_id("chat", 10)
    scans = {}
    now = datetime.now(timezone.utc).isoformat()

    def handler(request):
        if request.url.params.get("before"):
            return httpx.Response(second_page, text="No preview")
        return httpx.Response(200, text=(
            '<div class="tgme_widget_message_wrap"><div data-post="Chat/14">'
            '<div class="tgme_widget_message_text">Нужен бот для заявок</div>'
            f'<time datetime="{now}"></time></div>'
        ))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_telegram_web_items(
                TelegramConfig(chats=[TelegramChatConfig("@Chat", "Чат")]), state, client, scans,
            )

    assert [item.telegram_message_id for item in asyncio.run(run())] == [14]
    assert scans == {}
    assert state.get_telegram_last_id("chat") == 10
    assert (state.backoff_until("telegram:web") > 0) == (second_page == 429)


def test_state_rejects_bad_values_and_keeps_cooldowns_independent(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.json")
    state.path.write_text('{"last_critical_alert":{"key":"telegram_auth","timestamp":100}}')
    state.load()
    state.record_critical_alert("gemini_unavailable", now=101)
    assert not state.should_send_critical_alert("telegram_auth", now=102)
    assert not state.should_send_critical_alert("gemini_unavailable", now=102)

    assert state.save()
    state.load()
    assert not state.should_send_critical_alert("telegram_auth", now=102)
    with pytest.raises(StateError):
        StateStore.decode(b'{"seen_hashes":{"key":NaN}}')
    with pytest.raises(StateError):
        StateStore.decode(b'{"version":99}')


def test_pchel_keeps_only_recent_dated_items(tmp_path: Path) -> None:
    from src.web_boards_source import parse_pchel_html

    state = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
    url = "https://pchel.net/jobs/programming/"
    html = "".join(
        f'<div class="project-block-cont"><div class="date">{date}</div>'
        f'<div class="project-title"><a href="/jobs/programming/task-{i}/">Python-проект</a></div></div>'
        for i, date in enumerate(("Срочный проект", "2 дня назад", "час назад"), 1)
    )
    items = parse_pchel_html(html, url, state=state, now_utc=now)
    assert [item.item_id for item in items] == [f"{url}|3"]
    assert items[0].published_at == now - timedelta(hours=1)
    assert state.rss_seen == {}


def test_source_http_backoffs_do_not_block_other_feeds(tmp_path: Path) -> None:
    from src.reddit_source import fetch_reddit_items

    state = StateStore(tmp_path / "state.json")
    feed = RssFeedConfig("FL.ru", "https://www.fl.ru/rss/all.xml")
    calls = []

    def handler(request):
        if request.url.host == "www.fl.ru":
            calls.append("fl.ru")
            return httpx.Response(403)
        sub = request.url.params["subreddit"]
        calls.append(sub)
        assert request.url.params["after"] == f"{MAX_ORDER_AGE_HOURS}h"
        if sub == "flaky":
            return httpx.Response(422, json={"error": "Timeout"})
        return httpx.Response(200, json={"data": []})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                await fetch_rss_items([feed], state, client)
                await fetch_reddit_items(state, client, subreddits=("flaky", "healthy"))

    asyncio.run(run())
    assert calls == ["fl.ru", "flaky", "healthy", "healthy"]


def test_gemini_switches_to_reserve_and_keeps_using_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.filters._GEMINI_MIN_INTERVAL_SEC", 0)
    state = StateStore(tmp_path / "state.json")
    cfg = LlmConfig(enabled=True, model="primary", fallback_models=["reserve"])
    calls = []

    def handler(request):
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        calls.append(model)
        if model == "primary":
            return httpx.Response(429, json={"error": {"message": "requests per day limit exceeded"}})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": '{"is_order":true,"summary":"OK"}'}]}}],
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                result = await check_level2_gemini("Текст", cfg, "test-key", client, state)
                assert result.used_llm and result.is_order and result.summary == "OK"

    asyncio.run(run())
    assert calls == ["primary", "reserve", "reserve"]


def test_flood_wait_pauses_next_telethon_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.errors import FloodWaitError
    from src.config import EnvSettings, TelegramChatConfig, TelegramConfig
    from src.telegram_source import TelegramCollector

    state = StateStore(tmp_path / "state.json")
    calls = []

    async def connect():
        calls.append("connect")
        raise FloodWaitError(request=None, capture=36000)

    collector = TelegramCollector(
        TelegramConfig(chats=[TelegramChatConfig("@chat", "Чат")]),
        EnvSettings(1, "fake", "fake", None, None, None, None, None),
    )
    monkeypatch.setattr(collector, "_ensure_connected", connect)
    assert asyncio.run(collector.fetch_items(state, {})) == []
    state.save()
    state.load()
    assert state.backoff_until("telegram:history") > time.time() + 35990
    assert asyncio.run(collector.fetch_items(state, {})) == []
    assert calls == ["connect"]


def test_restore_legacy_snapshot_without_writing_and_reject_same_sequence(tmp_path: Path) -> None:
    raw_state = b'{"version":1,"sequence":5,"telegram_last_ids":{"@ChaT":4},"rss_seen":{"feed|private-guid":10}}'
    asset = {
        "id": 100, "name": "state-00000000000000000005-aaaaaaaaaaaa.json",
        "digest": "sha256:" + hashlib.sha256(raw_state).hexdigest(),
    }
    assets = [asset]
    state = StateStore(tmp_path / "state.json")

    def handler(request):
        if request.url.path.endswith("monitor-state"):
            return httpx.Response(200, json={"id": 1, "assets": assets})
        return httpx.Response(200, content=raw_state)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHubStateSync("owner/repo", "test-token", state, client=client)
            await gh.restore(write_local=False)
            assert not state.path.exists()
            assert state.get_telegram_last_id("chat") == 4
            assert state.is_rss_seen("feed", "private-guid")
            assert "private-guid" not in repr(state.to_payload())
            assets.append({**asset, "id": 101, "name": "state-00000000000000000005-bbbbbbbbbbbb.json"})
            with pytest.raises(StateError, match="same sequence"):
                await gh.restore(write_local=False)

    asyncio.run(run())


def test_notifier_requires_confirmed_success_and_hides_ci_dry_run(capsys) -> None:
    item = OrderItem("telegram", "Тест", "@chat:1", "Текст закрытого чата")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": False}),
        )) as client:
            assert not await TelegramNotifier("test", "1", client=client).send_order(item)
            assert await TelegramNotifier(
                None, None, dry_run=True, client=client, show_dry_run_cards=False,
            ).send_order(item)

    asyncio.run(run())
    assert capsys.readouterr().out == ""


def test_notifier_escapes_just_published_and_bounds_llm_fields() -> None:
    now = datetime.now(timezone.utc)
    item = OrderItem("telegram", "Тест", "@chat:1", "Текст", published_at=now)
    card = format_order_html(
        item, summary="&" * 10000, budget="<" * 10000, fit_level="green",
        fit_reason=">" * 10000, now_utc=now,
    )
    assert "⏱ &lt;1 мин" in card
    assert len(card) <= TELEGRAM_MAX_HTML_LENGTH
    assert card.endswith("</blockquote>")


def test_paid_request_recognizes_specialist_phrases() -> None:
    from src.filters import has_hiring_intent

    assert has_hiring_intent("Посоветуйте спеца по парсингу ВБ, нужно выгружать цены") is True
    assert has_hiring_intent("Подскажите человека, который настроит телеграм-бота") is True
    assert has_hiring_intent("Подскажите, как самому настроить python на windows?") is False


def test_notifier_excludes_bot_contact_and_preserves_full_expandable_body() -> None:
    long_text = "Нужен парсер каталога товаров на Python. " + ("Детали ТЗ и требования. " * 70)
    assert len(long_text) > 1500
    item = OrderItem(
        source_type="telegram",
        source_title="ФРИЛАНС ЧАТ",
        item_id="@chat_frilans:55",
        text=long_text,
        url="https://t.me/chat_frilans/55",
        author_username="FL_StarBot",
        telegram_target="chat_frilans",
    )
    card = format_order_html(item, budget="15 000 ₽", fit_level="green", fit_reason="3/10 — парсер", max_text_length=700)
    assert card.startswith("💰 <b>15 000 ₽</b> · 🟢 3/10 — парсер\n")
    assert "👤 Контакт:" not in card
    assert "Детали ТЗ и требования." in card
    # Full text (~1720 chars) is preserved inside expandable blockquote, not cut at 700
    assert len(card) > 1500
    markup = build_reply_markup(item)
    assert markup == {"inline_keyboard": [[{"text": "🔗 Открыть заказ", "url": "https://t.me/chat_frilans/55"}]]}


def test_telegram_realtime_listener_and_instant_delivery(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from src.config import EnvSettings, TelegramChatConfig, TelegramConfig
    from src.main import _process_realtime_event
    from src.pending import PendingOrders
    from src.telegram_source import TelegramCollector

    async def _run() -> None:
        cfg = load_config(Path("config.json"))
        tg_cfg = TelegramConfig(
            chats=[TelegramChatConfig(target="@chat_frilans", title="ФРИЛАНС ЧАТ", enabled=True)]
        )
        env = EnvSettings(
            tg_api_id=123, tg_api_hash="hash", tg_string_session="sess",
            bot_token="bot_tok", target_chat_id="100", gemini_api_key="gem_key",
            github_token=None, github_repository=None,
        )
        collector = TelegramCollector(tg_cfg, env)

        handlers: list = []

        class _FakeClient:
            def is_connected(self) -> bool:
                return True

            def add_event_handler(self, cb, ev) -> None:
                handlers.append(cb)

        fake_entity = SimpleNamespace(id=1471337719, username="chat_frilans")
        collector._client = _FakeClient()
        collector._authorized = True
        collector._entity_cache = {"chat_frilans": fake_entity}
        collector._rebuild_chat_lookup({"chat_frilans": -1001471337719})

        received: list[tuple[list[OrderItem], dict[str, int]]] = []
        assert collector.attach_realtime_listener(lambda items, scans: received.append((items, scans))) is True
        assert collector.realtime_active is True
        assert len(handlers) == 1

        now = datetime.now(timezone.utc)
        fake_msg = SimpleNamespace(
            id=9001,
            raw_text="Нужен Telegram-бот на Python aiogram для заявок, бюджет 15 000 руб. Пишите @zakazchik_pro",
            message="",
            date=now,
            sender=SimpleNamespace(username="zakazchik_pro"),
            reply_markup=None,
            entities=[],
            out=False,
        )
        fake_event = SimpleNamespace(chat_id=-1001471337719, chat=fake_entity, message=fake_msg)
        await handlers[0](fake_event)

        assert len(received) == 1
        rt_items, rt_scans = received[0]
        assert rt_scans == {"chat_frilans": 9001}
        assert rt_items[0].author_username == "zakazchik_pro"

        sent_payloads: list[dict] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{
                            "content": {
                                "parts": [{
                                    "text": json.dumps({
                                        "is_order": True,
                                        "lead_type": "direct_order",
                                        "summary": "Бот на aiogram для заявок.",
                                        "budget": "15 000 руб",
                                        "fit_level": "green",
                                        "fit_reason": "2/10 — типовой бот",
                                        "reply_draft": "Привет! Сделаю бота на aiogram. Какие поля в заявке?",
                                        "reason": "ok",
                                    })
                                }]
                            }
                        }]
                    },
                )
            if "api.telegram.org" in str(request.url):
                sent_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
            return httpx.Response(404)

        state = StateStore(tmp_path / "rt_state.json")
        pending = PendingOrders()
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            notifier = TelegramNotifier("bot_tok", "100", client=client)
            sent = await _process_realtime_event(
                rt_items, rt_scans, cfg, env, state, notifier, client, pending,
                queue_secret=None, dry_run=False, tz_offset_hours=3,
            )
            assert sent == 1
            assert state.get_telegram_last_id("chat_frilans") == 9001
            assert len(sent_payloads) == 1
            assert sent_payloads[0]["text"].startswith("💰 <b>15 000 руб</b> · 🟢 2/10 — типовой бот\n")
            assert "<b>👤 Контакт:</b> @zakazchik_pro" in sent_payloads[0]["text"]
            kb = sent_payloads[0]["reply_markup"]["inline_keyboard"]
            assert kb[0][1] == {"text": "✉️ Написать @zakazchik_pro", "url": "https://t.me/zakazchik_pro"}

    asyncio.run(_run())
