"""Local JSON state persistence with fail-closed GitHub Release sync."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

import httpx

log = logging.getLogger(__name__)

MAX_STATE_BYTES = 5 * 1024 * 1024  # 5 MiB safety cap
STATE_VERSION = 1
ALERT_COOLDOWN_SEC = 24 * 3600


class StateError(RuntimeError):
    """Raised when state cannot be safely restored or published."""


class StateStore:
    """Stores cursors, deduplication hashes, and alert cooldowns without PII or message texts."""

    def __init__(self, path: str | Path = "state.json") -> None:
        self.path = Path(path)
        self.version: int = STATE_VERSION
        self.sequence: int = 0
        self.telegram_last_ids: dict[str, int] = {}
        self.rss_seen: dict[str, float] = {}
        self.seen_hashes: dict[str, float] = {}
        self.last_critical_alert: dict[str, Any] | None = None
        self._dirty: bool = False

    def reset_empty(self) -> None:
        self.version = STATE_VERSION
        self.sequence = 0
        self.telegram_last_ids = {}
        self.rss_seen = {}
        self.seen_hashes = {}
        self.last_critical_alert = None
        self._dirty = False

    @staticmethod
    def decode(data: bytes) -> dict[str, Any]:
        """Decode and validate state JSON bytes. Raises StateError on corruption."""
        if len(data) > MAX_STATE_BYTES:
            raise StateError("State payload exceeds maximum allowed size.")
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateError(f"Corrupted state JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise StateError("State JSON root must be an object.")

        seq = payload.get("sequence", 0)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise StateError("State 'sequence' must be a non-negative integer.")

        for dict_field in ("telegram_last_ids", "rss_seen", "seen_hashes"):
            val = payload.get(dict_field, {})
            if not isinstance(val, dict):
                raise StateError(f"State '{dict_field}' must be an object.")

        return payload

    def apply_payload(self, payload: dict[str, Any]) -> None:
        self.version = int(payload.get("version", STATE_VERSION))
        self.sequence = int(payload.get("sequence", 0))
        self.telegram_last_ids = {
            str(k): int(v) for k, v in (payload.get("telegram_last_ids") or {}).items()
        }
        self.rss_seen = {
            str(k): float(v) for k, v in (payload.get("rss_seen") or {}).items()
        }
        self.seen_hashes = {
            str(k): float(v) for k, v in (payload.get("seen_hashes") or {}).items()
        }
        alert = payload.get("last_critical_alert")
        self.last_critical_alert = alert if isinstance(alert, dict) else None
        self._dirty = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sequence": self.sequence,
            "telegram_last_ids": self.telegram_last_ids,
            "rss_seen": self.rss_seen,
            "seen_hashes": self.seen_hashes,
            "last_critical_alert": self.last_critical_alert,
        }

    def load(self) -> None:
        """Load state from local file if it exists; otherwise keep empty state."""
        if not self.path.exists():
            self.reset_empty()
            return
        data = self.path.read_bytes()
        payload = self.decode(data)
        self.apply_payload(payload)

    def write_bytes(self, data: bytes) -> None:
        """Atomically write raw bytes to the state file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
        tmp_path.write_bytes(data)
        os.replace(tmp_path, self.path)

    def save(self) -> bool:
        """Persist state to disk atomically if changed (or if file does not exist yet)."""
        if not self._dirty and self.path.exists():
            return False
        self.sequence += 1
        data = json.dumps(self.to_payload(), ensure_ascii=False, sort_keys=True, indent=2).encode(
            "utf-8"
        )
        self.write_bytes(data)
        self._dirty = False
        return True

    # --- Cursors & deduplication ---

    @staticmethod
    def _norm_chat_key(target: str) -> str:
        return target.strip().lower()

    def get_telegram_last_id(self, target: str) -> int | None:
        return self.telegram_last_ids.get(self._norm_chat_key(target))

    def set_telegram_last_id(self, target: str, message_id: int) -> None:
        key = self._norm_chat_key(target)
        prev = self.telegram_last_ids.get(key)
        if prev is None or message_id > prev:
            self.telegram_last_ids[key] = int(message_id)
            self._dirty = True

    @staticmethod
    def _rss_key(feed_url: str, entry_id: str) -> str:
        return f"{feed_url.strip()}|{entry_id.strip()}"

    def is_rss_seen(self, feed_url: str, entry_id: str) -> bool:
        return self._rss_key(feed_url, entry_id) in self.rss_seen

    def mark_rss_seen(self, feed_url: str, entry_id: str, now: float | None = None) -> None:
        key = self._rss_key(feed_url, entry_id)
        if key not in self.rss_seen:
            self.rss_seen[key] = float(now if now is not None else time.time())
            self._dirty = True

    def is_hash_seen(self, text_hash: str) -> bool:
        return text_hash in self.seen_hashes

    def mark_hash_seen(self, text_hash: str, now: float | None = None) -> None:
        if text_hash not in self.seen_hashes:
            self.seen_hashes[text_hash] = float(now if now is not None else time.time())
            self._dirty = True

    def prune(self, ttl_days: int = 7, now: float | None = None) -> int:
        """Remove expired dedup hashes (older than ttl_days) and stale RSS entries."""
        ts_now = float(now if now is not None else time.time())
        hash_cutoff = ts_now - max(1, ttl_days) * 86400
        rss_cutoff = ts_now - max(ttl_days, 30) * 86400

        removed = 0
        expired_hashes = [h for h, ts in self.seen_hashes.items() if ts < hash_cutoff]
        for h in expired_hashes:
            del self.seen_hashes[h]
            removed += 1

        expired_rss = [k for k, ts in self.rss_seen.items() if ts < rss_cutoff]
        for k in expired_rss:
            del self.rss_seen[k]
            removed += 1

        if removed:
            self._dirty = True
        return removed

    # --- Critical alert deduplication ---

    def should_send_critical_alert(
        self,
        alert_key: str,
        cooldown_sec: float = ALERT_COOLDOWN_SEC,
        now: float | None = None,
    ) -> bool:
        if not self.last_critical_alert:
            return True
        ts_now = float(now if now is not None else time.time())
        prev_key = self.last_critical_alert.get("key")
        prev_ts = float(self.last_critical_alert.get("timestamp", 0.0))
        if prev_key != alert_key:
            return True
        return (ts_now - prev_ts) >= cooldown_sec

    def record_critical_alert(self, alert_key: str, now: float | None = None) -> None:
        ts_now = float(now if now is not None else time.time())
        self.last_critical_alert = {"key": alert_key, "timestamp": ts_now}
        self._dirty = True

    def clear_critical_alert(self, alert_key: str | None = None) -> None:
        if not self.last_critical_alert:
            return
        if alert_key is None or self.last_critical_alert.get("key") == alert_key:
            self.last_critical_alert = None
            self._dirty = True


