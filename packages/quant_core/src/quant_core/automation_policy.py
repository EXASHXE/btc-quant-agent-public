"""Pure-stdlib B12 Automation Policy, PRE_AUTO_RECHECK drift guard & Daily-Loss tier rules.

Enforces:
  - Parameterized per-trade risk (0.5% default simulation, configurable up to hard cap).
  - Isolated margin lock (<= 3x default, <= 5x hard cap; never auto-mutate venue margin/leverage B11).
  - Max concurrent positions and combined portfolio risk cap.
  - PRE_AUTO_RECHECK drift guard (<= 0.25R default) plus invalidation/stop-cross check.
  - Explicit strategy allowlist (empty default = fail-closed) and hard SHADOW_ONLY block from Layer 3.
  - UTC daily-loss policy tiers (D0 none / D1 freeze new risk + cancel pending entries / D2 cancel + reduce-only flatten).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any

from .execution_kernel.contracts import (
    ONE,
    ZERO,
    AccountState,
    canonical_jsonable,
    exact_decimal,
    parse_decimal,
)
from .shadow_v2 import ShadowIsolationError, assert_layer3_eligible
from .strategy_contracts import PILOT_CHALLENGER, PILOT_PRIMARY, StrategyIdentity, StrategySpec
from .strategy_v2 import StrategyPluginV2, StrategySpecV2

# Hard absolute policy ceilings (never exceeded regardless of config).
HARD_MAX_PER_TRADE_RISK_FRACTION = Decimal("0.02")  # 2.0% hard cap
HARD_MAX_COMBINED_RISK_FRACTION = Decimal("0.10")  # 10.0% hard cap
HARD_MAX_ISOLATED_LEVERAGE = Decimal("5")  # <= 5x hard cap
DEFAULT_PER_TRADE_RISK_FRACTION = Decimal("0.005")  # 0.5% default sim
DEFAULT_COMBINED_RISK_FRACTION = Decimal("0.05")  # 5.0% default combined risk cap
DEFAULT_ISOLATED_LEVERAGE_CAP = Decimal("3")  # <= 3x default isolated lock
DEFAULT_MAX_CONCURRENT_POSITIONS = 3
DEFAULT_PRE_AUTO_MAX_DRIFT_R = Decimal("0.25")
DEFAULT_DAILY_LOSS_LIMIT_FRACTION = Decimal("0.035")  # 3.5% UTC NAV net of external cashflows
DEFAULT_DAILY_LOSS_LIMIT_R = Decimal("2.0")  # -2.0R alternative threshold


class DailyLossTier(str, Enum):
    """C2 UTC daily-loss escalation tiers."""

    D0 = "D0"  # Normal (no breach)
    D1 = "D1"  # Freeze new risk + cancel pending entry orders (REDUCE_ONLY)
    D2 = "D2"  # Cancel all pending + reduce-only flatten active positions (REDUCE_ONLY + FLATTEN)


class AutomationPolicyError(ValueError):
    """Raised when B12 AutomationPolicy configuration itself is invalid."""


@dataclass(frozen=True, slots=True)
class AutomationPolicy:
    """Immutable B12 automation risk and governance bounds."""

    per_trade_risk_fraction: Decimal = DEFAULT_PER_TRADE_RISK_FRACTION
    max_per_trade_risk_fraction: Decimal = HARD_MAX_PER_TRADE_RISK_FRACTION
    combined_risk_cap_fraction: Decimal = DEFAULT_COMBINED_RISK_FRACTION
    max_isolated_leverage: Decimal = DEFAULT_ISOLATED_LEVERAGE_CAP
    require_isolated_margin: bool = True
    allow_auto_venue_margin_mutation: bool = False
    max_concurrent_positions: int = DEFAULT_MAX_CONCURRENT_POSITIONS
    max_pre_auto_drift_r: Decimal = DEFAULT_PRE_AUTO_MAX_DRIFT_R
    strategy_allowlist: tuple[str, ...] = ()
    daily_loss_d1_fraction: Decimal = DEFAULT_DAILY_LOSS_LIMIT_FRACTION
    daily_loss_d2_fraction: Decimal | None = Decimal("0.05")
    daily_loss_d1_r: Decimal | None = DEFAULT_DAILY_LOSS_LIMIT_R
    daily_loss_d2_r: Decimal | None = Decimal("3.0")

    def __post_init__(self) -> None:
        pt = parse_decimal(self.per_trade_risk_fraction, name="per_trade_risk_fraction")
        pt_cap = parse_decimal(
            self.max_per_trade_risk_fraction, name="max_per_trade_risk_fraction"
        )
        comb = parse_decimal(self.combined_risk_cap_fraction, name="combined_risk_cap_fraction")
        lev = parse_decimal(self.max_isolated_leverage, name="max_isolated_leverage")
        drift = parse_decimal(self.max_pre_auto_drift_r, name="max_pre_auto_drift_r")
        d1_frac = parse_decimal(self.daily_loss_d1_fraction, name="daily_loss_d1_fraction")
        d2_frac = (
            None
            if self.daily_loss_d2_fraction is None
            else parse_decimal(self.daily_loss_d2_fraction, name="daily_loss_d2_fraction")
        )
        d1_r = (
            None
            if self.daily_loss_d1_r is None
            else parse_decimal(self.daily_loss_d1_r, name="daily_loss_d1_r")
        )
        d2_r = (
            None
            if self.daily_loss_d2_r is None
            else parse_decimal(self.daily_loss_d2_r, name="daily_loss_d2_r")
        )

        if pt_cap <= ZERO or pt_cap > HARD_MAX_PER_TRADE_RISK_FRACTION:
            raise AutomationPolicyError(
                f"max_per_trade_risk_fraction must be in (0, {HARD_MAX_PER_TRADE_RISK_FRACTION}]"
            )
        if pt <= ZERO or pt > pt_cap:
            raise AutomationPolicyError(
                f"per_trade_risk_fraction ({pt}) must be in (0, {pt_cap}]"
            )
        if comb <= ZERO or comb > HARD_MAX_COMBINED_RISK_FRACTION:
            raise AutomationPolicyError(
                f"combined_risk_cap_fraction must be in (0, {HARD_MAX_COMBINED_RISK_FRACTION}]"
            )
        if lev < ONE or lev > HARD_MAX_ISOLATED_LEVERAGE:
            raise AutomationPolicyError(
                f"max_isolated_leverage ({lev}) must be in [1, {HARD_MAX_ISOLATED_LEVERAGE}]"
            )
        if not self.require_isolated_margin:
            raise AutomationPolicyError("B12 requires require_isolated_margin=True")
        if self.allow_auto_venue_margin_mutation:
            raise AutomationPolicyError(
                "B11 forbids auto-mutating venue margin mode or leverage settings"
            )
        if type(self.max_concurrent_positions) is not int or not 1 <= self.max_concurrent_positions <= 20:
            raise AutomationPolicyError("max_concurrent_positions must be int in [1, 20]")
        if drift < ZERO or drift > ONE:
            raise AutomationPolicyError("max_pre_auto_drift_r must be in [0, 1]")
        if d1_frac <= ZERO or d1_frac > ONE:
            raise AutomationPolicyError("daily_loss_d1_fraction must be in (0, 1]")
        if d2_frac is not None and (d2_frac < d1_frac or d2_frac > ONE):
            raise AutomationPolicyError("daily_loss_d2_fraction must be in [d1, 1]")
        if d1_r is not None and d1_r <= ZERO:
            raise AutomationPolicyError("daily_loss_d1_r must be > 0")
        if d2_r is not None and d1_r is not None and d2_r < d1_r:
            raise AutomationPolicyError("daily_loss_d2_r must be >= daily_loss_d1_r")

        allowlist = tuple(dict.fromkeys(str(s).strip() for s in self.strategy_allowlist if str(s).strip()))
        object.__setattr__(self, "per_trade_risk_fraction", pt)
        object.__setattr__(self, "max_per_trade_risk_fraction", pt_cap)
        object.__setattr__(self, "combined_risk_cap_fraction", comb)
        object.__setattr__(self, "max_isolated_leverage", lev)
        object.__setattr__(self, "max_pre_auto_drift_r", drift)
        object.__setattr__(self, "strategy_allowlist", allowlist)
        object.__setattr__(self, "daily_loss_d1_fraction", d1_frac)
        object.__setattr__(self, "daily_loss_d2_fraction", d2_frac)
        object.__setattr__(self, "daily_loss_d1_r", d1_r)
        object.__setattr__(self, "daily_loss_d2_r", d2_r)

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@dataclass(frozen=True, slots=True)
class PreAutoRecheckResult:
    """Outcome of PRE_AUTO_RECHECK price/stop drift guard."""

    passed: bool
    drift_r: Decimal | None
    max_drift_r: Decimal
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@exact_decimal
def evaluate_pre_auto_recheck(
    *,
    side: int,
    planned_entry_px: Decimal | str | int,
    stop_px: Decimal | str | int,
    current_px: Decimal | str | int,
    max_drift_r: Decimal | str | int = DEFAULT_PRE_AUTO_MAX_DRIFT_R,
) -> PreAutoRecheckResult:
    """Check PRE_AUTO_RECHECK drift guard: ``|current - planned| / |planned - stop| <= max_drift_r``.

    Also rejects if ``stop_px`` is on the wrong side of ``planned_entry_px`` or if ``current_px``
    has already breached the stop level.
    """
    if side not in (-1, 1):
        return PreAutoRecheckResult(False, None, parse_decimal(max_drift_r), "INVALID_SIDE")
    planned = parse_decimal(planned_entry_px, name="planned_entry_px")
    stop = parse_decimal(stop_px, name="stop_px")
    current = parse_decimal(current_px, name="current_px")
    limit = parse_decimal(max_drift_r, name="max_drift_r")
    if planned <= ZERO or stop <= ZERO or current <= ZERO:
        return PreAutoRecheckResult(False, None, limit, "INVALID_PRICE")

    risk_per_unit = (planned - stop) if side == 1 else (stop - planned)
    if risk_per_unit <= ZERO:
        return PreAutoRecheckResult(False, None, limit, "INVALID_STOP_GEOMETRY")

    # Stop already breached before submission.
    if (side == 1 and current <= stop) or (side == -1 and current >= stop):
        drift = abs(current - planned) / risk_per_unit
        return PreAutoRecheckResult(False, drift, limit, "STOP_ALREADY_BREACHED")

    drift_r = abs(current - planned) / risk_per_unit
    if drift_r > limit:
        return PreAutoRecheckResult(False, drift_r, limit, "PRE_AUTO_DRIFT_EXCEEDED")
    return PreAutoRecheckResult(True, drift_r, limit, None)


@dataclass(frozen=True, slots=True)
class DailyLossAssessment:
    """Evaluated UTC daily-loss tier (D0/D1/D2) and utilization telemetry."""

    tier: DailyLossTier
    day_start_nav: Decimal
    current_nav: Decimal
    external_cashflows_today: Decimal
    net_daily_pnl_usdt: Decimal
    drawdown_fraction: Decimal
    drawdown_r: Decimal | None
    d1_limit_fraction: Decimal
    d2_limit_fraction: Decimal | None
    utilization_pct: Decimal
    actions: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@exact_decimal
def evaluate_utc_daily_loss(
    *,
    day_start_nav: Decimal | str | int,
    current_nav: Decimal | str | int,
    external_cashflows_today: Decimal | str | int = ZERO,
    policy: AutomationPolicy | None = None,
    risk_unit_usdt: Decimal | str | int | None = None,
) -> DailyLossAssessment:
    """Evaluate UTC daily-loss tier D0/D1/D2 net of external cashflows."""
    policy = policy or AutomationPolicy()
    start = parse_decimal(day_start_nav, name="day_start_nav")
    curr = parse_decimal(current_nav, name="current_nav")
    ext = parse_decimal(external_cashflows_today, name="external_cashflows_today")
    if start <= ZERO:
        raise AutomationPolicyError("day_start_nav must be strictly positive")

    net_pnl = curr - ext - start
    dd_frac = max(ZERO, -net_pnl / start)
    dd_r: Decimal | None = None
    if risk_unit_usdt is not None:
        r_unit = parse_decimal(risk_unit_usdt, name="risk_unit_usdt")
        if r_unit > ZERO:
            dd_r = max(ZERO, -net_pnl / r_unit)

    d2_breach = (
        (policy.daily_loss_d2_fraction is not None and dd_frac >= policy.daily_loss_d2_fraction)
        or (dd_r is not None and policy.daily_loss_d2_r is not None and dd_r >= policy.daily_loss_d2_r)
    )
    d1_breach = (
        dd_frac >= policy.daily_loss_d1_fraction
        or (dd_r is not None and policy.daily_loss_d1_r is not None and dd_r >= policy.daily_loss_d1_r)
    )

    if d2_breach:
        tier = DailyLossTier.D2
        actions = ("CANCEL_PENDING_ENTRIES", "ENTER_REDUCE_ONLY", "FLATTEN_REDUCE_ONLY")
    elif d1_breach:
        tier = DailyLossTier.D1
        actions = ("FREEZE_NEW_RISK", "CANCEL_PENDING_ENTRIES", "ENTER_REDUCE_ONLY")
    else:
        tier = DailyLossTier.D0
        actions = ()

    util_pct = (dd_frac / policy.daily_loss_d1_fraction) * Decimal("100")
    return DailyLossAssessment(
        tier=tier,
        day_start_nav=start,
        current_nav=curr,
        external_cashflows_today=ext,
        net_daily_pnl_usdt=net_pnl,
        drawdown_fraction=dd_frac,
        drawdown_r=dd_r,
        d1_limit_fraction=policy.daily_loss_d1_fraction,
        d2_limit_fraction=policy.daily_loss_d2_fraction,
        utilization_pct=util_pct,
        actions=actions,
    )


@dataclass(frozen=True, slots=True)
class AutomationCheckResult:
    """Deterministic result of B12 automation admission gate."""

    allowed: bool
    rejection_reasons: tuple[str, ...]
    drift_check: PreAutoRecheckResult | None
    projected_combined_risk_fraction: Decimal

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@exact_decimal
def evaluate_automation_policy(
    *,
    policy: AutomationPolicy,
    strategy_id: str,
    requested_risk_fraction: Decimal | str | int,
    current_combined_risk_fraction: Decimal | str | int,
    active_position_count: int,
    margin_mode: str,
    venue_leverage: Decimal | str | int,
    account_state: AccountState | str = AccountState.READY,
    observation_mode: str = "ELIGIBLE",
    governance_ceiling: str = "ELIGIBLE",
    strategy_subject: StrategySpecV2 | StrategySpec | StrategyIdentity | StrategyPluginV2 | None = None,
    enforce_allowlist: bool = True,
    side: int | None = None,
    planned_entry_px: Decimal | str | int | None = None,
    stop_px: Decimal | str | int | None = None,
    current_px: Decimal | str | int | None = None,
    daily_loss_tier: DailyLossTier = DailyLossTier.D0,
    is_reduce_only: bool = False,
) -> AutomationCheckResult:
    """Evaluate all B12 policy bounds fail-closed before admitting an automated entry."""
    reasons: list[str] = []
    req_risk = parse_decimal(requested_risk_fraction, name="requested_risk_fraction")
    cur_risk = parse_decimal(current_combined_risk_fraction, name="current_combined_risk_fraction")
    lev = parse_decimal(venue_leverage, name="venue_leverage")
    proj_risk = cur_risk if is_reduce_only else (cur_risk + req_risk)

    # 1. Hard SHADOW_ONLY / Layer 3 isolation check (never bypassed).
    if strategy_id == PILOT_CHALLENGER:
        reasons.append("SHADOW_ONLY_BLOCKED_FROM_LAYER3")
    elif strategy_id == PILOT_PRIMARY:
        reasons.append("PAPER_ONLY_BLOCKED_FROM_LAYER3")
    elif strategy_subject is not None:
        try:
            assert_layer3_eligible(strategy_subject, observation_mode=observation_mode)
        except ShadowIsolationError as exc:
            reasons.append(exc.code)
    else:
        if governance_ceiling == "SHADOW_ONLY":
            reasons.append("SHADOW_ONLY_BLOCKED_FROM_LAYER3")
        if observation_mode != "ELIGIBLE":
            reasons.append("NON_ELIGIBLE_MODE_BLOCKED_FROM_LAYER3")

    # 2. Strategy allowlist (empty default = fail-closed for automated entries).
    if enforce_allowlist and not is_reduce_only and strategy_id not in policy.strategy_allowlist:
        reasons.append("STRATEGY_NOT_ALLOWLISTED")

    # 3. Account state & UTC daily-loss tier gate.
    resolved_state = (
        account_state if isinstance(account_state, AccountState) else AccountState(account_state)
    )
    if not is_reduce_only:
        if resolved_state not in (AccountState.READY, AccountState.ACTIVE):
            reasons.append(f"ACCOUNT_STATE_BLOCKED:{resolved_state.value}")
        if daily_loss_tier != DailyLossTier.D0:
            reasons.append(f"DAILY_LOSS_TIER_BLOCKED:{daily_loss_tier.value}")

    # 4. Isolated margin & leverage lock (B11/B12: never auto-mutate venue settings).
    if policy.require_isolated_margin and str(margin_mode).upper() != "ISOLATED":
        reasons.append("ISOLATED_MARGIN_REQUIRED")
    if lev > policy.max_isolated_leverage or lev > HARD_MAX_ISOLATED_LEVERAGE:
        reasons.append("LEVERAGE_EXCEEDS_POLICY")

    # 5. Per-trade risk, combined risk, and concurrent position limits.
    if not is_reduce_only:
        if req_risk <= ZERO or req_risk > policy.per_trade_risk_fraction:
            reasons.append("PER_TRADE_RISK_EXCEEDS_POLICY")
        if proj_risk > policy.combined_risk_cap_fraction:
            reasons.append("COMBINED_RISK_CAP_EXCEEDED")
        if active_position_count >= policy.max_concurrent_positions:
            reasons.append("MAX_CONCURRENT_POSITIONS_REACHED")

    # 6. PRE_AUTO_RECHECK drift guard when live prices are provided.
    drift_res: PreAutoRecheckResult | None = None
    if not is_reduce_only and None not in (side, planned_entry_px, stop_px, current_px):
        assert side is not None and planned_entry_px is not None and stop_px is not None and current_px is not None
        drift_res = evaluate_pre_auto_recheck(
            side=side,
            planned_entry_px=planned_entry_px,
            stop_px=stop_px,
            current_px=current_px,
            max_drift_r=policy.max_pre_auto_drift_r,
        )
        if not drift_res.passed and drift_res.reason:
            reasons.append(drift_res.reason)

    deduped = tuple(dict.fromkeys(reasons))
    return AutomationCheckResult(
        allowed=len(deduped) == 0,
        rejection_reasons=deduped,
        drift_check=drift_res,
        projected_combined_risk_fraction=proj_risk,
    )
