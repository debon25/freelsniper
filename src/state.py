"""Local JSON state persistence with fail-closed GitHub Release sync."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

import httpx

log = logging.getLogger(__name__)

MAX_STATE_BYTES = 5 * 1024 * 1024  # 5 MiB safety cap
MAX_PENDING_BYTES = 2 * 1024 * 1024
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
        self.alert_times: dict[str, float] = {}
        self.backoffs: dict[str, float] = {}
        self.pending_blob = ""
        self._dirty: bool = False

    def reset_empty(self) -> None:
        self.version = STATE_VERSION
        self.sequence = 0
        self.telegram_last_ids = {}
        self.rss_seen = {}
        self.seen_hashes = {}
        self.alert_times = {}
        self.backoffs = {}
        self.pending_blob = ""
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

        version = payload.get("version", STATE_VERSION)
        if type(version) is not int or version != STATE_VERSION:
            raise StateError("Unsupported state version.")

        for key in ("telegram_last_ids", "rss_seen", "seen_hashes", "alert_times", "backoffs"):
            values = payload.get(key, {})
            if not isinstance(values, dict):
                raise StateError(f"State '{key}' must be an object.")
            for value in values.values():
                if key == "telegram_last_ids":
                    valid = type(value) is int and value >= 0
                else:
                    valid = type(value) in (float, int) and 0 <= value <= 1e15 and math.isfinite(value)
                if not valid:
                    raise StateError(f"Invalid value in state '{key}'.")

        legacy = payload.get("last_critical_alert")
        if legacy is not None and (
            not isinstance(legacy, dict)
            or not isinstance(legacy.get("key"), str)
            or type(legacy.get("timestamp")) not in (float, int)
            or not 0 <= legacy["timestamp"] <= 1e15
        ):
            raise StateError("Invalid legacy alert cooldown.")

        pending = payload.get("pending_blob", "")
        if not isinstance(pending, str) or len(pending) > MAX_PENDING_BYTES:
            raise StateError("Invalid encrypted pending orders.")

        return payload

    def apply_payload(self, payload: dict[str, Any]) -> None:
        self.version = payload.get("version", STATE_VERSION)
        self.sequence = payload.get("sequence", 0)
        self.telegram_last_ids = {}
        for target, cursor in payload.get("telegram_last_ids", {}).items():
            key = self._norm_chat_key(target)
            self.telegram_last_ids[key] = max(cursor, self.telegram_last_ids.get(key, 0))
        self.rss_seen = {}
        for key, timestamp in payload.get("rss_seen", {}).items():
            feed, sep, entry = key.partition("|")
            migrated = key
            if sep and not re.fullmatch(r"sha256:[0-9a-f]{64}", entry):
                migrated = self._rss_key(feed, entry)
            self.rss_seen[migrated] = max(timestamp, self.rss_seen.get(migrated, 0))
        self.seen_hashes = dict(payload.get("seen_hashes", {}))
        self.alert_times = dict(payload.get("alert_times", {}))
        self.backoffs = dict(payload.get("backoffs", {}))
        self.pending_blob = payload.get("pending_blob", "")
        legacy = payload.get("last_critical_alert")
        if legacy:
            self.alert_times.setdefault(legacy["key"], legacy["timestamp"])
        self._dirty = self.rss_seen != payload.get("rss_seen", {})

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "version": self.version,
            "sequence": self.sequence,
            "telegram_last_ids": self.telegram_last_ids,
            "rss_seen": self.rss_seen,
            "seen_hashes": self.seen_hashes,
            "alert_times": self.alert_times,
            "backoffs": self.backoffs,
        }
        if self.pending_blob:
            payload["pending_blob"] = self.pending_blob
        return payload

    def set_pending_blob(self, blob: str) -> None:
        if blob != self.pending_blob:
            self.pending_blob = blob
            self._dirty = True

    def load(self) -> None:
        """Load state from local file if it exists; otherwise keep empty state."""
        if not self.path.exists():
            self.reset_empty()
            return
        with self.path.open("rb") as file:
            payload = self.decode(file.read(MAX_STATE_BYTES + 1))
        self.apply_payload(payload)

    def write_bytes(self, data: bytes) -> None:
        """Atomically write raw bytes to the state file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            with tmp_path.open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, self.path)
        except OSError as exc:
            raise StateError("Could not write local state atomically.") from exc
        finally:
            tmp_path.unlink(missing_ok=True)

    def save(self) -> bool:
        """Persist state to disk atomically if changed (or if file does not exist yet)."""
        if not self._dirty and self.path.exists():
            return False
        next_sequence = self.sequence + 1
        payload = self.to_payload() | {"sequence": next_sequence}
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")
        self.decode(data)
        self.write_bytes(data)
        self.sequence = next_sequence
        self._dirty = False
        return True

    # --- Cursors & deduplication ---

    @staticmethod
    def _norm_chat_key(target: str) -> str:
        return target.strip().lower().removeprefix("@")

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
        digest = hashlib.sha256(entry_id.strip().encode("utf-8")).hexdigest()
        return f"{feed_url.strip()}|sha256:{digest}"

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

        for records, cutoff in ((self.backoffs, ts_now), (self.alert_times, ts_now - 86400)):
            for key in [key for key, ts in records.items() if ts < cutoff]:
                del records[key]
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
        ts_now = time.time() if now is None else now
        previous = self.alert_times.get(alert_key)
        return previous is None or ts_now - previous >= cooldown_sec

    def record_critical_alert(self, alert_key: str, now: float | None = None) -> None:
        self.alert_times[alert_key] = time.time() if now is None else now
        self._dirty = True

    def clear_critical_alert(self, alert_key: str | None = None) -> None:
        if alert_key is None:
            self._dirty |= bool(self.alert_times)
            self.alert_times.clear()
        elif self.alert_times.pop(alert_key, None) is not None:
            self._dirty = True

    def backoff_until(self, key: str) -> float:
        return self.backoffs.get(key, 0.0)

    def set_backoff(self, key: str, until: float) -> None:
        if until > self.backoff_until(key):
            self.backoffs[key] = until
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
        matching = [
            asset for asset in assets
            if asset.get("state", "uploaded") == "uploaded"
            and cls.ASSET_RE.fullmatch(str(asset.get("name", "")))
        ]
        return sorted(matching, key=lambda a: a["name"], reverse=True)

    async def restore(self, write_local: bool = True) -> None:
        """Restore state from GitHub Release. Fail-closed on network/HTTP/parse errors."""
        release = await self._get_release(create=False)
        assets = self._sorted_assets(release)
        if not assets:
            if release is not None and not self.store.path.exists():
                raise StateError("The state release exists without a completed snapshot.")
            log.info("No remote state snapshot found (cold start).")
            if self.store.path.exists():
                self.store.load()
            else:
                self.store.reset_empty()
            return

        latest = assets[0]
        if len(assets) > 1 and latest["name"].split("-")[1] == assets[1]["name"].split("-")[1]:
            raise StateError("Conflicting remote snapshots have the same sequence.")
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

        digest = hashlib.sha256(data)
        if remote.get("sequence", 0) != int(latest["name"].split("-")[1]):
            raise StateError("Remote snapshot sequence mismatch.")
        if latest.get("digest") and latest["digest"] != f"sha256:{digest.hexdigest()}":
            raise StateError("Remote snapshot digest mismatch.")
        if self.store.path.exists():
            with self.store.path.open("rb") as file:
                local_data = file.read(MAX_STATE_BYTES + 1)
            local = self.store.decode(local_data)
            if local.get("sequence", 0) > remote["sequence"]:
                self.store.apply_payload(local)
                return
            if local.get("sequence", 0) == remote["sequence"] and local_data != data:
                raise StateError("Local and remote snapshots differ at the same sequence.")
        if write_local:
            self.store.write_bytes(data)
        self.store.apply_payload(remote)
        self.last_digest = digest.digest()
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
            if highest == payload["sequence"]:
                expected_digest = "sha256:" + digest.hex()
                has_conflict = len(assets) > 1 and int(assets[1]["name"].split("-")[1]) == highest
                if not has_conflict and assets[0].get("digest") == expected_digest:
                    self.last_digest = digest
                    return
                raise StateError("Another remote snapshot has the same state sequence.")

        # One asset name per sequence makes a concurrent upload collide on GitHub.
        asset_name = f"state-{payload['sequence']:020d}-000000000000.json"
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
        reported_digest = asset.get("digest")
        expected_digest = "sha256:" + digest.hex()
        if asset.get("size") != len(data) or (reported_digest and reported_digest != expected_digest):
            if asset.get("id"):
                try:
                    removed = await client.delete(
                        f"https://api.github.com/repos/{self.repo}/releases/assets/{asset['id']}"
                    )
                    if removed.status_code != 204:
                        log.error("Invalid snapshot cleanup failed: HTTP %d.", removed.status_code)
                except httpx.HTTPError:
                    log.error("Invalid snapshot cleanup network error.")
            raise StateError("Uploaded snapshot failed integrity validation.")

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
