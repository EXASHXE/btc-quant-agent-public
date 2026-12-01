"""Read-only AccountContextV1 provider for the event advisory gate."""

from decimal import DecimalException
import sqlite3

from quant_core.account_context import AccountContextCache, normalize_account_capture
from quant_core.monitoring_contracts import AccountContextV1, LockedAccountContextProvider
from quant_transport.budget import boot_id
from quant_transport.clock import SystemClock
from quant_transport.layer2 import Layer2Policy, Layer2Transport
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import require

_CACHE_ERRORS = (OSError, ValueError, TypeError, sqlite3.Error, DecimalException)


class ReadOnlyAccountContextProvider:
    def __init__(self, path, policy: Layer2Policy, *, clock=None, boot=None, symbols=None):
        self.policy = policy
        self.clock = SystemClock() if clock is None else clock
        self.boot = boot
        self.symbols = symbols
        self.store = Layer2Store(path)
        self.cache = AccountContextCache(self.store)

    def read(self) -> AccountContextV1:
        """Read only the aggregate cache, with no credential or network access."""
        try:
            stamp = self.clock.sample()
            approval = self.policy.require_approval(stamp.wall_ms)
            require(self.symbols is None or self.symbols == approval.symbols, "LAYER2_NOT_AUTHORIZED")
            boot = self.boot if self.boot is not None else boot_id()
            snapshot = self.cache.read(approval, self.clock, boot)
            self.policy.require_approval(self.clock.sample().wall_ms)
            return snapshot.context
        except _CACHE_ERRORS:
            return LockedAccountContextProvider().read()

    def refresh(self) -> AccountContextV1:
        """Explicit loopback-only fixture capture. Scheduled consumers only call read()."""
        transport = Layer2Transport(self.policy, self.store, clock=self.clock, boot=self.boot)
        try:
            stamp = self.clock.sample()
            approval = self.policy.require_approval(stamp.wall_ms)
            require(self.symbols is None or self.symbols == approval.symbols, "LAYER2_NOT_AUTHORIZED")
            with transport.capture() as capture:
                try:
                    self.cache.save(capture, normalize_account_capture(capture))
                except DecimalException:
                    # A failed normalization must leave no usable cache entry.
                    raise ValueError("LAYER2_SNAPSHOT_INVALID") from None
        except _CACHE_ERRORS:
            return LockedAccountContextProvider().read()
        return self.read()


def layer2_account_provider(path, policy: Layer2Policy, *, clock=None, symbols=None):
    """Only an explicitly authorized offline configuration selects the cache provider."""
    if not policy.enabled:
        return LockedAccountContextProvider()
    clock = SystemClock() if clock is None else clock
    if policy.status(clock.sample().wall_ms, symbols=symbols) != "LAYER2_OFFLINE_AUTHORIZED":
        return LockedAccountContextProvider()
    return ReadOnlyAccountContextProvider(path, policy, clock=clock, symbols=symbols)
