"""Channel-independent notification claims, bounded critical retries, and evidence transitions."""

import re
import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ..config import OPT_IN, SYMBOLS
from ..terminal_store import TerminalStore


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    OPPORTUNITY = "OPPORTUNITY"
    INFO = "INFO"


_CODES = {
    "GUARDIAN_MISSING_STOP",
    "LIQUIDATION_BUFFER",
    "KILL_SWITCH",
    "DAILY_LOSS_LIMIT",
    "RECONCILE_REQUIRED",
    "OPPORTUNITY",
    "FILL",
    "EXPIRY",
    "MANUAL_REVIEW",
    "DISARM",
}
_CODE_CHANNEL = {
    "GUARDIAN_MISSING_STOP": Severity.CRITICAL,
    "LIQUIDATION_BUFFER": Severity.CRITICAL,
    "KILL_SWITCH": Severity.CRITICAL,
    "DAILY_LOSS_LIMIT": Severity.CRITICAL,
    "RECONCILE_REQUIRED": Severity.CRITICAL,
    "OPPORTUNITY": Severity.OPPORTUNITY,
    "FILL": Severity.INFO,
    "EXPIRY": Severity.INFO,
    "MANUAL_REVIEW": Severity.INFO,
    "DISARM": Severity.INFO,
}
_OPAQUE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_EPISODE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}USDT")
# Only block actual secret key shapes or raw filesystem path traversal — never normal trading words.
_REAL_SECRET_OR_PATH = re.compile(r"(?i)(sk-[A-Za-z0-9_-]{8,}|/|\\|\.\.)")


def opaque(value):
    if (
        not isinstance(value, str)
        or not _OPAQUE.fullmatch(value)
        or _REAL_SECRET_OR_PATH.search(value)
    ):
        raise ValueError("UNSAFE_PUSH_REFERENCE")
    return value


def safe_episode_id(value):
    if (
        not isinstance(value, str)
        or not _EPISODE_ID.fullmatch(value)
        or _REAL_SECRET_OR_PATH.search(value)
    ):
        raise ValueError("UNSAFE_PUSH_EPISODE")
    return value


@dataclass(frozen=True, slots=True)
class Notification:
    severity: Severity
    dedupe_key: str
    revision: int
    expiry_ms: int
    code: str
    episode_id: str | None = None
    symbol: str | None = None
    direction: str | None = None

    def __post_init__(self):
        opaque(self.dedupe_key)
        if self.code not in _CODES or _CODE_CHANNEL[self.code] != self.severity:
            raise ValueError("INVALID_PUSH_CODE")
        if (
            type(self.revision) is not int
            or self.revision < 1
            or type(self.expiry_ms) is not int
            or self.expiry_ms <= 0
        ):
            raise ValueError("INVALID_NOTIFICATION_REVISION_OR_EXPIRY")
        if self.episode_id is not None:
            safe_episode_id(self.episode_id)
        if self.symbol is not None and (
            self.symbol not in SYMBOLS + OPT_IN or not _SYMBOL.fullmatch(self.symbol)
        ):
            raise ValueError("INVALID_PUSH_SYMBOL")
        if self.direction not in (None, "LONG", "SHORT"):
            raise ValueError("INVALID_PUSH_DIRECTION")
        if self.severity == Severity.OPPORTUNITY and None in (
            self.episode_id,
            self.symbol,
            self.direction,
        ):
            raise ValueError("INCOMPLETE_OPPORTUNITY")

    def body(self):
        # Structured finite-grammar push payload — includes opaque dedupe_key & revision for
        # authentic Android DEVICE_RECEIPT correlation; never includes secrets, balances, or host paths.
        items = [self.severity, self.code, f"key={self.dedupe_key}", f"rev={self.revision}"]
        if self.episode_id is not None:
            items.append(f"episode={self.episode_id}")
        if self.symbol is not None:
            items.append(f"symbol={self.symbol}")
        if self.direction is not None:
            items.append(f"direction={self.direction}")
        if self.episode_id is not None:
            items.append(f"expires_ms={self.expiry_ms}")
        return " ".join(items)


class PushAdapter(Protocol):
    def send(self, notification: Notification) -> str | None: ...


class OfflineNoopPushAdapter:
    """Offline-safe default push adapter when no ntfy transport is configured."""

    def send(self, notification: Notification) -> str | None:
        del notification
        return None


class PushNotifier:
    def __init__(
        self,
        store: TerminalStore,
        adapter: PushAdapter,
        now,
        *,
        max_critical_attempts: int = 3,
    ):
        self.store, self.adapter, self.now = store, adapter, now
        self.max_critical_attempts = max_critical_attempts
        self._lock = threading.Lock()

    def notify(self, notification):
        with self._lock:
            now_ms = self.now()
            claim = self.store.claim_notification(
                notification.dedupe_key,
                notification.revision,
                notification.expiry_ms,
                notification.severity,
                now_ms,
                max_critical_attempts=self.max_critical_attempts,
            )
            if claim != "ATTEMPTED":
                return claim
            try:
                evidence_id = self.adapter.send(notification)
            except (OSError, ValueError):
                evidence_id = None
            if evidence_id is None:
                return "ATTEMPTED"
            self.store.record(
                notification.dedupe_key,
                notification.revision,
                "PROVIDER_ACK",
                self.now(),
                opaque(evidence_id),
            )
            return "PROVIDER_ACK"

    def notify_many(self, notifications):
        highest = {}
        for notification in notifications:
            prior = highest.get(notification.dedupe_key)
            if prior is None or notification.revision > prior.revision:
                highest[notification.dedupe_key] = notification
            elif notification.revision == prior.revision and notification != prior:
                raise ValueError("CONFLICTING_NOTIFICATION_REVISION")
        results = {}
        priority = {Severity.CRITICAL: 0, Severity.OPPORTUNITY: 1, Severity.INFO: 2}
        for notification in sorted(highest.values(), key=lambda n: priority[n.severity]):
            results[notification.dedupe_key] = self.notify(notification)
        return results

    def receipt(self, key, revision, state, evidence_id):
        if state not in ("DEVICE_RECEIPT", "HUMAN_ACTION"):
            raise ValueError("INVALID_EXTERNAL_RECEIPT")
        if type(revision) is not int or revision < 1:
            raise ValueError("INVALID_RECEIPT")
        self.store.record(opaque(key), revision, state, self.now(), opaque(evidence_id))
