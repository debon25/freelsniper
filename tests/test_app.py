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

from src.config import FilterConfig, LlmConfig, OrderItem, RssFeedConfig, load_config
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


def test_level2_gemini_responses_and_fail_open() -> None:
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

        # 3. HTTP 500 -> fail-open (order is NOT lost, LLM fields stay None)
        def handler_err(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Internal Server Error")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_err)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "secret-key", client=client)
            assert res.is_order is True
            assert res.used_llm is False
            assert res.fallback_reason == "http_500"
            assert res.fit_level is None
            assert res.fit_reason is None
            assert res.reply_draft is None

        # 4. Malformed JSON -> fail-open
        def handler_bad_json(request: httpx.Request) -> httpx.Response:
            body = {"candidates": [{"content": {"parts": [{"text": "not valid json"}]}}]}
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_json)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "secret-key", client=client)
            assert res.is_order is True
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
    assert rendered.startswith("🟢 3/10 — Понятный бот &lt;с нуля&gt; &amp; БД · 💰 10 000 ₽\n")
    assert "<b>📌 Чат &lt;Python &amp; Bots&gt;</b> · ⏱ 4 мин" in rendered
    assert "<b>🤖 Разбор:</b> Бот &lt;aiogram&gt; &amp; БД" in rendered
    assert "🔗 Ссылка:" not in rendered
    assert "<blockquote expandable>" in rendered
    assert "</blockquote>" in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "<code>" not in rendered
    assert len(rendered) <= TELEGRAM_MAX_HTML_LENGTH

    # AI fallback badge
    rendered_fallback = format_order_html(
        item,
        budget="5 000 ₽",
        ai_fallback=True,
        now_utc=now,
    )
    assert rendered_fallback.startswith("⚪ Без AI-разбора · 💰 5 000 ₽\n")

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

    # Inline buttons: Open Order URL + optional Copy Reply (copy_text <= 256 chars)
    markup_url_only = build_reply_markup(item)
    assert markup_url_only == {
        "inline_keyboard": [[{"text": "🔗 Открыть заказ", "url": "https://t.me/testchat/10"}]]
    }

    long_draft = "Привет! " + ("Соберу бота на aiogram с БД. " * 20)
    markup_both = build_reply_markup(item, reply_draft=long_draft)
    assert markup_both is not None
    assert len(markup_both["inline_keyboard"]) == 2
    assert markup_both["inline_keyboard"][0][0] == {
        "text": "🔗 Открыть заказ",
        "url": "https://t.me/testchat/10",
    }
    copy_btn = markup_both["inline_keyboard"][1][0]
    assert copy_btn["text"] == "📋 Скопировать отклик"
    assert len(copy_btn["copy_text"]["text"]) <= 256

    no_btn_item = OrderItem(
        source_type="rss",
        source_title="RSS",
        item_id="1",
        text="text",
        author_username="some_user",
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

    # 14:00 UTC+3 (11:00 UTC) -> day interval 180s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)) == 180
    # 01:30 UTC+3 (22:30 UTC) -> still day interval 180s
    assert compute_sleep_seconds(datetime(2026, 12, 4, 22, 30, tzinfo=timezone.utc)) == 180
    # 03:00 UTC+3 (00:00 UTC) -> night interval 3600s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)) == 3600
    # 08:40 UTC+3 (05:40 UTC) -> capped to 20 min (1200s) until 09:00
    assert compute_sleep_seconds(datetime(2026, 12, 5, 5, 40, tzinfo=timezone.utc)) == 1200
    # 09:00 UTC+3 (06:00 UTC) -> day interval 180s
    assert compute_sleep_seconds(datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)) == 180


def test_extract_bot_order_url_from_entities_and_skip_self_bot() -> None:
    from types import SimpleNamespace
    from src.telegram_source import _extract_bot_order_url

    msg_with_entity = SimpleNamespace(
        reply_markup=SimpleNamespace(
            rows=[
                SimpleNamespace(
                    buttons=[SimpleNamespace(url="https://t.me/FL_StarBot?start=ref")]
                )
            ]
        ),
        entities=[
            SimpleNamespace(url="https://t.me/FL_StarBot"),
            SimpleNamespace(url="https://kwork.ru/projects/123456/view"),
        ],
    )
    assert (
        _extract_bot_order_url(msg_with_entity, "Новый заказ! Открыть проект", "FL_StarBot")
        == "https://kwork.ru/projects/123456/view"
    )

    msg_only_self = SimpleNamespace(
        reply_markup=None,
        entities=[SimpleNamespace(url="https://t.me/FL_StarBot")],
    )
    assert _extract_bot_order_url(msg_only_self, "Текст без внешней ссылки", "FL_StarBot") is None

    # Strict regex: FL_StarBot must NOT match FL_StarBot_extra
    msg_similar_name = SimpleNamespace(
        reply_markup=None,
        entities=[SimpleNamespace(url="https://t.me/FL_StarBot_extra/10")],
    )
    assert (
        _extract_bot_order_url(msg_similar_name, "Заказ", "FL_StarBot")
        == "https://t.me/FL_StarBot_extra/10"
    )


def test_gemini_retries_on_429_and_503(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("src.filters.asyncio.sleep", _no_sleep)
    llm_cfg = LlmConfig(enabled=True, model="gemini-2.5-flash-lite", timeout_sec=5.0, prompt="Test")
    attempts = 0

    def handler_retry(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="Rate limit")
        if attempts == 2:
            return httpx.Response(503, text="Overloaded")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": '{"is_order": true, "summary": "OK after retry", "budget": null}'}
                            ]
                        }
                    }
                ]
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_retry)) as client:
            res = await check_level2_gemini("Нужен бот", llm_cfg, "key", client=client)
            assert res.used_llm is True
            assert res.summary == "OK after retry"
            assert attempts == 3

    asyncio.run(_run())


def test_rss_cold_start_24h_and_warm_detection(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_str = (now - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    old_str = (now - timedelta(hours=48)).strftime("%a, %d %b %Y %H:%M:%S +0000")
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
            # Cold start: old (>24h) item is filtered out and marked seen
            items = await fetch_rss_items([feed], state, client=client)
            assert [i.title for i in items] == ["Fresh task"]
            assert state.is_rss_seen(feed.url, "id-old")

            # Warm run: feed already has keys in state.rss_seen, so old unseen item WOULD pass
            state2 = StateStore(tmp_path / "rss_warm.json")
            state2.mark_rss_seen(feed.url, "id-already-seen")
            items_warm = await fetch_rss_items([feed], state2, client=client)
            assert len(items_warm) == 2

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
