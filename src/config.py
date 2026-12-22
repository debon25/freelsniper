"""Configuration loader and shared data models."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


MAX_ORDER_AGE_HOURS = 8


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


@dataclass
class OrderItem:
    """Normalized order candidate collected from Telegram or RSS."""

    source_type: str  # "telegram" | "rss"
    source_title: str
    item_id: str
    text: str
    url: str | None = None
    author_username: str | None = None
    published_at: datetime | None = None
    title: str | None = None
    telegram_target: str | None = None
    telegram_message_id: int | None = None


@dataclass
class TelegramChatConfig:
    target: str
    title: str
    enabled: bool = True
    allow_indirect: bool = False


@dataclass
class TelegramConfig:
    chats: list[TelegramChatConfig] = field(default_factory=list)
    pause_between_chats_sec: tuple[float, float] = (1.5, 3.5)
    initial_fetch_limit: int = 15
    initial_max_age_hours: int = MAX_ORDER_AGE_HOURS
    max_messages_per_chat: int = 100
    require_hiring_intent: bool = True


@dataclass
class RssFeedConfig:
    name: str
    url: str
    enabled: bool = True


@dataclass
class FilterConfig:
    min_text_length: int = 30
    include_keywords: list[str] = field(default_factory=list)
    include_regex: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    exclude_regex: list[str] = field(default_factory=list)
    task_patterns: list[str] = field(default_factory=list)
    website_platform_exclude_keywords: list[str] = field(default_factory=list)


@dataclass
class LlmConfig:
    enabled: bool = False
    model: str = "gemini-3.5-flash-lite"
    timeout_sec: float = 15.0
    prompt: str = ""
    fallback_models: list[str] = field(default_factory=list)


@dataclass
class DedupConfig:
    ttl_days: int = 7


@dataclass
class NotifierConfig:
    max_text_length: int = 700


@dataclass
class AppConfig:
    telegram: TelegramConfig
    rss_feeds: list[RssFeedConfig]
    filters: FilterConfig
    llm: LlmConfig
    dedup: DedupConfig
    notifier: NotifierConfig


@dataclass
class EnvSettings:
    tg_api_id: int | None
    tg_api_hash: str | None
    tg_string_session: str | None
    bot_token: str | None
    target_chat_id: str | None
    gemini_api_key: str | None
    github_token: str | None
    github_repository: str | None

    @property
    def has_telegram_credentials(self) -> bool:
        return bool(self.tg_api_id and self.tg_api_hash and self.tg_string_session)

    @property
    def has_bot_credentials(self) -> bool:
        return bool(self.bot_token and self.target_chat_id)

    @property
    def has_github_credentials(self) -> bool:
        return bool(self.github_token and self.github_repository)


def _as_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"Field '{field_name}' must be a list of strings.")
    return value


def _parse_pause(value: Any) -> tuple[float, float]:
    if value is None:
        return (1.5, 3.5)
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(v, (int, float)) for v in value)
    ):
        raise ConfigError("telegram.pause_between_chats_sec must be [min, max].")
    lo, hi = float(value[0]), float(value[1])
    if lo < 0 or hi < lo:
        raise ConfigError("telegram.pause_between_chats_sec must satisfy 0 <= min <= max.")
    return (lo, hi)


def load_config(path: str | Path = "config.json") -> AppConfig:
    """Load and validate config.json according to the project contract."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise ConfigError(f"Config file not found: {cfg_path}")

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {cfg_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Root of config.json must be a JSON object.")

    tg_raw = raw.get("telegram") or {}
    if not isinstance(tg_raw, dict):
        raise ConfigError("'telegram' must be an object.")
    chats_raw = tg_raw.get("chats") or []
    if not isinstance(chats_raw, list):
        raise ConfigError("'telegram.chats' must be a list.")
    chats: list[TelegramChatConfig] = []
    for item in chats_raw:
        if not isinstance(item, dict) or not item.get("target"):
            raise ConfigError("Each entry in telegram.chats must have 'target'.")
        allow_indirect = item.get("allow_indirect", False)
        if type(allow_indirect) is not bool:
            raise ConfigError("telegram.chats allow_indirect must be a boolean.")
        chats.append(
            TelegramChatConfig(
                target=str(item["target"]).strip(),
                title=str(item.get("title") or item["target"]).strip(),
                enabled=bool(item.get("enabled", True)),
                allow_indirect=allow_indirect,
            )
        )

    telegram_cfg = TelegramConfig(
        chats=chats,
        pause_between_chats_sec=_parse_pause(tg_raw.get("pause_between_chats_sec")),
        initial_fetch_limit=max(1, int(tg_raw.get("initial_fetch_limit", 15))),
        initial_max_age_hours=max(1, int(tg_raw.get("initial_max_age_hours", 24))),
        max_messages_per_chat=max(1, int(tg_raw.get("max_messages_per_chat", 100))),
        require_hiring_intent=bool(tg_raw.get("require_hiring_intent", True)),
    )

    rss_raw = raw.get("rss_feeds") or []
    if not isinstance(rss_raw, list):
        raise ConfigError("'rss_feeds' must be a list.")
    rss_feeds: list[RssFeedConfig] = []
    for item in rss_raw:
        if not isinstance(item, dict) or not item.get("url"):
            raise ConfigError("Each entry in rss_feeds must have 'url'.")
        rss_feeds.append(
            RssFeedConfig(
                name=str(item.get("name") or item["url"]).strip(),
                url=str(item["url"]).strip(),
                enabled=bool(item.get("enabled", True)),
            )
        )

    flt_raw = raw.get("filters") or {}
    if not isinstance(flt_raw, dict):
        raise ConfigError("'filters' must be an object.")
    filters_cfg = FilterConfig(
        min_text_length=max(0, int(flt_raw.get("min_text_length", 30))),
        include_keywords=_as_str_list(flt_raw.get("include_keywords"), "filters.include_keywords"),
        include_regex=_as_str_list(flt_raw.get("include_regex"), "filters.include_regex"),
        exclude_keywords=_as_str_list(flt_raw.get("exclude_keywords"), "filters.exclude_keywords"),
        exclude_regex=_as_str_list(flt_raw.get("exclude_regex"), "filters.exclude_regex"),
        task_patterns=_as_str_list(flt_raw.get("task_patterns"), "filters.task_patterns"),
        website_platform_exclude_keywords=_as_str_list(
            flt_raw.get("website_platform_exclude_keywords"), "filters.website_platform_exclude_keywords",
        ),
    )

    llm_raw = raw.get("llm") or {}
    if not isinstance(llm_raw, dict):
        raise ConfigError("'llm' must be an object.")
    llm_cfg = LlmConfig(
        enabled=bool(llm_raw.get("enabled", False)),
        model=str(llm_raw.get("model") or LlmConfig.model).strip(),
        fallback_models=_as_str_list(llm_raw.get("fallback_models"), "llm.fallback_models"),
        timeout_sec=max(1.0, float(llm_raw.get("timeout_sec", 15))),
        prompt=str(llm_raw.get("prompt") or ""),
    )

    dedup_raw = raw.get("dedup") or {}
    if not isinstance(dedup_raw, dict):
        raise ConfigError("'dedup' must be an object.")
    dedup_cfg = DedupConfig(
        ttl_days=max(1, int(dedup_raw.get("ttl_days", 7))),
    )

    not_raw = raw.get("notifier") or {}
    if not isinstance(not_raw, dict):
        raise ConfigError("'notifier' must be an object.")
    notifier_cfg = NotifierConfig(
        max_text_length=max(100, int(not_raw.get("max_text_length", 700))),
    )

    return AppConfig(
        telegram=telegram_cfg,
        rss_feeds=rss_feeds,
        filters=filters_cfg,
        llm=llm_cfg,
        dedup=dedup_cfg,
        notifier=notifier_cfg,
    )


def _clean_env(name: str) -> str | None:
    val = os.getenv(name)
    if val is None:
        return None
    stripped = val.strip()
    return stripped or None


def load_env(dotenv_path: str | Path | None = None) -> EnvSettings:
    """Load environment variables (optionally from .env without overriding existing env)."""
    load_dotenv(dotenv_path=dotenv_path, override=False)

    raw_api_id = _clean_env("TG_API_ID")
    tg_api_id: int | None = None
    if raw_api_id is not None:
        try:
            tg_api_id = int(raw_api_id)
        except ValueError as exc:
            raise ConfigError("TG_API_ID must be an integer.") from exc

    return EnvSettings(
        tg_api_id=tg_api_id,
        tg_api_hash=_clean_env("TG_API_HASH"),
        tg_string_session=_clean_env("TG_STRING_SESSION"),
        bot_token=_clean_env("BOT_TOKEN"),
        target_chat_id=_clean_env("TARGET_CHAT_ID"),
        gemini_api_key=_clean_env("GEMINI_API_KEY"),
        github_token=_clean_env("GITHUB_TOKEN"),
        github_repository=_clean_env("GITHUB_REPOSITORY"),
    )
