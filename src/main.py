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

from .config import MAX_ORDER_AGE_HOURS, AppConfig, ConfigError, EnvSettings, OrderItem, TelegramChatConfig, load_config, load_env
from .filters import (
    check_level1,
    check_level2_gemini,
    compute_canonical_hash,
    compute_text_hash,
    extract_budget,
    extract_canonical_order_key,
    has_hiring_intent,
    mentions_crypto_payment,
    normalize_for_dedup,
)
from .freelance_ru_source import fetch_freelance_ru_items
from .notifier import TelegramNotifier
from .pending import PendingOrders
from .reddit_source import fetch_reddit_items
from .rss_source import fetch_rss_items
from .state import GitHubStateSync, StateError, StateStore
from .telegram_source import CriticalTelegramError, TelegramCollector
from .telegram_web_source import fetch_telegram_web_items
from .web_boards_source import fetch_web_boards_items

log = logging.getLogger("freelance_monitor")
LEAD_CHECKS_PER_CYCLE = 15
POLL_INTERVAL_SEC = 30
FULL_TG_RECONCILE_EVERY_N_CYCLES = 10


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
    day_interval_sec: int = POLL_INTERVAL_SEC,
    night_interval_sec: int = POLL_INTERVAL_SEC,
    tz_offset_hours: int = 3,
    night_start_hour: int = 2,
    night_end_hour: int = 9,
) -> int:
    """Return the configured polling interval for the local time of day."""
    local_now = now_utc.astimezone(timezone.utc) + timedelta(hours=tz_offset_hours)
    if night_start_hour <= local_now.hour < night_end_hour:
        morning = local_now.replace(hour=night_end_hour, minute=0, second=0, microsecond=0)
        secs_to_morning = int((morning - local_now).total_seconds())
        return max(1, min(night_interval_sec, secs_to_morning))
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
    pending: PendingOrders | None = None,
    *,
    skip_joined_polling: bool = False,
    state_lock: asyncio.Lock | None = None,
) -> None:
    removed = state.prune(ttl_days=cfg.dedup.ttl_days)
    if removed:
        log.info("Pruned %d expired state entries.", removed)

    batches: asyncio.Queue[tuple[list[OrderItem], dict[str, int]] | Exception | None] = asyncio.Queue()

    def emit(items: list[OrderItem], scans: dict[str, int] | None = None) -> None:
        if items or scans:
            batches.put_nowait((items, scans or {}))

    routed: asyncio.Future[list[TelegramChatConfig]] = asyncio.get_running_loop().create_future()

    async def collect_telegram() -> list[OrderItem]:
        scans: dict[str, int] = {}
        try:
            if tg_collector is not None and env.has_telegram_credentials:
                items = await tg_collector.fetch_items(
                    state,
                    scans,
                    on_batch=emit,
                    on_routed=routed.set_result,
                    skip_joined_polling=skip_joined_polling,
                )
                emit(items, scans)
        except CriticalTelegramError as exc:
            log.error("Critical Telegram error: %s", exc)
            if not routed.done():
                routed.set_result(cfg.telegram.chats)
            await notifier.send_critical_alert("telegram_auth", str(exc), state)
        finally:
            if not routed.done():
                routed.set_result(tg_collector.unjoined_chats if tg_collector else cfg.telegram.chats)
        return []

    async def collect_telegram_web() -> list[OrderItem]:
        web_cfg = replace(cfg.telegram, chats=await routed)
        scans: dict[str, int] = {}
        items = await fetch_telegram_web_items(
            web_cfg, state, client=http_client, scan_ids=scans, on_batch=emit,
        )
        emit(items, scans)
        return []

    async def collect(fetch, *args, **kwargs) -> None:
        try:
            emit(await fetch(*args, **kwargs))
        except Exception as exc:
            batches.put_nowait(exc)
        finally:
            batches.put_nowait(None)

    blocked_chats: set[str] = set()
    decisions: Counter[tuple[str, str]] = Counter()
    sent_count = 0
    duplicates = 0
    rejected = 0
    deferred = 0
    alert_attempted = False
    stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_ORDER_AGE_HOURS)
    if pending is None:
        pending = PendingOrders()
    expired = pending.prune(stale_cutoff)
    collected_ids: set[str] = set()
    live_count = 0
    indirect_chats = {
        c.target.casefold().lstrip("@") for c in cfg.telegram.chats if c.enabled and c.allow_indirect
    }
    lead_checks = 0

    async def process_batch(collected: list[OrderItem], scans: dict[str, int]) -> None:
        nonlocal sent_count, duplicates, rejected, deferred, alert_attempted, lead_checks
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
            rejection_identity = canonical_hash if chat is None and canonical_hash else identity
            rejection_hash = hashlib.sha256(f"l2-rejected:{rejection_identity}:{item.text}".encode()).hexdigest()
            previous_rejection_hash = (
                hashlib.sha256(f"l2-rejected:{identity}:{item.text}".encode()).hexdigest()
                if rejection_identity != identity else rejection_hash
            )
            queued = pending.entries.get(item.item_id)
            if pub is None:
                decisions[item.source_type, "missing_date"] += 1
                deferred += 1
                if chat is not None:
                    blocked_chats.add(chat)
                continue
            if pub < stale_cutoff:
                decisions[item.source_type, "stale"] += 1
                rejected += 1
            elif any(
                key and state.is_hash_seen(key)
                for key in (delivery_hash, text_hash, canonical_hash, rejection_hash, previous_rejection_hash)
            ):
                decisions[item.source_type, "dedup"] += 1
                duplicates += 1
            else:
                l1 = check_level1(
                    item.text, cfg.filters, item.url, telegram=chat is not None, allow_indirect=chat in indirect_chats,
                )
                l1_rejection = None
                if not l1.passed:
                    l1_rejection = l1.reason
                elif chat is not None and cfg.telegram.require_hiring_intent and not (
                    canonical_hash
                    or l1.intent
                    or has_hiring_intent(item.text, specific_task=l1.reason == "task_pattern")
                ):
                    l1_rejection = "no_hiring_intent"
                elif item.item_id.startswith(("reddit:", "github:", "hn:")) and not (
                    item.item_id.startswith("reddit:r/Jobs4Bitcoins|") or mentions_crypto_payment(item.text)
                ):
                    l1_rejection = "no_crypto_payment_hint"
                if l1_rejection:
                    decisions[item.source_type, f"l1_{l1_rejection}"] += 1
                    rejected += 1
                    pending.remove(item.item_id)
                    _mark_rss_item_seen(item, state)
                    if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
                        state.set_telegram_last_id(chat, msg_id)
                    continue

                potential = l1.intent == "potential_client"
                l2 = queued.result if queued and queued.matches(item) else None
                if potential and l2 is None and lead_checks >= LEAD_CHECKS_PER_CYCLE:
                    decisions[item.source_type, "lead_budget_deferred"] += 1
                    deferred += 1
                    if chat is not None:
                        blocked_chats.add(chat)
                    continue
                if l2 is None:
                    lead_checks += int(potential)
                    decisions[item.source_type, f"l2_{l1.intent or 'standard'}_checked"] += 1
                    l2 = await check_level2_gemini(
                        item.text, cfg.llm, env.gemini_api_key, client=http_client, state=state,
                        order_key=extract_canonical_order_key(item.url, text=item.text),
                        intent_hint=l1.intent,
                    )
                    if l2.model:
                        decisions[item.source_type, f"l2_model_{l2.model}"] += 1
                finalized = False
                if l2.used_llm:
                    if not l2.is_order or (l2.intent == "potential_client" and chat not in indirect_chats):
                        state.mark_hash_seen(rejection_hash)
                        decisions[item.source_type, "l2_rejected"] += 1
                        rejected += 1
                        finalized = True
                    elif potential or l2.intent == "potential_client":
                        finalized = await notifier.send_lead(item, l2.summary)
                        if finalized:
                            decisions[item.source_type, "lead_delivered"] += 1
                            state.mark_hash_seen(delivery_hash)
                    elif await notifier.send_order(
                        item, summary=l2.summary,
                        budget=l2.budget if l2.budget and l2.budget.casefold() in item.text.casefold()
                        else extract_budget(item.text),
                        fit_level=l2.fit_level, fit_reason=l2.fit_reason, reply_draft=l2.reply_draft,
                        used_llm=True, llm_enabled=cfg.llm.enabled, tz_offset_hours=tz_offset_hours,
                    ):
                        decisions[item.source_type, "sent"] += 1
                        for digest in (delivery_hash, text_hash, canonical_hash):
                            if digest:
                                state.mark_hash_seen(digest)
                        finalized = True
                    if finalized and state.is_hash_seen(delivery_hash):
                        sent_count += 1
                        if not dry_run:
                            age = (datetime.now(timezone.utc) - pub).total_seconds()
                            log.info("Delivery confirmed: source=%s publication_age_sec=%.1f", item.source_type, age)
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
                    if not l2.used_llm and l2.fallback_reason:
                        decisions[item.source_type, f"l2_failure_{l2.fallback_reason}"] += 1
                    if chat is None or l2.used_llm:
                        if not pending.put(replace(item, published_at=pub), l2 if l2.used_llm else None):
                            decisions[item.source_type, "retry_queue_full"] += 1
                    if chat is not None and msg_id is not None:
                        if chat in scans and chat not in blocked_chats:
                            state.set_telegram_last_id(chat, msg_id - 1)
                        blocked_chats.add(chat)
                    continue

            pending.remove(item.item_id)
            _mark_rss_item_seen(item, state)
            if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
                state.set_telegram_last_id(chat, msg_id)

        for chat, scan_id in scans.items():
            if chat not in blocked_chats:
                state.set_telegram_last_id(chat, scan_id)

    collectors = [
        asyncio.create_task(collect(collect_telegram)),
        asyncio.create_task(collect(collect_telegram_web)),
        asyncio.create_task(collect(fetch_rss_items, cfg.rss_feeds, state, client=http_client, on_batch=emit)),
        asyncio.create_task(collect(fetch_freelance_ru_items, state, client=http_client)),
        asyncio.create_task(collect(fetch_web_boards_items, state, client=http_client,
                                    github_token=env.github_token, on_batch=emit)),
        asyncio.create_task(collect(fetch_reddit_items, state, client=http_client)),
    ]
    completed = 0
    errors: list[Exception] = []
    try:
        while completed < len(collectors):
            batch = await batches.get()
            if batch is None:
                completed += 1
            elif isinstance(batch, Exception):
                errors.append(batch)
            else:
                items, scans = batch
                live_count += len(items)
                collected_ids.update(item.item_id for item in items)
                if state_lock is not None:
                    async with state_lock:
                        await process_batch(items, scans)
                else:
                    await process_batch(items, scans)
    finally:
        for task in collectors:
            task.cancel()
        await asyncio.gather(*collectors, return_exceptions=True)

    retries = [entry.item for key, entry in pending.entries.items() if key not in collected_ids]
    if state_lock is not None:
        async with state_lock:
            await process_batch(retries, {})
    else:
        await process_batch(retries, {})
    if errors:
        raise errors[0]

    log.info(
        "Cycle summary: collected=%d retried=%d expired=%d sent=%d duplicates=%d rejected=%d deferred=%d dry_run=%s",
        live_count, len(retries), expired, sent_count, duplicates, rejected, deferred, dry_run,
    )
    if decisions:
        log.info("Decision counts: %s", " ".join(
            f"{source}.{stage}={count}" for (source, stage), count in sorted(decisions.items())
        ))


