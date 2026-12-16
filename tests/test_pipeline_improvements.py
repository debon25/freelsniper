import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.config import EnvSettings, OrderItem, TelegramChatConfig, load_config
from src.filters import Level2Result, check_level1
from src.main import _run_one_cycle, run_monitor
from src.notifier import TelegramNotifier
from src.pending import PendingOrders
from src.state import StateError, StateStore
from src.web_boards_source import ONLINER_SECTIONS, ONLINER_URL, fetch_web_boards_items


ENV = EnvSettings(None, None, None, None, None, "test-key", None, None)


@pytest.mark.parametrize(("text", "expected"), [
    ("Кто может подключить CRM к Telegram для новых заявок?", "direct_order"),
    ("Ищу человека, который настроит сверку оплат с заказами", "direct_order"),
    ("Нужен бот: через сутки напоминать об оставленных без оплаты заказах", "direct_order"),
    ("Разовый проект, не в штат: нужно сверять выгрузки заказов", "direct_order"),
    ("Как сделать, чтобы заявки из формы сами приходили в Telegram?", "potential_client"),
    ("Как быстро сверять остатки WB?", "potential_client"),
    ("Каждый день вручную свожу остатки WB и Ozon, достало.", "potential_client"),
    ("Бесплатный урок. Как свести отчёты WB в Excel, регистрация по ссылке.", None),
    ("Подскажите, где в кабинете WB скачать отчёт?", None),
    ("Подскажите, какие отчёты WB нужны бухгалтеру для декларации?", None),
    ("В штат нужен человек чинить формы и фильтры на сайте.", None),
    ("Тестовое задание без оплаты: свести отчёты в Excel.", None),
    ("Как оформить возврат на WB, если продавец не отвечает?", None),
])
def test_telegram_detects_actions_and_intent_before_include_gate(text, expected):
    result = check_level1(text, load_config().filters, telegram=True, allow_indirect=True)
    assert result.intent == expected
    assert result.passed is bool(expected)


def _mock_collectors(monkeypatch, *, telegram=(), rss=None):
    async def web(*args, scan_ids, **kwargs):
        for item in telegram:
            scan_ids[item.telegram_target] = item.telegram_message_id
        return list(telegram)

    monkeypatch.setattr("src.main.fetch_telegram_web_items", web)
    monkeypatch.setattr("src.main.fetch_rss_items", rss or AsyncMock(return_value=[]))
    for name in ("fetch_freelance_ru_items", "fetch_web_boards_items", "fetch_reddit_items"):
        monkeypatch.setattr(f"src.main.{name}", AsyncMock(return_value=[]))


def test_telegram_control_sample_reaches_expected_stage(monkeypatch):
    rows = (Path(__file__).parent / "telegram_control_sample.txt").read_text(encoding="utf-8").splitlines()
    cases = [row.split("|", 1) for row in rows]
    posts = [
        OrderItem(
            "telegram", "Пилот", str(index), text,
            published_at=datetime.now(timezone.utc), telegram_target="pilot", telegram_message_id=index,
        )
        for index, (_, text) in enumerate(cases, start=1)
    ]
    _mock_collectors(monkeypatch, telegram=posts)
    monkeypatch.setattr("src.main.LEAD_CHECKS_PER_CYCLE", len(cases))
    llm = AsyncMock(return_value=Level2Result(False, used_llm=True))
    monkeypatch.setattr("src.main.check_level2_gemini", llm)
    cfg = load_config()
    cfg.telegram.chats = [TelegramChatConfig("@pilot", "Пилот", allow_indirect=True)]

    async def run():
        async with httpx.AsyncClient() as client:
            await _run_one_cycle(cfg, ENV, StateStore(), SimpleNamespace(), client, None, True)

    asyncio.run(run())
    assert {call.args[0] for call in llm.await_args_list} == {
        text for category, text in cases if category in {"direct", "lead"}
    }


def test_sends_cards_while_source_scans_are_still_running(monkeypatch):
    now = datetime.now(timezone.utc)
    items = [
        OrderItem("rss", "Тест", f"feed|{n}", "Перенести товары из одного CSV в другой по артикулу",
                  url=f"https://www.fl.ru/projects/{n}/catalog.html", published_at=now)
        for n in (1, 2)
    ]

    async def run():
        delivered = asyncio.Queue()
        release_sources = asyncio.Event()
        boards_started = asyncio.Event()
        state = StateStore()

        async def rss(*args, on_batch, **kwargs):
            for item in items:
                on_batch([item])
            await release_sources.wait()
            return []

        async def boards(*args, **kwargs):
            boards_started.set()
            await release_sources.wait()
            return []

        async def send(item, **kwargs):
            await delivered.put(item.item_id)
            return True

        _mock_collectors(monkeypatch, rss=rss)
        monkeypatch.setattr("src.main.fetch_web_boards_items", boards)
        monkeypatch.setattr("src.main.check_level2_gemini", AsyncMock(
            return_value=Level2Result(True, used_llm=True),
        ))
        async with httpx.AsyncClient() as client:
            cycle = asyncio.create_task(_run_one_cycle(
                load_config(), ENV, state, SimpleNamespace(send_order=send), client, None, False,
            ))
            try:
                async with asyncio.timeout(2):
                    await boards_started.wait()
                    assert await delivered.get() == "feed|1"
                    assert await delivered.get() == "feed|2"
                    assert not cycle.done()
            finally:
                release_sources.set()
                await cycle
        assert state.is_rss_seen("feed", "1")
        assert state.is_rss_seen("feed", "2")

    asyncio.run(run())


