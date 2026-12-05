"""Main entrypoint for the freelance order monitor."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import signal
import sys
import time

import httpx

from .config import AppConfig, EnvSettings, OrderItem, TelegramConfig, load_config, load_env
from .filters import (
    check_level1,
    check_level2_gemini,
    compute_canonical_hash,
    compute_text_hash,
    extract_budget,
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
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        logging.getLogger("telethon").setLevel(logging.WARNING)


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

    if tg_collector is not None and env.has_telegram_credentials:
        try:
            tg_items = await tg_collector.fetch_items(state)
            collected.extend(tg_items)
            state.clear_critical_alert("telegram_auth")
            if tg_collector.unjoined_chats:
                web_cfg = TelegramConfig(
                    chats=tg_collector.unjoined_chats,
                    pause_between_chats_sec=cfg.telegram.pause_between_chats_sec,
                    initial_fetch_limit=cfg.telegram.initial_fetch_limit,
                    initial_max_age_hours=cfg.telegram.initial_max_age_hours,
                    max_messages_per_chat=cfg.telegram.max_messages_per_chat,
                )
                tg_web_items = await fetch_telegram_web_items(web_cfg, state, client=http_client)
                collected.extend(tg_web_items)
        except CriticalTelegramError as exc:
            log.error("Critical Telegram error: %s", exc)
            await notifier.send_critical_alert("telegram_auth", str(exc), state)
    else:
        log.info("TG_STRING_SESSION not set; using public t.me/s/ web preview for open channels.")
        tg_web_items = await fetch_telegram_web_items(cfg.telegram, state, client=http_client)
        collected.extend(tg_web_items)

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

    sent_count = 0
    dup_count = 0
    stale_rejected = 0
    l1_rejected = 0
    l2_rejected = 0
    stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=36)

    for item in collected:
        if item.published_at is not None:
            pub = item.published_at
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            if pub < stale_cutoff:
                stale_rejected += 1
                _mark_rss_item_seen(item, state)
                continue

        text_hash = compute_text_hash(item.text)
        canonical_hash = compute_canonical_hash(item.url, text=item.text)
        if state.is_hash_seen(text_hash) or (
            canonical_hash is not None and state.is_hash_seen(canonical_hash)
        ):
            dup_count += 1
            _mark_rss_item_seen(item, state)
            continue

        l1 = check_level1(item.text, cfg.filters)
        if not l1.passed:
            l1_rejected += 1
            _mark_rss_item_seen(item, state)
            continue

        l2 = await check_level2_gemini(
            item.text,
            cfg.llm,
            env.gemini_api_key,
            client=http_client,
        )
        if not l2.is_order:
            l2_rejected += 1
            preview = " ".join(item.text.split())[:90]
            log.info(
                "L2 rejected [%s] (%s): %s",
                item.source_title,
                l2.reason or "no_reason",
                preview,
            )
            _mark_rss_item_seen(item, state)
            continue

        budget = l2.budget or extract_budget(item.text)
        delivered = await notifier.send_order(
            item,
            summary=l2.summary,
            budget=budget,
            fit_level=l2.fit_level,
            fit_reason=l2.fit_reason,
            reply_draft=l2.reply_draft,
            used_llm=l2.used_llm,
            llm_enabled=cfg.llm.enabled,
            tz_offset_hours=tz_offset_hours,
        )
        if delivered:
            sent_count += 1
            state.mark_hash_seen(text_hash)
            if canonical_hash is not None:
                state.mark_hash_seen(canonical_hash)
            _mark_rss_item_seen(item, state)
            if not dry_run:
                await asyncio.sleep(0.35)

    log.info(
        "Run summary: collected=%d sent=%d duplicates=%d stale=%d l1_rejected=%d l2_rejected=%d dry_run=%s",
        len(collected),
        sent_count,
        dup_count,
        stale_rejected,
        l1_rejected,
        l2_rejected,
        dry_run,
    )


async def run_monitor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    env = load_env()

    state = StateStore(args.state)
    gh_sync: GitHubStateSync | None = None
    if not args.no_remote_state and env.has_github_credentials:
        assert env.github_repository is not None
        assert env.github_token is not None
        gh_sync = GitHubStateSync(env.github_repository, env.github_token, state)

    notifier = TelegramNotifier(
        bot_token=env.bot_token,
        target_chat_id=env.target_chat_id,
        max_text_length=cfg.notifier.max_text_length,
        dry_run=args.dry_run,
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
            await gh_sync.restore()
        else:
            state.load()

        while True:
            cycle_num += 1
            if shift_seconds > 0:
                log.info("=== Shift cycle #%d ===", cycle_num)

            try:
                await _run_one_cycle(
                    cfg,
                    env,
                    state,
                    notifier,
                    http_client,
                    tg_collector,
                    dry_run=args.dry_run,
                    tz_offset_hours=args.tz_offset,
                )
            except Exception as exc:
                log.exception("Unexpected error in cycle #%d: %s", cycle_num, exc)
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
                        if shift_seconds <= 0:
                            raise
                        log.warning("Remote state publish deferred: %s", exc)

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
            sleep_for = min(pause, max(1.0, remaining))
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
