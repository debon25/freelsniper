"""Bounded retry and digest queue backed by the monitor's encrypted snapshot."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import hashlib
import hmac
import json

from cryptography.fernet import Fernet, InvalidToken

from .config import OrderItem
from .filters import Level2Result
from .state import StateError, StateStore

MAX_ENTRIES = 200
MAX_DIGEST_ENTRIES = 80
MAX_ITEM_TEXT_BYTES = 5000
MAX_ROW_BYTES = 7500


def _bounded_utf8(value: str, limit: int) -> str:
    return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


@dataclass
class PendingItem:
    item: OrderItem
    result: Level2Result | None = None
    digest: bool = False
    text_digest: str = ""

    def matches(self, item: OrderItem) -> bool:
        return item is self.item or self.text_digest == hashlib.sha256(item.text[:3000].encode()).hexdigest()


class PendingOrders:
    """Keep accepted leads and unresolved source items until delivery or expiry."""

    def __init__(self) -> None:
        self.entries: dict[str, PendingItem] = {}
        self._changed = False

    @staticmethod
    def _cipher(secret: str) -> Fernet:
        key = hmac.digest(secret.encode(), b"freelsniper/pending-orders/v1", "sha256")
        return Fernet(urlsafe_b64encode(key))

    @classmethod
    def restore(cls, state: StateStore, secret: str | None) -> PendingOrders:
        queue = cls()
        if not state.pending_blob:
            return queue
        if not secret:
            raise StateError("A secret is required to restore the pending queue.")
        try:
            rows = json.loads(cls._cipher(secret).decrypt(state.pending_blob.encode("ascii")))
            if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
                raise ValueError("Invalid pending queue length")
            for row in rows:
                item_fields = row["item"]
                item_fields["published_at"] = datetime.fromisoformat(item_fields["published_at"])
                item = OrderItem(**item_fields)
                queue.entries[item.item_id] = PendingItem(
                    item=item,
                    result=Level2Result(**row["result"]) if row["result"] else None,
                    digest=row["digest"],
                    text_digest=row.get("text_digest", ""),
                )
        except (InvalidToken, KeyError, TypeError, ValueError, UnicodeError) as exc:
            raise StateError("Cannot decrypt or read the pending queue.") from exc
        return queue

    def checkpoint(self, state: StateStore, secret: str) -> None:
        if not self._changed:
            return
        rows = [asdict(entry) for entry in self.entries.values()]
        data = json.dumps(rows, default=datetime.isoformat, ensure_ascii=False).encode("utf-8")
        token = self._cipher(secret).encrypt(data).decode("ascii") if rows else ""
        state.set_pending_blob(token)
        self._changed = False

    def prune(self, cutoff: datetime) -> int:
        expired = [
            key for key, entry in self.entries.items()
            if entry.item.published_at is None or entry.item.published_at < cutoff
        ]
        for key in expired:
            self.remove(key)
        return len(expired)

    def put(self, item: OrderItem, result: Level2Result | None = None, *, digest: bool = False) -> bool:
        key = item.item_id
        if len(key.encode()) > 600 or (key not in self.entries and len(self.entries) >= MAX_ENTRIES):
            return False
        if digest and not (key in self.entries and self.entries[key].digest):
            if sum(entry.digest for entry in self.entries.values()) >= MAX_DIGEST_ENTRIES:
                return False
        bounded = replace(
            item, text=_bounded_utf8(item.text[:3000], MAX_ITEM_TEXT_BYTES),
            source_title=item.source_title[:120], url=item.url if item.url and len(item.url.encode()) <= 1800 else None,
            author_username=None, title=None,
        )
        if result is not None:
            result = replace(
                result, summary=(result.summary or "")[:240] or None, budget=(result.budget or "")[:80] or None,
                fit_reason=(result.fit_reason or "")[:120] or None,
                reply_draft=(result.reply_draft or "")[:260] or None, reason=None,
            )
        entry = PendingItem(bounded, result, digest, hashlib.sha256(item.text[:3000].encode()).hexdigest())
        if len(json.dumps(asdict(entry), default=datetime.isoformat, ensure_ascii=False).encode("utf-8")) > MAX_ROW_BYTES:
            return False
        if entry != self.entries.get(key):
            self.entries[key] = entry
            self._changed = True
        return True

    def remove(self, item_id: str) -> None:
        if self.entries.pop(item_id, None) is not None:
            self._changed = True
