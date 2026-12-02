"""Read-only AccountContextV1 provider for the event advisory gate."""

from decimal import DecimalException
import sqlite3

from quant_core.account_context import AccountContextCache, LOCKED_RISK, refresh_account_cache
from quant_core.monitoring_contracts import AccountContextV1, LockedAccountContextProvider
from quant_transport.budget import boot_id
from quant_transport.clock import SystemClock
from quant_transport.layer2 import Layer2Policy, LiveLayer2Policy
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

    def read_snapshot(self):
        """Read both contracts from one cache snapshot without credentials or network."""
        try:
            stamp = self.clock.sample()
            approval = self.policy.require_approval(stamp.wall_ms)
            require(self.symbols is None or self.symbols == approval.symbols, "LAYER2_NOT_AUTHORIZED")
            boot = self.boot if self.boot is not None else boot_id()
            snapshot = self.cache.read(approval, self.clock, boot)
            require(self.policy.require_approval(self.clock.sample().wall_ms) == approval, "LAYER2_NOT_AUTHORIZED")
            return snapshot
        except _CACHE_ERRORS:
            return None

    def read(self) -> AccountContextV1:
        snapshot = self.read_snapshot()
        return snapshot.context if snapshot else LockedAccountContextProvider().read()

    def read_risk(self):
        snapshot = self.read_snapshot()
        return snapshot.risk if snapshot and snapshot.risk else LOCKED_RISK

    def read_positions(self):
        snapshot = self.read_snapshot()
        return snapshot.position_snapshots if snapshot else ()

    def refresh(self) -> AccountContextV1:
        """Compatibility entry point for the explicit loopback fixture capture."""
        if isinstance(self.policy, LiveLayer2Policy):
            return LockedAccountContextProvider().read()
        try:
            stamp = self.clock.sample()
            approval = self.policy.require_approval(stamp.wall_ms)
            require(self.symbols is None or self.symbols == approval.symbols, "LAYER2_NOT_AUTHORIZED")
            refresh_account_cache(self.policy, self.store, clock=self.clock, boot=self.boot)
        except _CACHE_ERRORS:
            return LockedAccountContextProvider().read()
        return self.read()


def layer2_account_provider(path, policy: Layer2Policy, *, clock=None, symbols=None):
    """Select an explicitly authorized cache provider without refreshing it."""
    if not policy.enabled:
        return LockedAccountContextProvider()
    clock = SystemClock() if clock is None else clock
    if policy.status(clock.sample().wall_ms, symbols=symbols) not in (
        "LAYER2_OFFLINE_AUTHORIZED", "LAYER2_LIVE_READONLY_AUTHORIZED",
    ):
        return LockedAccountContextProvider()
    return ReadOnlyAccountContextProvider(path, policy, clock=clock, symbols=symbols)
