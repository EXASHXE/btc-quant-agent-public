"""Read-only AccountContextV1 provider for the event advisory gate and Risk Center."""

from decimal import DecimalException
from hashlib import sha256
import hmac
import sqlite3

from quant_core.account_context import AccountContextCache, LOCKED_RISK, refresh_account_cache
from quant_core.monitoring_contracts import AccountContextV1, LockedAccountContextProvider
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import PositionGuardian
from quant_transport.budget import boot_id
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.layer2 import Layer2Policy, LiveLayer2Policy
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import require
from quant_transport.scope import absolute_path, protected_file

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


def _approval_revoked_or_invalidated(policy: Layer2Policy, now_ms: int) -> bool:
    """Detect explicit revocation, pin change, or expiry of an enabled Layer2 approval file."""
    if not policy.enabled or policy.approval_path is None:
        return False
    try:
        path = absolute_path(policy.approval_path)
        if not path.exists() and not path.is_symlink():
            return False
        raw = protected_file(path)
    except (OSError, ValueError):
        return False
    if policy.approval_sha256 is not None and not hmac.compare_digest(sha256(raw).hexdigest(), policy.approval_sha256):
        return True
    try:
        data = json_body(raw)
    except (OSError, ValueError):
        return True
    if type(data) is not dict:
        return True
    if data.get("revoked") is True:
        return True
    expires_ms = data.get("expires_ms")
    return type(expires_ms) is int and now_ms >= expires_ms


def readonly_risk_center_provider(
    cache_path,
    policy: Layer2Policy,
    *,
    clock=None,
    boot=None,
    symbols=None,
    owner_policy: OwnerRiskPolicy | None = None,
    authorized=None,
):
    """Build a strictly read-only Risk Center provider backed by the local Layer2 cache.

    Reads only the local validated cache via ReadOnlyAccountContextProvider.read_snapshot()
    and evaluates PositionGuardian deterministically over already-captured snapshots.
    Never invokes refresh(), exchange endpoints, credential reads, or network sockets.
    """
    active_clock = SystemClock() if clock is None else clock
    active_owner_policy = OwnerRiskPolicy() if owner_policy is None else owner_policy
    provider = ReadOnlyAccountContextProvider(
        cache_path, policy, clock=active_clock, boot=boot, symbols=symbols,
    )

    def load() -> dict:
        stamp = active_clock.sample()
        if authorized is not None and authorized() is not True:
            return {
                "account": None,
                "positions": (),
                "open_orders": None,
                "guardian_report": None,
                "owner_policy": active_owner_policy,
                "revoked": True,
            }
        if not policy.enabled:
            return {
                "account": None,
                "positions": (),
                "open_orders": None,
                "guardian_report": None,
                "owner_policy": active_owner_policy,
                "revoked": False,
            }
        try:
            approval = policy.require_approval(stamp.wall_ms)
            require(symbols is None or symbols == approval.symbols, "LAYER2_NOT_AUTHORIZED")
        except _CACHE_ERRORS:
            return {
                "account": None,
                "positions": (),
                "open_orders": None,
                "guardian_report": None,
                "owner_policy": active_owner_policy,
                "revoked": _approval_revoked_or_invalidated(policy, stamp.wall_ms),
            }
        snapshot = provider.read_snapshot()
        if snapshot is None or snapshot.risk is None:
            return {
                "account": None,
                "positions": (),
                "open_orders": None,
                "guardian_report": None,
                "owner_policy": active_owner_policy,
                "revoked": False,
            }
        guardian_report = PositionGuardian(universe_symbols=approval.symbols).evaluate(
            now_ms=stamp.wall_ms,
            account=snapshot.risk,
            positions=snapshot.position_snapshots,
            open_orders=snapshot.open_orders,
        )
        return {
            "account": snapshot.risk,
            "positions": snapshot.position_snapshots,
            "open_orders": snapshot.open_orders,
            "guardian_report": guardian_report,
            "owner_policy": active_owner_policy,
            "revoked": False,
        }

    return load