class GitHubStateSync:
    """Syncs StateStore with a GitHub Release ('monitor-state'), keeping 2 previous snapshots."""

    TAG = "monitor-state"
    ASSET_RE = re.compile(r"^state-\d{20}-[a-f0-9]{12}\.json$")

    def __init__(
        self,
        repo: str,
        token: str,
        store: StateStore,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or "") or not token:
            raise StateError("Valid GITHUB_REPOSITORY and GITHUB_TOKEN are required.")
        self.repo = repo
        self.token = token
        self.store = store
        self._client = client
        self._owns_client = client is None
        self.last_digest: bytes | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(25.0),
                follow_redirects=True,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "freelance-monitor-state",
                },
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _get_release(self, create: bool = False) -> dict[str, Any] | None:
        client = await self._http()
        url = f"https://api.github.com/repos/{self.repo}/releases/tags/{self.TAG}"
        try:
            resp = await client.get(url)
        except httpx.HTTPError as exc:
            raise StateError(f"GitHub state metadata network error: {exc}") from exc

        if resp.status_code == 200:
            return resp.json()
        if resp.status_code != 404:
            raise StateError(f"GitHub state metadata failed: HTTP {resp.status_code}")

        if not create:
            return None

        create_url = f"https://api.github.com/repos/{self.repo}/releases"
        try:
            resp = await client.post(
                create_url,
                json={
                    "tag_name": self.TAG,
                    "name": "Monitor state snapshots",
                    "prerelease": True,
                    "body": "Automated state snapshots (cursors and SHA-256 hashes only; no message texts or PII).",
                },
            )
        except httpx.HTTPError as exc:
            raise StateError(f"GitHub state release creation network error: {exc}") from exc

        if resp.status_code != 201:
            raise StateError(f"GitHub state initialization failed: HTTP {resp.status_code}")
        return resp.json()

    @classmethod
    def _sorted_assets(cls, release: dict[str, Any] | None) -> list[dict[str, Any]]:
        assets = (release or {}).get("assets") or []
        matching = [a for a in assets if cls.ASSET_RE.fullmatch(str(a.get("name", "")))]
        return sorted(matching, key=lambda a: a["name"], reverse=True)

    async def restore(self) -> None:
        """Restore state from GitHub Release. Fail-closed on network/HTTP/parse errors."""
        release = await self._get_release(create=False)
        assets = self._sorted_assets(release)
        if not assets:
            log.info("No remote state snapshot found (cold start).")
            if self.store.path.exists():
                self.store.load()
            else:
                self.store.reset_empty()
            return

        latest = assets[0]
        if int(latest.get("size", 0)) > MAX_STATE_BYTES:
            raise StateError("Remote snapshot too large; overwrite stopped.")

        client = await self._http()
        asset_url = f"https://api.github.com/repos/{self.repo}/releases/assets/{latest['id']}"
        try:
            resp = await client.get(
                asset_url,
                headers={"Accept": "application/octet-stream"},
            )
        except httpx.HTTPError as exc:
            raise StateError(f"GitHub state download network error: {exc}") from exc

        if resp.status_code != 200:
            raise StateError(f"GitHub state download failed: HTTP {resp.status_code}")

        data = resp.content
        if len(data) > MAX_STATE_BYTES:
            raise StateError("Downloaded snapshot exceeds maximum size limit.")

        # Fail-closed validation: corrupted remote JSON raises StateError
        remote = self.store.decode(data)

        if self.store.path.exists():
            local = self.store.decode(self.store.path.read_bytes())
            if local["sequence"] > remote["sequence"]:
                self.store.load()
                return

        self.store.write_bytes(data)
        self.store.load()
        self.last_digest = hashlib.sha256(data).digest()
        log.info("Remote state restored: sequence=%d bytes=%d", remote["sequence"], len(data))

    async def publish(self) -> None:
        """Upload state snapshot to GitHub Release, verify size/digest, and keep 2 backups."""
        if not self.store.path.exists():
            return
        data = self.store.path.read_bytes()
        payload = self.store.decode(data)
        digest = hashlib.sha256(data).digest()
        if digest == self.last_digest:
            log.info("State unchanged; skipping remote upload.")
            return

        release = await self._get_release(create=True)
        assert release is not None
        assets = self._sorted_assets(release)
        if assets:
            highest = int(assets[0]["name"].split("-")[1])
            if highest > payload["sequence"]:
                raise StateError("Remote state is newer than local; overwrite stopped.")

        asset_name = f"state-{payload['sequence']:020d}-{uuid.uuid4().hex[:12]}.json"
        upload_url = f"https://uploads.github.com/repos/{self.repo}/releases/{release['id']}/assets"
        client = await self._http()
        try:
            resp = await client.post(
                upload_url,
                params={"name": asset_name},
                content=data,
                headers={"Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise StateError(f"GitHub state upload network error: {exc}") from exc

        if resp.status_code != 201:
            raise StateError(f"GitHub state upload failed: HTTP {resp.status_code}")

        asset = resp.json()
        if asset.get("size") != len(data):
            raise StateError("Snapshot upload size mismatch; previous state retained.")
        reported_digest = asset.get("digest")
        expected_digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if reported_digest and reported_digest != expected_digest:
            raise StateError("Snapshot digest mismatch; previous state retained.")

        self.last_digest = digest
        log.info("Remote state uploaded: sequence=%d bytes=%d", payload["sequence"], len(data))

        # Keep the newly uploaded snapshot + 2 previous snapshots
        for old in assets[2:]:
            try:
                del_resp = await client.delete(
                    f"https://api.github.com/repos/{self.repo}/releases/assets/{old['id']}"
                )
                if del_resp.status_code != 204:
                    log.warning("Old snapshot cleanup failed: HTTP %d", del_resp.status_code)
            except httpx.HTTPError:
                log.warning("Old snapshot cleanup network error.")
