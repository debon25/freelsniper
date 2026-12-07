"""Main entrypoint for the freelance order monitor."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
import signal
import sys
import time

import httpx

from .config import AppConfig, EnvSettings, OrderItem, load_config, load_env
from .filters import (
    check_level1,
    check_level2_gemini,
    compute_canonical_hash,
    compute_text_hash,
    extract_budget,
    extract_canonical_order_key,
    has_business_pain_intent,
    has_hiring_intent,
    mentions_crypto_payment,
    normalize_for_dedup,
)
from .freelance_ru_source import fetch_freelance_ru_items
from .notifier import TelegramNotifier
from .reddit_source import fetch_reddit_items
from .rss_source import fetch_rss_items
from .state import GitHubStateSync, StateError, StateStore
from .telegram_source import CriticalTelegramError, TelegramCollector
from .telegram_web_source import fetch_telegram_web_items
from .web_boards_source import fetch_web_boards_items

log = logging.getLogger("freelance_monitor")


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Keep noisy libraries quiet unless verbose
    for library in ("httpx", "httpcore", "telethon"):
        logging.getLogger(library).setLevel(logging.WARNING)


def _mark_rss_item_seen(item: OrderItem, state: StateStore) -> None:
    if item.source_type != "rss":
        return
    if "|" in item.item_id:
        feed_url, entry_id = item.item_id.split("|", 1)
        state.mark_rss_seen(feed_url, entry_id)


def compute_sleep_seconds(
    now_utc: datetime,
    day_interval_sec: int = 180,
    night_interval_sec: int = 3600,
    tz_offset_hours: int = 3,
    night_start_hour: int = 2,
    night_end_hour: int = 9,
) -> int:
    """Return pause until next check: 60 min at night (02:00-09:00 UTC+3), 3 min by day."""
    local_now = now_utc.astimezone(timezone.utc) + timedelta(hours=tz_offset_hours)
    if night_start_hour <= local_now.hour < night_end_hour:
        morning = local_now.replace(hour=night_end_hour, minute=0, second=0, microsecond=0)
        secs_to_morning = int((morning - local_now).total_seconds())
        return max(60, min(night_interval_sec, secs_to_morning))
    return day_interval_sec


async def _run_one_cycle(
    cfg: AppConfig,
    env: EnvSettings,
    state: StateStore,
    notifier: TelegramNotifier,
    http_client: httpx.AsyncClient,
    tg_collector: TelegramCollector | None,
    dry_run: bool,
    tz_offset_hours: int = 3,
) -> None:
    removed = state.prune(ttl_days=cfg.dedup.ttl_days)
    if removed:
        log.info("Pruned %d expired state entries.", removed)

    collected: list[OrderItem] = []
    scans: dict[str, int] = {}
    web_cfg = cfg.telegram

    if tg_collector is not None and env.has_telegram_credentials:
        try:
            collected.extend(await tg_collector.fetch_items(state, scans))
            web_cfg = replace(cfg.telegram, chats=tg_collector.unjoined_chats)
        except CriticalTelegramError as exc:
            scans.clear()
            log.error("Critical Telegram error: %s", exc)
            await notifier.send_critical_alert("telegram_auth", str(exc), state)
    collected.extend(await fetch_telegram_web_items(web_cfg, state, client=http_client, scan_ids=scans))

    rss_items = await fetch_rss_items(cfg.rss_feeds, state, client=http_client)
    collected.extend(rss_items)

    freelance_ru_items = await fetch_freelance_ru_items(state, client=http_client)
    collected.extend(freelance_ru_items)

    web_board_items = await fetch_web_boards_items(
        state,
        client=http_client,
        github_token=env.github_token,
    )
    collected.extend(web_board_items)

    reddit_items = await fetch_reddit_items(state, client=http_client)
    collected.extend(reddit_items)

    log.info("Total collected candidates: %d", len(collected))

    blocked_chats: set[str] = set()
    decisions: Counter[tuple[str, str]] = Counter()
    sent_count = 0
    duplicates = 0
    rejected = 0
    deferred = 0
    alert_attempted = False
    stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=36)

    for item in collected:
        chat = item.telegram_target
        msg_id = item.telegram_message_id
        pub = item.published_at
        if pub is not None and pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)

        canonical_hash = compute_canonical_hash(item.url, text=item.text)
        normalized = normalize_for_dedup(item.text)
        # An explicit order ID takes precedence over reusable descriptions.
        text_hash = compute_text_hash(item.text) if not canonical_hash and len(normalized) >= 25 else None
        identity = f"telegram:{chat}:{msg_id}" if chat is not None and msg_id is not None else item.item_id
        delivery_hash = hashlib.sha256(f"delivered:{identity}".encode()).hexdigest()
        rejection_hash = hashlib.sha256(f"l2-rejected:{identity}:{item.text}".encode()).hexdigest()
        if pub is None:
            decisions[item.source_type, "missing_date"] += 1
            deferred += 1
            if chat is not None:
                blocked_chats.add(chat)
            continue
        if pub < stale_cutoff:
            decisions[item.source_type, "stale"] += 1
            rejected += 1
        elif any(key and state.is_hash_seen(key) for key in (delivery_hash, text_hash, canonical_hash, rejection_hash)):
            decisions[item.source_type, "dedup"] += 1
            duplicates += 1
        else:
            l1 = check_level1(item.text, cfg.filters, item.url)
            l1_rejection = None
            if not l1.passed:
                l1_rejection = l1.reason
            elif chat is not None and cfg.telegram.require_hiring_intent and not (
                canonical_hash
                or has_hiring_intent(item.text, specific_task=l1.reason == "task_pattern")
                or has_business_pain_intent(item.text)
            ):
                l1_rejection = "no_hiring_intent"
            elif item.item_id.startswith(("reddit:", "github:", "hn:")) and not (
                item.item_id.startswith("reddit:r/Jobs4Bitcoins|") or mentions_crypto_payment(item.text)
            ):
                l1_rejection = "no_crypto_payment_hint"
            if l1_rejection:
                decisions[item.source_type, f"l1_{l1_rejection}"] += 1
                rejected += 1
                _mark_rss_item_seen(item, state)
                if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
                    state.set_telegram_last_id(chat, msg_id)
                continue

            l2 = await check_level2_gemini(
                item.text, cfg.llm, env.gemini_api_key, client=http_client, state=state,
                order_key=extract_canonical_order_key(item.url, text=item.text),
            )
            finalized = False
            if l2.used_llm:
                if not l2.is_order:
                    state.mark_hash_seen(rejection_hash)
                    decisions[item.source_type, "l2_rejected"] += 1
                    rejected += 1
                    finalized = True
                elif await notifier.send_order(
                    item, summary=l2.summary,
                    budget=l2.budget if l2.budget and l2.budget.casefold() in item.text.casefold()
                    else extract_budget(item.text),
                    fit_level=l2.fit_level, fit_reason=l2.fit_reason, reply_draft=l2.reply_draft,
                    used_llm=True, llm_enabled=cfg.llm.enabled, tz_offset_hours=tz_offset_hours,
                ):
                    sent_count += 1
                    decisions[item.source_type, "sent"] += 1
                    for digest in (delivery_hash, text_hash, canonical_hash):
                        if digest:
                            state.mark_hash_seen(digest)
                    finalized = True
            elif cfg.llm.enabled and not alert_attempted:
                alert_attempted = True
                await notifier.send_critical_alert(
                    "gemini_unavailable",
                    "Gemini временно недоступен. Непроверенные заявки отложены. "
                    "Бот повторит проверку доступных заявок после восстановления.",
                    state,
                )

            if not finalized:
                decisions[item.source_type, "delivery_deferred" if l2.used_llm else "l2_deferred"] += 1
                deferred += 1
                if chat is not None and msg_id is not None:
                    if chat in scans and chat not in blocked_chats:
                        state.set_telegram_last_id(chat, msg_id - 1)
                    blocked_chats.add(chat)
                continue

        _mark_rss_item_seen(item, state)
        if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
            state.set_telegram_last_id(chat, msg_id)

    for chat, scan_id in scans.items():
        if chat not in blocked_chats:
            state.set_telegram_last_id(chat, scan_id)

    log.info("Cycle summary: collected=%d sent=%d duplicates=%d rejected=%d deferred=%d dry_run=%s",
             len(collected), sent_count, duplicates, rejected, deferred, dry_run)
    if decisions:
        log.info("Decision counts: %s", " ".join(
            f"{source}.{stage}={count}" for (source, stage), count in sorted(decisions.items())
        ))


async def run_monitor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    env = load_env()

    state = StateStore(args.state)
    gh_sync: GitHubStateSync | None = None
    if not args.no_remote_state and env.github_repository and not env.github_token:
        log.error("GITHUB_TOKEN is required to restore the configured remote state.")
        return 1
    if not args.dry_run and not env.has_bot_credentials:
        log.error("BOT_TOKEN and TARGET_CHAT_ID are required for delivery.")
        return 1
    if not args.no_remote_state and env.has_github_credentials:
        assert env.github_repository is not None
        assert env.github_token is not None
        gh_sync = GitHubStateSync(env.github_repository, env.github_token, state)

    notifier = TelegramNotifier(
        bot_token=env.bot_token,
        target_chat_id=env.target_chat_id,
        max_text_length=cfg.notifier.max_text_length,
        dry_run=args.dry_run,
        show_dry_run_cards=os.getenv("GITHUB_ACTIONS") != "true",
    )
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        },
    )
    tg_collector = TelegramCollector(cfg.telegram, env) if env.has_telegram_credentials else None

    stop_requested = False

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        log.info("Received signal %d; finishing shift cleanly.", signum)
        stop_requested = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_stop)
        except (ValueError, OSError):
            pass

    shift_seconds = max(0, int(getattr(args, "shift_minutes", 0) or 0) * 60)
    deadline = time.monotonic() + shift_seconds if shift_seconds > 0 else 0.0
    cycle_num = 0

    try:
        # 1. Restore state (fail-closed if GitHub Release restore fails)
        if gh_sync is not None:
            await gh_sync.restore(write_local=not args.dry_run)
        else:
            state.load()

        while True:
            cycle_num += 1
            if shift_seconds > 0:
                log.info("=== Shift cycle #%d ===", cycle_num)

            cycle_started = time.monotonic()
            try:
                async with asyncio.timeout(max(0, deadline - cycle_started) if deadline else None):
                    await _run_one_cycle(
                        cfg, env, state, notifier, http_client, tg_collector,
                        dry_run=args.dry_run, tz_offset_hours=args.tz_offset,
                    )
            except TimeoutError:
                log.info("Shift deadline reached; saving completed work.")
            except Exception as exc:
                log.error("Unexpected error in cycle #%d (%s).", cycle_num, type(exc).__name__)
                if shift_seconds <= 0:
                    return 1

            if not args.dry_run:
                saved = state.save()
                if saved:
                    log.info("Local state saved (sequence=%d).", state.sequence)
                if gh_sync is not None:
                    try:
                        await gh_sync.publish()
                    except StateError as exc:
                        log.warning("State publish failed; pausing before retry: %s", exc)
                        await asyncio.sleep(10)
                        await gh_sync.publish()

            if shift_seconds <= 0 or args.dry_run or stop_requested:
                break

            remaining = deadline - time.monotonic()
            if remaining <= 30:
                log.info("Shift duration reached; ending shift.")
                break

            pause = compute_sleep_seconds(
                datetime.now(timezone.utc),
                day_interval_sec=args.day_interval,
                night_interval_sec=args.night_interval,
                tz_offset_hours=args.tz_offset,
            )
            sleep_for = min(max(5.0, pause - (time.monotonic() - cycle_started)), remaining)
            log.info("Sleeping %d sec before next cycle...", int(sleep_for))
            slept = 0.0
            while slept < sleep_for and not stop_requested:
                step = min(15.0, sleep_for - slept)
                await asyncio.sleep(step)
                slept += step
            if stop_requested:
                break

        # Final guaranteed publish at end of shift if local state is newer than remote
        if not args.dry_run and shift_seconds > 0:
            state.save()
            if gh_sync is not None:
                await gh_sync.publish()

        return 0
    except StateError as exc:
        log.error("State error (fail-closed): %s", exc)
        return 1
    finally:
        if tg_collector is not None:
            await tg_collector.close()
        await http_client.aclose()
        await notifier.close()
        if gh_sync is not None:
            await gh_sync.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.main",
        description="Личный бот-агрегатор фриланс-заказов (Telegram + RSS).",
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Путь к файлу конфигурации (по умолчанию: config.json).",
    )
    parser.add_argument(
        "--state",
        default="state.json",
        help="Путь к локальному файлу состояния (по умолчанию: state.json).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Тестовый запуск: вывод карточек в консоль без отправки в Telegram и сохранения стейта.",
    )
    parser.add_argument(
        "--no-remote-state",
        action="store_true",
        help="Не синхронизировать состояние с GitHub Release (только локальный state.json).",
    )
    parser.add_argument(
        "--shift-minutes",
        type=int,
        default=0,
        help="Длительность смены в минутах (0 = один разовый прогон, 300 = 5-часовая смена 24/7).",
    )
    parser.add_argument(
        "--day-interval",
        type=int,
        default=180,
        help="Пауза между проверками днём (09:00-02:00), сек (по умолчанию: 180).",
    )
    parser.add_argument(
        "--night-interval",
        type=int,
        default=3600,
        help="Пауза между проверками ночью (02:00-09:00), сек (по умолчанию: 3600).",
    )
    parser.add_argument(
        "--tz-offset",
        type=int,
        default=3,
        help="Смещение часового пояса от UTC для ночного режима (по умолчанию: 3 = Минск/Москва).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Подробное логирование (DEBUG).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    return asyncio.run(run_monitor(args))


if __name__ == "__main__":
    sys.exit(main())
