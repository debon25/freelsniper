"""Main entrypoint for the freelance order monitor."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import httpx

from .config import OrderItem, load_config, load_env
from .filters import check_level1, check_level2_gemini, compute_text_hash, extract_budget
from .freelance_ru_source import fetch_freelance_ru_items
from .notifier import TelegramNotifier
from .rss_source import fetch_rss_items
from .state import GitHubStateSync, StateError, StateStore
from .telegram_source import CriticalTelegramError, fetch_telegram_items
from .telegram_web_source import fetch_telegram_web_items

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
        headers={"User-Agent": "Mozilla/5.0 (compatible; FreelanceMonitor/1.0)"},
    )

    try:
        # 1. Restore state (fail-closed if GitHub Release restore fails)
        if gh_sync is not None:
            await gh_sync.restore()
        else:
            state.load()

        removed = state.prune(ttl_days=cfg.dedup.ttl_days)
        if removed:
            log.info("Pruned %d expired state entries.", removed)

        # 2. Collect orders from Telegram and RSS
        collected: list[OrderItem] = []

        if env.has_telegram_credentials:
            try:
                tg_items = await fetch_telegram_items(cfg.telegram, env, state)
                collected.extend(tg_items)
                state.clear_critical_alert("telegram_auth")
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

        log.info("Total collected candidates: %d", len(collected))

        # 3. Filter, deduplicate, and notify
        sent_count = 0
        dup_count = 0
        l1_rejected = 0
        l2_rejected = 0

        for item in collected:
            text_hash = compute_text_hash(item.text)
            if state.is_hash_seen(text_hash):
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
            )
            if delivered:
                sent_count += 1
                state.mark_hash_seen(text_hash)
                _mark_rss_item_seen(item, state)
                if not args.dry_run:
                    await asyncio.sleep(0.35)

        log.info(
            "Run summary: collected=%d sent=%d duplicates=%d l1_rejected=%d l2_rejected=%d dry_run=%s",
            len(collected),
            sent_count,
            dup_count,
            l1_rejected,
            l2_rejected,
            args.dry_run,
        )

        # 4. Persist state (skipped in --dry-run)
        if not args.dry_run:
            saved = state.save()
            if saved:
                log.info("Local state saved (sequence=%d).", state.sequence)
            if gh_sync is not None:
                await gh_sync.publish()

        return 0
    except StateError as exc:
        log.error("State error (fail-closed): %s", exc)
        return 1
    finally:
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