def test_indirect_messages_sent_individually_in_enabled_chats(tmp_path, monkeypatch):
    config = load_config()
    config.telegram.chats = [
        TelegramChatConfig("@pilot", "Пилот", allow_indirect=True),
        TelegramChatConfig("@normal", "Обычный чат"),
    ]
    now = datetime.now(timezone.utc)
    question = "Как сделать, чтобы заявки из формы сами приходили в Telegram?"
    direct = "Кто может подключить CRM к Telegram для новых заявок?"
    posts = [
        OrderItem("telegram", "Пилот", "pilot:1", question, "https://t.me/pilot/1",
                  published_at=now, telegram_target="pilot", telegram_message_id=1),
        OrderItem("telegram", "Обычный", "normal:1", question, "https://t.me/normal/1",
                  published_at=now, telegram_target="normal", telegram_message_id=1),
        OrderItem("telegram", "Обычный", "normal:2", direct, "https://t.me/normal/2",
                  published_at=now, telegram_target="normal", telegram_message_id=2),
    ]
    _mock_collectors(monkeypatch, telegram=posts)
    llm = AsyncMock(side_effect=[
        Level2Result(True, summary="Заявки в Telegram", used_llm=True, intent="potential_client"),
        Level2Result(True, used_llm=True, intent="direct_order"),
    ])
    monkeypatch.setattr("src.main.check_level2_gemini", llm)
    notifier = SimpleNamespace(
        send_order=AsyncMock(return_value=True), send_lead=AsyncMock(side_effect=[False, True]),
        send_critical_alert=AsyncMock(),
    )
    state = StateStore(tmp_path / "state.json")
    pending = PendingOrders()

    async def run():
        async with httpx.AsyncClient() as client:
            await _run_one_cycle(config, ENV, state, notifier, client, None, True, pending=pending)
            assert list(pending.entries) == ["pilot:1"]
            pending.checkpoint(state, "demo-key")
            state.save()
            restored_state = StateStore(state.path)
            restored_state.load()
            restored = PendingOrders.restore(restored_state, "demo-key")
            await _run_one_cycle(config, ENV, restored_state, notifier, client, None, True, pending=restored)
            assert restored.entries == {}

    asyncio.run(run())
    assert [call.kwargs["intent_hint"] for call in llm.await_args_list] == ["potential_client", "direct_order"]
    assert notifier.send_order.await_args.args[0].item_id == "normal:2"
    assert notifier.send_lead.await_count == 2
    assert question not in state.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("delivery_failed", [False, True])
def test_rss_candidate_survives_feed_rollover_and_restart(tmp_path, monkeypatch, delivery_failed):
    text = "Перенести товары из одного CSV в другой по артикулу"
    item = OrderItem("rss", "Тест", "feed|1", text, published_at=datetime.now(timezone.utc))
    _mock_collectors(monkeypatch, rss=AsyncMock(side_effect=[[item], []]))
    outcomes = [Level2Result(True, summary="Перенос CSV", used_llm=True)]
    if not delivery_failed:
        outcomes.insert(0, Level2Result(False, fallback_reason="http_503"))
    llm = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr("src.main.check_level2_gemini", llm)
    notifier = SimpleNamespace(
        send_order=AsyncMock(side_effect=[False, True] if delivery_failed else [True]),
        send_critical_alert=AsyncMock(),
    )
    state = StateStore(tmp_path / "state.json")

    async def run():
        pending = PendingOrders()
        async with httpx.AsyncClient() as client:
            await _run_one_cycle(load_config(), ENV, state, notifier, client, None, True, pending=pending)
            assert "feed|1" in pending.entries
            pending.checkpoint(state, "demo-key")
            state.save()
            restored_state = StateStore(state.path)
            restored_state.load()
            with pytest.raises(StateError, match="decrypt"):
                PendingOrders.restore(restored_state, "wrong-key")
            restored = PendingOrders.restore(restored_state, "demo-key")
            await _run_one_cycle(load_config(), ENV, restored_state, notifier, client, None, True, pending=restored)
            assert restored.entries == {}
            assert restored_state.is_rss_seen("feed", "1")

    asyncio.run(run())
    assert notifier.send_order.await_count == (2 if delivery_failed else 1)
    assert llm.await_count == len(outcomes)
    assert text not in state.path.read_text(encoding="utf-8")


def test_failed_cycle_causes_shift_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.load_env", lambda: ENV)
    monkeypatch.setattr("src.main._run_one_cycle", AsyncMock(side_effect=AttributeError("missing field")))
    args = SimpleNamespace(
        config="config.json", state=tmp_path / "state.json", shift_minutes=1,
        dry_run=True, no_remote_state=True, tz_offset=3,
    )
    assert asyncio.run(run_monitor(args)) == 1


def test_onliner_requests_public_profile_sections():
    async def run():
        checked = []

        def transport(request):
            if str(request.url.copy_with(query=None)) == ONLINER_URL:
                checked.append(tuple(request.url.params.get_list("sections")))
                return httpx.Response(200, text="<html></html>")
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            await fetch_web_boards_items(StateStore(), client=client)
        assert checked == [ONLINER_SECTIONS]

    asyncio.run(run())
    assert check_level1("Настроить Яндекс и Гугл метрику для сайта", load_config().filters).passed


def test_lead_sends_silently_and_escapes_text():
    async def run():
        def transport(request):
            import json

            payload = json.loads(request.content)
            assert payload["disable_notification"] is True
            assert "&lt;test&gt;" in payload["text"]
            assert payload["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://t.me/example/1"
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            notifier = TelegramNotifier("fake-token", "fake-chat", client=client)
            item = OrderItem("telegram", "Пилот", "pilot:1", "Пример", "https://t.me/example/1")
            assert await notifier.send_lead(item, "<test>")

    asyncio.run(run())
