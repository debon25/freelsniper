"""Unit and integration tests for the freelance order monitor."""
from __future__ import annotations

import asyncio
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
    compute_text_hash,
    extract_budget,
    extract_contact_username,
    normalize_for_dedup,
)
from src.notifier import (
    TELEGRAM_MAX_HTML_LENGTH,
    build_reply_markup,
    format_order_html,
    truncate_text,
)
from src.rss_source import html_to_text, parse_rss_bytes
from src.state import GitHubStateSync, StateError, StateStore

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Filters: Level 1, normalization, budget, contacts, Level 2 Gemini
# ---------------------------------------------------------------------------


def test_normalize_and_hash_dedup() -> None:
    a = "🔥 Нужен Telegram-бот на Python! Пишите: https://t.me/some_link"
    b = "нужен telegram бот на python пишите t.me/other_link!!!"
    assert normalize_for_dedup(a) == normalize_for_dedup(b)
    assert compute_text_hash(a) == compute_text_hash(b)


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
    item = OrderItem(
        source_type="telegram",
        source_title="Чат <Python & Bots>",
        item_id="@chat:10",
        text="Нужен бот <script>alert(1)</script> & API " + ("слово " * 200),
        url="https://t.me/testchat/10",
        author_username="client_user",
    )
    rendered = format_order_html(
        item,
        summary="Бот <aiogram> & БД",
        budget="10 000 ₽",
        max_text_length=120,
        fit_level="green",
        fit_reason="Понятный бот <с нуля> & БД",
        reply_draft="Привет! Сделаю бота на <aiogram> & SQLite. Какая нагрузка ожидается?",
    )
    assert rendered.startswith("🟢 Понятный бот &lt;с нуля&gt; &amp; БД\n")
    assert "<b>📌 Чат &lt;Python &amp; Bots&gt;</b>" in rendered
    assert "<b>Бюджет:</b> 10 000 ₽" in rendered
    assert "<b>🤖 Разбор:</b> Бот &lt;aiogram&gt; &amp; БД" in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "<code>" not in rendered
    assert len(rendered) <= TELEGRAM_MAX_HTML_LENGTH

    # Yellow & red traffic lights
    rendered_yellow = format_order_html(item, fit_level="yellow", fit_reason="Размытое ТЗ")
    assert rendered_yellow.startswith("🟡 Размытое ТЗ\n")
    rendered_red = format_order_html(item, fit_level="red", fit_reason="Правка legacy")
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