async def _process_realtime_event(
    items: list[OrderItem],
    scans: dict[str, int],
    cfg: AppConfig,
    env: EnvSettings,
    state: StateStore,
    notifier: TelegramNotifier,
    http_client: httpx.AsyncClient,
    pending: PendingOrders,
    queue_secret: str | None,
    dry_run: bool,
    tz_offset_hours: int,
) -> int:
    """Process a single realtime Telegram event batch immediately (1-3s latency)."""
    stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_ORDER_AGE_HOURS)
    indirect_chats = {
        c.target.casefold().lstrip("@") for c in cfg.telegram.chats if c.enabled and c.allow_indirect
    }
    sent_count = 0
    blocked_chats: set[str] = set()

    for item in items:
        chat = item.telegram_target
        msg_id = item.telegram_message_id
        pub = item.published_at
        if pub is not None and pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        if pub is None or pub < stale_cutoff:
            if pub is None and chat is not None:
                blocked_chats.add(chat)
            continue

        canonical_hash = compute_canonical_hash(item.url, text=item.text)
        normalized = normalize_for_dedup(item.text)
        text_hash = compute_text_hash(item.text) if not canonical_hash and len(normalized) >= 25 else None
        identity = f"telegram:{chat}:{msg_id}" if chat is not None and msg_id is not None else item.item_id
        delivery_hash = hashlib.sha256(f"delivered:{identity}".encode()).hexdigest()
        rejection_hash = hashlib.sha256(f"l2-rejected:{identity}:{item.text}".encode()).hexdigest()

        if any(
            key and state.is_hash_seen(key)
            for key in (delivery_hash, text_hash, canonical_hash, rejection_hash)
        ):
            if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
                state.set_telegram_last_id(chat, msg_id)
            continue

        l1 = check_level1(
            item.text, cfg.filters, item.url, telegram=chat is not None, allow_indirect=chat in indirect_chats,
        )
        l1_rejected = not l1.passed or (
            chat is not None
            and cfg.telegram.require_hiring_intent
            and not (
                canonical_hash
                or l1.intent
                or has_hiring_intent(item.text, specific_task=l1.reason == "task_pattern")
            )
        )
        if l1_rejected:
            if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
                state.set_telegram_last_id(chat, msg_id)
            continue

        potential = l1.intent == "potential_client"
        l2 = await check_level2_gemini(
            item.text, cfg.llm, env.gemini_api_key, client=http_client, state=state,
            order_key=extract_canonical_order_key(item.url, text=item.text),
            intent_hint=l1.intent,
        )
        finalized = False
        if l2.used_llm:
            if not l2.is_order or (l2.intent == "potential_client" and chat not in indirect_chats):
                state.mark_hash_seen(rejection_hash)
                finalized = True
            elif potential or l2.intent == "potential_client":
                finalized = await notifier.send_lead(item, l2.summary)
                if finalized:
                    state.mark_hash_seen(delivery_hash)
            elif await notifier.send_order(
                item,
                summary=l2.summary,
                budget=l2.budget if l2.budget and l2.budget.casefold() in item.text.casefold()
                else extract_budget(item.text),
                fit_level=l2.fit_level,
                fit_reason=l2.fit_reason,
                reply_draft=l2.reply_draft,
                used_llm=True,
                llm_enabled=cfg.llm.enabled,
                tz_offset_hours=tz_offset_hours,
            ):
                for digest in (delivery_hash, text_hash, canonical_hash):
                    if digest:
                        state.mark_hash_seen(digest)
                finalized = True
            if finalized and state.is_hash_seen(delivery_hash):
                sent_count += 1
                if not dry_run:
                    age = (datetime.now(timezone.utc) - pub).total_seconds()
                    log.info(
                        "Realtime delivery confirmed: source=%s publication_age_sec=%.1f",
                        item.source_type,
                        age,
                    )

        if not finalized:
            pending.put(replace(item, published_at=pub), l2 if l2.used_llm else None)
            if chat is not None and msg_id is not None:
                if chat in scans and chat not in blocked_chats:
                    state.set_telegram_last_id(chat, msg_id - 1)
                blocked_chats.add(chat)
            continue

        pending.remove(item.item_id)
        if chat is not None and msg_id is not None and chat in scans and chat not in blocked_chats:
            state.set_telegram_last_id(chat, msg_id)

    for chat, scan_id in scans.items():
        if chat not in blocked_chats:
            state.set_telegram_last_id(chat, scan_id)

    if not dry_run:
        if queue_secret:
            pending.checkpoint(state, queue_secret)
        state.save()
    return sent_count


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
    continuous = getattr(args, "continuous", False)
    cycle_num = 0
    successful_cycles = 0
    fatal_cycle_error = False

    state_lock = asyncio.Lock()
    realtime_queue: asyncio.Queue[tuple[list[OrderItem], dict[str, int]]] = asyncio.Queue()
    realtime_task: asyncio.Task[None] | None = None

    try:
        # 1. Restore state (fail-closed if GitHub Release restore fails)
        if gh_sync is not None:
            await gh_sync.restore(write_local=not args.dry_run)
        else:
            state.load()
        queue_secret = os.getenv("PENDING_STATE_KEY") or env.bot_token
        pending = PendingOrders.restore(state, queue_secret)

        async def _realtime_worker() -> None:
            while not stop_requested:
                rt_items, rt_scans = await realtime_queue.get()
                try:
                    async with state_lock:
                        await _process_realtime_event(
                            rt_items,
                            rt_scans,
                            cfg,
                            env,
                            state,
                            notifier,
                            http_client,
                            pending,
                            queue_secret,
                            dry_run=args.dry_run,
                            tz_offset_hours=args.tz_offset,
                        )
                except Exception as exc:
                    log.warning("Realtime event processing error (%s).", type(exc).__name__)
                finally:
                    realtime_queue.task_done()

        if (continuous or shift_seconds > 0) and not args.dry_run and tg_collector is not None:
            realtime_task = asyncio.create_task(_realtime_worker())

        while True:
            cycle_num += 1
            if deadline or continuous:
                log.info("=== Shift cycle #%d ===", cycle_num)

            cycle_started = time.monotonic()
            skip_joined = bool(
                realtime_task is not None
                and tg_collector is not None
                and tg_collector.realtime_active
                and cycle_num > 1
                and (cycle_num % FULL_TG_RECONCILE_EVERY_N_CYCLES != 0)
            )
            try:
                async with asyncio.timeout(max(0, deadline - cycle_started) if deadline else None):
                    await _run_one_cycle(
                        cfg, env, state, notifier, http_client, tg_collector,
                        dry_run=args.dry_run, tz_offset_hours=args.tz_offset,
                        pending=pending,
                        skip_joined_polling=skip_joined,
                        state_lock=state_lock if realtime_task is not None else None,
                    )
                    successful_cycles += 1
                    if realtime_task is not None and tg_collector is not None:
                        tg_collector.attach_realtime_listener(
                            lambda rt_items, rt_scans: realtime_queue.put_nowait((rt_items, rt_scans))
                        )
            except TimeoutError:
                log.info("Shift deadline reached; saving completed work.")
            except StateError:
                raise
            except Exception as exc:
                log.error("Unexpected error in cycle #%d (%s).", cycle_num, type(exc).__name__)
                fatal_cycle_error = isinstance(exc, (AttributeError, TypeError, ConfigError))

            if not args.dry_run:
                async with state_lock:
                    if queue_secret:
                        pending.checkpoint(state, queue_secret)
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

            if fatal_cycle_error or not (deadline or continuous) or args.dry_run or stop_requested:
                break

            remaining = deadline - time.monotonic() if deadline else float("inf")
            if remaining <= 1:
                log.info("Shift duration reached; ending shift.")
                break

            pause = compute_sleep_seconds(
                datetime.now(timezone.utc),
                day_interval_sec=args.day_interval,
                night_interval_sec=args.night_interval,
                tz_offset_hours=args.tz_offset,
            )
            sleep_for = min(max(1.0, pause - (time.monotonic() - cycle_started)), remaining)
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

        return int(fatal_cycle_error or successful_cycles == 0)
    except StateError as exc:
        log.error("State error (fail-closed): %s", exc)
        return 1
    finally:
        if realtime_task is not None:
            realtime_task.cancel()
            await asyncio.gather(realtime_task, return_exceptions=True)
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
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument(
        "--continuous", action="store_true",
        help="Работать непрерывно до остановки процесса.",
    )
    duration.add_argument(
        "--shift-minutes",
        type=int,
        default=0,
        help="Длительность смены в минутах (0 = один разовый прогон, 300 = 5-часовая смена 24/7).",
    )
    parser.add_argument(
        "--day-interval",
        type=int,
        default=POLL_INTERVAL_SEC,
        help="Целевой интервал между проверками днём (09:00-02:00), сек. По умолчанию 30.",
    )
    parser.add_argument(
        "--night-interval",
        type=int,
        default=POLL_INTERVAL_SEC,
        help="Целевой интервал между проверками ночью (02:00-09:00), сек. По умолчанию 30.",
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
