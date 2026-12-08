"""Read-only Risk Center and Guardian Incident Detail native Feishu projections (CLIENT-09B).

Built strictly from existing typed read-only snapshots (AccountRiskSnapshotV1,
PositionSnapshotV1, OpenOrdersSnapshotV1, GuardianReportV1, OwnerRiskPolicy,
PositionSizingV1, and GuardianIncidentLedger). Zero order mutation, zero new
exchange routes, zero credential reads. TRADE_MODE=DISABLED.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from quant_core.account_context import (
    AccountRiskSnapshotV1,
    OpenOrdersSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_milliseconds
from quant_core.portfolio_risk import (
    MAX_PER_TRADE_RISK_PCT,
    MAX_PORTFOLIO_RISK_PCT,
    OwnerRiskPolicy,
    PositionSizingV1,
)
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM,
    GuardianReportV1,
    PositionGuardianPolicy,
    PositionStatusV1,
)

from . import native_card_ui as ui
from . import v6_visual_ui as v6
from .client05_cards import (
    HARD_BREAK,
    SIMULATION,
    _actions,
    _bounded_card,
    _button,
    _fingerprint,
    _metric,
    _price,
    _t,
    _time,
)
from .facade import BridgeError, positive_timestamp
from .guardian_incidents import OPEN_INCIDENT_STATES, GuardianIncidentRecord

RISK_CENTER_SCHEMA = "QUANT_RISK_CENTER_VIEW_V1"
MAX_ACCOUNT_AGE_MS = PositionGuardianPolicy().max_account_age_ms
MAX_ORDERS_AGE_MS = PositionGuardianPolicy().max_open_orders_age_ms

ACCOUNT_STATE_LABELS = {
    "FRESH_ACTIVE": ("gain", "实时 · 持仓监控中"),
    "FRESH_FLAT": ("gain", "实时 · 空仓（0 持仓）"),
    "PARTIAL": ("warn", "部分可见 · 订单/保护待核实"),
    "STALE": ("warn", "快照过期 · 不可作正常判定"),
    "REVOKED": ("stop", "授权已撤销 · 只读锁定"),
    "UNAVAILABLE_LOCKED": ("stop", "账户数据不可用"),
}
PROTECTION_LABELS = {
    "EXCHANGE_PROTECTED": ("gain", "已保护"),
    "PARTIAL_PROTECTION": ("warn", "部分保护"),
    "UNPROTECTED": ("stop", "未设止损"),
    "PROTECTION_UNKNOWN": ("warn", "保护未知"),
    "UNKNOWN": ("warn", "未知"),
}
INCIDENT_STATE_LABELS = {
    "ACTIVE": ("stop", "活跃"),
    "REOPENED": ("stop", "重开"),
    "OBSERVATION_GAP": ("warn", "观测缺口"),
    "RECOVERED": ("gain", "已恢复"),
}
SEVERITY_LABELS = {
    "CRITICAL": ("stop", "紧急"),
    "HIGH": ("warn", "高风险"),
    "WARNING": ("warn", "预警"),
}


@dataclass(frozen=True, slots=True)
class RiskPositionItem:
    symbol: str
    direction: str
    position_side: str
    is_off_universe: bool
    position_qty: str
    mark_price: str
    notional_usdt: str | None
    unrealized_pnl_usdt: str | None
    liquidation_price: str | None
    protection_status: str
    exchange_observed_stops: tuple[str, ...]
    exchange_observed_categories: tuple[str, ...]
    distance_to_stop_pct: str | None
    distance_to_liquidation_pct: str | None
    source_age_ms: int | None


@dataclass(frozen=True, slots=True)
class RiskBudgetProjection:
    status: str  # OK | SIZING_UNAVAILABLE | UNKNOWN
    risk_profile: str | None
    per_trade_risk_pct: str | None
    max_portfolio_risk_pct: str | None
    per_trade_hard_ceiling_pct: str
    portfolio_hard_ceiling_pct: str
    per_trade_budget_usdt: str | None
    portfolio_budget_usdt: str | None
    sizing_reasons: tuple[str, ...]
    distinction_note: str = "固定 R 风险预算指最大可承受止损风险，非名义价值、保证金或杠杆倍数。"


@dataclass(frozen=True, slots=True)
class RiskCenterViewV1:
    schema: str
    now_ms: int
    account_state: str
    account_freshness: str
    as_of_ms: int | None
    source_age_ms: int | None
    normal_orders_status: str
    algo_orders_status: str
    open_position_count: int | None
    off_universe_count: int
    total_equity_usdt: str | None
    available_margin_usdt: str | None
    gross_exposure_usdt: str | None
    net_exposure_usdt: str | None
    effective_leverage: str | None
    protection_counts: dict[str, int]
    positions: tuple[RiskPositionItem, ...]
    incidents: tuple[GuardianIncidentRecord, ...]
    risk_budget: RiskBudgetProjection
    trade_mode: str = "DISABLED"


def _pct_text(value: Decimal) -> str:
    pct = (value * Decimal(100)).normalize()
    rendered = format(pct, "f")
    return (rendered.rstrip("0").rstrip(".") if "." in rendered else rendered) + "%"


def _ratio_pct_text(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        dec = Decimal(raw) * Decimal(100)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return f"{dec:.2f}%"


def _age_label(age_ms: int | None) -> str:
    if age_ms is None:
        return "缺失"
    if age_ms < 0:
        return "时钟异常"
    sec = age_ms // 1000
    if sec < 60:
        return f"{sec}秒前"
    mins = sec // 60
    if mins < 60:
        return f"{mins}分{sec % 60}秒前"
    return f"{mins // 60}小时{mins % 60}分前"


def _project_risk_budget(
    *,
    account: AccountRiskSnapshotV1 | None,
    account_state: str,
    owner_policy: OwnerRiskPolicy | None,
    sizing: PositionSizingV1 | None,
) -> RiskBudgetProjection:
    per_ceil = _pct_text(MAX_PER_TRADE_RISK_PCT)
    port_ceil = _pct_text(MAX_PORTFOLIO_RISK_PCT)

    if owner_policy is None and sizing is None:
        return RiskBudgetProjection(
            status="UNKNOWN",
            risk_profile=None,
            per_trade_risk_pct=None,
            max_portfolio_risk_pct=None,
            per_trade_hard_ceiling_pct=per_ceil,
            portfolio_hard_ceiling_pct=port_ceil,
            per_trade_budget_usdt=None,
            portfolio_budget_usdt=None,
            sizing_reasons=("POLICY_OR_SIZING_MISSING",),
        )

    profile = owner_policy.risk_profile if owner_policy is not None else getattr(sizing, "risk_profile", None)
    per_pct = _pct_text(owner_policy.per_trade_risk_pct) if owner_policy is not None else None
    port_pct = _pct_text(owner_policy.max_portfolio_risk_pct) if owner_policy is not None else None

    if sizing is not None and sizing.status != "OK":
        return RiskBudgetProjection(
            status="SIZING_UNAVAILABLE",
            risk_profile=profile,
            per_trade_risk_pct=per_pct,
            max_portfolio_risk_pct=port_pct,
            per_trade_hard_ceiling_pct=per_ceil,
            portfolio_hard_ceiling_pct=port_ceil,
            per_trade_budget_usdt=None,
            portfolio_budget_usdt=None,
            sizing_reasons=tuple(sizing.reasons) or ("SIZING_UNAVAILABLE",),
        )

    if account is None or account_state not in ("FRESH_ACTIVE", "FRESH_FLAT", "PARTIAL") or account.total_equity_usdt is None:
        return RiskBudgetProjection(
            status="SIZING_UNAVAILABLE",
            risk_profile=profile,
            per_trade_risk_pct=per_pct,
            max_portfolio_risk_pct=port_pct,
            per_trade_hard_ceiling_pct=per_ceil,
            portfolio_hard_ceiling_pct=port_ceil,
            per_trade_budget_usdt=None,
            portfolio_budget_usdt=None,
            sizing_reasons=("ACCOUNT_EQUITY_UNAVAILABLE_OR_STALE",),
        )

    equity = Decimal(account.total_equity_usdt)
    per_usdt = (
        sizing.effective_risk_budget_usdt
        if sizing is not None and sizing.effective_risk_budget_usdt is not None
        else (format((equity * owner_policy.per_trade_risk_pct).quantize(Decimal("0.01")), "f")
              if owner_policy is not None and equity > 0 else None)
    )
    port_usdt = (
        format((equity * owner_policy.max_portfolio_risk_pct).quantize(Decimal("0.01")), "f")
        if owner_policy is not None and equity > 0 else None
    )
    if per_usdt is None and port_usdt is None:
        return RiskBudgetProjection(
            status="SIZING_UNAVAILABLE",
            risk_profile=profile,
            per_trade_risk_pct=per_pct,
            max_portfolio_risk_pct=port_pct,
            per_trade_hard_ceiling_pct=per_ceil,
            portfolio_hard_ceiling_pct=port_ceil,
            per_trade_budget_usdt=None,
            portfolio_budget_usdt=None,
            sizing_reasons=("SIZING_INPUTS_INCOMPLETE",),
        )
    return RiskBudgetProjection(
        status="OK",
        risk_profile=profile,
        per_trade_risk_pct=per_pct,
        max_portfolio_risk_pct=port_pct,
        per_trade_hard_ceiling_pct=per_ceil,
        portfolio_hard_ceiling_pct=port_ceil,
        per_trade_budget_usdt=per_usdt,
        portfolio_budget_usdt=port_usdt,
        sizing_reasons=(),
    )


def build_risk_center_view(
    *,
    now_ms: int,
    account: AccountRiskSnapshotV1 | None = None,
    positions: Sequence[PositionSnapshotV1] = (),
    open_orders: OpenOrdersSnapshotV1 | None = None,
    guardian_report: GuardianReportV1 | None = None,
    incidents: Sequence[GuardianIncidentRecord] = (),
    owner_policy: OwnerRiskPolicy | None = None,
    sizing: PositionSizingV1 | None = None,
    universe_symbols: Sequence[str] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"),
    revoked: bool = False,
    max_account_age_ms: int = MAX_ACCOUNT_AGE_MS,
    max_orders_age_ms: int = MAX_ORDERS_AGE_MS,
) -> RiskCenterViewV1:
    """Build a fail-closed, read-only Risk Center view from existing typed snapshots."""
    if not positive_timestamp(now_ms):
        raise BridgeError("RISK_CENTER_CLOCK_INVALID")
    if account is not None and type(account) is not AccountRiskSnapshotV1:
        raise BridgeError("RISK_CENTER_ACCOUNT_INVALID")
    if open_orders is not None and type(open_orders) is not OpenOrdersSnapshotV1:
        raise BridgeError("RISK_CENTER_ORDERS_INVALID")
    if guardian_report is not None and type(guardian_report) is not GuardianReportV1:
        raise BridgeError("RISK_CENTER_GUARDIAN_INVALID")

    universe = frozenset(universe_symbols)
    as_of_ms = utc_milliseconds(account.captured_utc) if (account is not None and account.captured_utc) else None
    source_age_ms = (now_ms - as_of_ms) if as_of_ms is not None else None

    if open_orders is not None:
        normal_status, algo_status = open_orders.source_statuses(now_ms, max_orders_age_ms)
    elif guardian_report is not None:
        normal_status, algo_status = guardian_report.normal_orders_status, guardian_report.algo_orders_status
    else:
        normal_status, algo_status = "UNAVAILABLE", "UNAVAILABLE"

    # Classify authoritative account state — NEVER confuse unavailable/stale with flat!
    if revoked:
        account_freshness = "REVOKED"
        account_state = "REVOKED"
    elif account is None or account.freshness == "UNAVAILABLE_LOCKED":
        account_freshness = "UNAVAILABLE_LOCKED"
        account_state = "UNAVAILABLE_LOCKED"
    elif account.freshness == "STALE" or source_age_ms is None or source_age_ms < 0 or source_age_ms > max_account_age_ms:
        account_freshness = "STALE"
        account_state = "STALE"
    else:
        account_freshness = "FRESH"
        # Check open positions + order visibility
        if account.open_position_count == 0 and not (guardian_report and guardian_report.evaluated_positions):
            account_state = "FRESH_FLAT" if (normal_status == "OK" and algo_status == "OK") else "PARTIAL"
        else:
            account_state = "FRESH_ACTIVE" if (normal_status == "OK" and algo_status == "OK") else "PARTIAL"

    # Build per-position detail items (all nonzero positions, including off-universe).
    snap_by_leg = {(p.symbol, p.side): p for p in positions if Decimal(p.position_qty) != 0}
    pos_items: list[RiskPositionItem] = []

    if guardian_report is not None and guardian_report.evaluated_positions:
        for pstatus in guardian_report.evaluated_positions:
            if type(pstatus) is not PositionStatusV1:
                continue
            raw_snap = snap_by_leg.get((pstatus.symbol, pstatus.position_side))
            # Missing/non-fresh order source forces PROTECTION_UNKNOWN unless already unknown
            prot = pstatus.protection_status
            if (normal_status, algo_status) != ("OK", "OK"):
                prot = "PROTECTION_UNKNOWN"
            pos_items.append(RiskPositionItem(
                symbol=pstatus.symbol,
                direction=pstatus.direction,
                position_side=pstatus.position_side,
                is_off_universe=pstatus.is_off_universe or (pstatus.symbol not in universe),
                position_qty=pstatus.position_qty,
                mark_price=pstatus.mark_price,
                notional_usdt=raw_snap.notional_usdt if raw_snap else None,
                unrealized_pnl_usdt=raw_snap.unrealized_pnl_usdt if raw_snap else None,
                liquidation_price=pstatus.liquidation_price,
                protection_status=prot,
                exchange_observed_stops=pstatus.exchange_observed_stops if prot != "PROTECTION_UNKNOWN" else (),
                exchange_observed_categories=pstatus.exchange_observed_categories if prot != "PROTECTION_UNKNOWN" else (),
                distance_to_stop_pct=pstatus.distance_to_stop_pct,
                distance_to_liquidation_pct=pstatus.distance_to_liquidation_pct,
                source_age_ms=source_age_ms,
            ))
    elif account_state in ("FRESH_ACTIVE", "FRESH_FLAT", "PARTIAL", "STALE"):
        for pos in positions:
            qty = Decimal(pos.position_qty)
            if qty == 0:
                continue
            direction = pos.side if pos.side in ("LONG", "SHORT") else ("LONG" if qty > 0 else "SHORT")
            pos_items.append(RiskPositionItem(
                symbol=pos.symbol,
                direction=direction,
                position_side=pos.side,
                is_off_universe=pos.symbol not in universe,
                position_qty=pos.position_qty,
                mark_price=pos.mark_price,
                notional_usdt=pos.notional_usdt,
                unrealized_pnl_usdt=pos.unrealized_pnl_usdt,
                liquidation_price=pos.liquidation_price,
                protection_status="PROTECTION_UNKNOWN",
                exchange_observed_stops=(),
                exchange_observed_categories=(),
                distance_to_stop_pct=None,
                distance_to_liquidation_pct=None,
                source_age_ms=source_age_ms,
            ))

    if any(item.protection_status == "PROTECTION_UNKNOWN" for item in pos_items) and account_state == "FRESH_ACTIVE":
        account_state = "PARTIAL"

    # Consistency guard: active account count with missing/inconsistent detailed
    # positions must be PARTIAL/UNKNOWN, never complete FRESH_ACTIVE/FRESH_FLAT.
    missing_position_details = 0
    if (account is not None
            and account.open_position_count is not None
            and account_state not in ("UNAVAILABLE_LOCKED", "REVOKED")
            and account.open_position_count != len(pos_items)):
        if account_state in ("FRESH_ACTIVE", "FRESH_FLAT"):
            account_state = "PARTIAL"
        if account.open_position_count > len(pos_items):
            missing_position_details = account.open_position_count - len(pos_items)

    prot_counter = Counter(item.protection_status for item in pos_items)
    protection_counts = {
        key: prot_counter[key]
        for key in ("EXCHANGE_PROTECTED", "PARTIAL_PROTECTION", "UNPROTECTED", "PROTECTION_UNKNOWN")
    }
    if missing_position_details > 0:
        protection_counts["PROTECTION_UNKNOWN"] += missing_position_details
    off_universe_count = sum(1 for item in pos_items if item.is_off_universe)

    # Expose portfolio metrics ONLY when validated snapshot provides them (not unavailable/revoked).
    expose_metrics = account is not None and account_state not in ("UNAVAILABLE_LOCKED", "REVOKED")
    risk_budget = _project_risk_budget(
        account=account,
        account_state=account_state,
        owner_policy=owner_policy,
        sizing=sizing,
    )

    return RiskCenterViewV1(
        schema=RISK_CENTER_SCHEMA,
        now_ms=now_ms,
        account_state=account_state,
        account_freshness=account_freshness,
        as_of_ms=as_of_ms,
        source_age_ms=source_age_ms,
        normal_orders_status=normal_status,
        algo_orders_status=algo_status,
        open_position_count=account.open_position_count if expose_metrics else None,
        off_universe_count=off_universe_count,
        total_equity_usdt=account.total_equity_usdt if expose_metrics else None,
        available_margin_usdt=account.available_margin_usdt if expose_metrics else None,
        gross_exposure_usdt=account.gross_exposure_usdt if expose_metrics else None,
        net_exposure_usdt=account.net_exposure_usdt if expose_metrics else None,
        effective_leverage=account.effective_leverage if expose_metrics else None,
        protection_counts=protection_counts,
        positions=tuple(pos_items),
        incidents=tuple(incidents),
        risk_budget=risk_budget,
        trade_mode="DISABLED",
    )


def risk_center_binding(view: RiskCenterViewV1) -> str:
    return digest([
        RISK_CENTER_SCHEMA,
        view.account_state,
        view.as_of_ms,
        view.normal_orders_status,
        view.algo_orders_status,
        view.open_position_count,
        [(p.symbol, p.position_side, p.protection_status) for p in view.positions],
        [(i.incident_id, i.state, i.occurrence_count) for i in view.incidents],
    ])


ORDER_STATUS_LABELS = {
    "OK": "正常",
    "STALE": "过期",
    "UNAVAILABLE": "不可用",
}


def render_risk_center(
    view: RiskCenterViewV1,
    *,
    action=None,
    notice: str | None = None,
    simulation: bool = False,
) -> dict:
    """Render compact read-only native Feishu Risk Center card (zero order buttons)."""
    role, status_zh = ACCOUNT_STATE_LABELS[view.account_state]
    stamp = f"{_time(view.as_of_ms)} UTC+8 ({_age_label(view.source_age_ms)})" if view.as_of_ms else "无可用快照时间"
    title = v6.header(
        "QUANT · 风控中心",
        subtitle=SIMULATION if simulation else f"只读快照 · TRADE DISABLED · {stamp}",
        template="red" if role == "stop" else ("orange" if role == "warn" else "grey"),
        icon="guard", status=(role, status_zh),
    )

    body: list[dict] = []
    if notice:
        body.append(v6.callout(_t(notice), "warn", icon="watch"))

    normal_zh = ORDER_STATUS_LABELS.get(view.normal_orders_status, view.normal_orders_status)
    algo_zh = ORDER_STATUS_LABELS.get(view.algo_orders_status, view.algo_orders_status)

    # Highest severity first — single deduplicated status callout.
    if view.account_state in ("UNAVAILABLE_LOCKED", "REVOKED"):
        body.append(v6.callout(
            "账户只读快照不可用或授权已撤销 · 无法确认持仓、敞口或保护性止损（绝不按空仓或正常处理）。",
            "stop",
            icon="guard",
        ))
    elif view.account_state == "STALE":
        body.append(v6.callout(
            f"账户快照已过期（{stamp}）· 以下历史数值仅供参考，请勿当作实时仓位状态。",
            "warn",
            icon="guard",
        ))
    elif view.account_state == "FRESH_FLAT":
        body.append(v6.callout("账户快照实时有效 · 当前明确空仓（0 持仓）。", "gain", icon="guard"))
    elif view.account_state == "PARTIAL":
        partial_bits = []
        if view.open_position_count is not None and view.open_position_count != len(view.positions):
            partial_bits.append(
                f"持仓数（{view.open_position_count}）与明细（{len(view.positions)}）不一致"
            )
        if (view.normal_orders_status, view.algo_orders_status) != ("OK", "OK"):
            partial_bits.append(f"订单可见性不完整（普通单{normal_zh} / 条件单{algo_zh}）")
        if not partial_bits:
            partial_bits.append("部分持仓保护状态未能确认")
        body.append(v6.callout(
            "；".join(partial_bits) + " · 缺测按「保护未知」处理。",
            "warn",
            icon="guard",
        ))

    open_incidents = [inc for inc in view.incidents if inc.state in OPEN_INCIDENT_STATES]
    crit_incidents = [inc for inc in open_incidents if inc.current_severity == "CRITICAL"]
    pc = view.protection_counts

    # Condensed 4-KPI grid: units in labels prevent number/unit line wrapping.
    equity_display = _metric(view.total_equity_usdt) if view.total_equity_usdt else "未知"
    avail_detail = f"可用 {_metric(view.available_margin_usdt)}" if view.available_margin_usdt else "可用保证金未知"
    pos_count_display = f"{view.open_position_count} 仓" if view.open_position_count is not None else "未知"
    lev_display = f"{_metric(view.effective_leverage)}x" if view.effective_leverage is not None else "未知"
    pos_lev_value = f"{pos_count_display} · {lev_display}" if view.open_position_count is not None else "未知"
    pos_lev_detail = (
        f"含域外 {view.off_universe_count} · 守卫 {len(open_incidents)}"
        if view.off_universe_count
        else (f"守卫 {len(open_incidents)} · 紧急 {len(crit_incidents)}" if crit_incidents else f"活跃守卫 {len(open_incidents)}")
    )

    rb = view.risk_budget
    if rb.status == "OK":
        budget_value = f"{rb.per_trade_risk_pct or '未知'} / {rb.max_portfolio_risk_pct or '未知'}"
        budget_detail = (
            f"≈ {_metric(rb.per_trade_budget_usdt)} / {_metric(rb.portfolio_budget_usdt)} USDT"
            if rb.per_trade_budget_usdt and rb.portfolio_budget_usdt
            else f"硬上限 {rb.per_trade_hard_ceiling_pct} / {rb.portfolio_hard_ceiling_pct}"
        )
        budget_role = "primary"
    else:
        budget_value = "暂不可用"
        budget_detail = f"硬上限 单笔 {rb.per_trade_hard_ceiling_pct} / 组合 {rb.portfolio_hard_ceiling_pct}"
        budget_role = "warn"

    if pc["UNPROTECTED"] > 0:
        prot_value, prot_role = f"未设止损 {pc['UNPROTECTED']}", "stop"
    elif pc["PROTECTION_UNKNOWN"] > 0:
        prot_value, prot_role = f"保护未知 {pc['PROTECTION_UNKNOWN']}", "warn"
    elif pc["PARTIAL_PROTECTION"] > 0:
        prot_value, prot_role = f"部分保护 {pc['PARTIAL_PROTECTION']}", "warn"
    elif view.account_state in ("UNAVAILABLE_LOCKED", "REVOKED"):
        prot_value, prot_role = "状态未知", "stop"
    else:
        prot_value, prot_role = f"已保护 {pc['EXCHANGE_PROTECTED']}", "gain"
    prot_detail = (
        f"紧急 {len(crit_incidents)} · 活跃 {len(open_incidents)}"
        if open_incidents
        else f"普通单{normal_zh} / 条件单{algo_zh}"
    )

    body.append(v6.metrics(
        v6.metric("总权益 (USDT)", equity_display, "primary", icon="market",
                  detail=avail_detail, value_size="heading-3"),
        v6.metric("持仓 / 有效杠杆", pos_lev_value, "primary", icon="activity",
                  detail=pos_lev_detail, value_size="heading-3"),
    ))
    body.append(v6.metrics(
        v6.metric("单笔 / 组合风险预算", budget_value, budget_role, icon="allocation",
                  detail=budget_detail, value_size="heading-3"),
        v6.metric("保护与守卫", prot_value, prot_role, icon="guard",
                  detail=prot_detail, value_size="heading-3",
                  tinted=(prot_role in {"stop", "warn", "gain"} or bool(crit_incidents))),
    ))

    # Folded exposure, budget definition, and technical order/protection breakdown.
    gross_txt = f"{_metric(view.gross_exposure_usdt)} USDT" if view.gross_exposure_usdt else "未知"
    net_txt = f"{_metric(view.net_exposure_usdt)} USDT" if view.net_exposure_usdt else "未知"
    if rb.status == "OK":
        budget_detail_lines = [
            f"**单笔风险预算** {rb.per_trade_risk_pct or '未知'}（硬上限 {rb.per_trade_hard_ceiling_pct}）"
            + (f" ≈ {_metric(rb.per_trade_budget_usdt)} USDT" if rb.per_trade_budget_usdt else ""),
            f"**组合总风险预算** {rb.max_portfolio_risk_pct or '未知'}（硬上限 {rb.portfolio_hard_ceiling_pct}）"
            + (f" ≈ {_metric(rb.portfolio_budget_usdt)} USDT" if rb.portfolio_budget_usdt else ""),
        ]
    else:
        budget_detail_lines = [
            f"**风险预算状态** {ui.colored(rb.status, 'warn')} · "
            f"硬上限 单笔 {rb.per_trade_hard_ceiling_pct} / 组合 {rb.portfolio_hard_ceiling_pct}"
            + (f" · 原因 {', '.join(rb.sizing_reasons)}" if rb.sizing_reasons else ""),
        ]
    detail_lines = [
        f"**总名义敞口** {gross_txt} · **净敞口** {net_txt}",
        *budget_detail_lines,
        ui.colored(rb.distinction_note, "secondary"),
        f"**保护覆盖** · 普通单 {view.normal_orders_status} / 条件单(Algo) {view.algo_orders_status}",
        (f"已保护 {pc['EXCHANGE_PROTECTED']} · 部分保护 {pc['PARTIAL_PROTECTION']} · "
         f"未设止损 {pc['UNPROTECTED']} · 保护未知(PROTECTION_UNKNOWN) {pc['PROTECTION_UNKNOWN']}"),
        f"模式 · 只读快照 · TRADE DISABLED · {stamp}",
    ]
    body.append(v6.panel("敞口、预算与保护明细", "risk_details",
                         ui.caption(HARD_BREAK.join(detail_lines)), icon="allocation"))

    # Per-position details (compact, including off-universe badges)
    if view.positions:
        pos_lines = []
        for pos in view.positions[:10]:
            p_role, p_zh = PROTECTION_LABELS.get(pos.protection_status, ("warn", pos.protection_status))
            off_tag = " · " + ui.colored("域外仓位", "warn") if pos.is_off_universe else ""
            dir_zh = "做多" if pos.direction == "LONG" else "做空"
            stop_dist = _ratio_pct_text(pos.distance_to_stop_pct) or "—"
            liq_dist = _ratio_pct_text(pos.distance_to_liquidation_pct) or "—"
            stops_txt = ", ".join(_price(s) or s for s in pos.exchange_observed_stops[:2]) if pos.exchange_observed_stops else "无/未知"
            pos_lines.append(
                f"**{_t(pos.symbol)}** {dir_zh} ({pos.position_side}) · {ui.colored(p_zh, p_role)}{off_tag}{HARD_BREAK}"
                f"数量 {_metric(pos.position_qty)} · 标记 {_price(pos.mark_price) or pos.mark_price} · "
                f"止损 {stops_txt} · 距止损 {stop_dist} / 距强平 {liq_dist}"
            )
        if len(view.positions) > 10:
            pos_lines.append(ui.colored(f"其余 {len(view.positions) - 10} 个持仓已折叠", "secondary"))
        body.append(v6.panel("持仓与保护详情（只读）", "risk_positions",
                             ui.caption(HARD_BREAK.join(pos_lines)), icon="guard"))

    # Active Guardian incidents list + drilldown buttons
    if view.incidents:
        inc_lines = []
        for inc in view.incidents[:6]:
            st_role, st_zh = INCIDENT_STATE_LABELS.get(inc.state, ("warn", inc.state))
            sev_role, sev_zh = SEVERITY_LABELS.get(inc.current_severity, ("warn", inc.current_severity))
            off_txt = " · 域外" if inc.is_off_universe else ""
            inc_lines.append(
                f"**{_t(inc.symbol)}** ({inc.position_side}/{inc.direction}){off_txt} · "
                f"{ui.colored(sev_zh, sev_role)} · {ui.colored(st_zh, st_role)} · 触发 {inc.occurrence_count} 次{HARD_BREAK}"
                f"{_t(inc.alert_type)} · 最近 {_time(inc.last_seen_ms)}"
            )
        body.append(v6.panel("守卫事件列表（无 LLM 旁路）", "risk_incidents",
                             ui.caption(HARD_BREAK.join(inc_lines)), icon="audit"))
        if action and open_incidents:
            top_inc = open_incidents[0]
            body.append(_button(
                f"查看首要事件 · {top_inc.symbol}",
                action("incident_detail", incident=top_inc.incident_id),
                icon="inspect",
                compact=True,
                disabled=simulation,
            ))

    if action:
        body.append(_actions(
            _button("刷新风控", action("refresh"), icon="refresh", disabled=simulation),
            _button("机会中心", action("center"), disabled=simulation),
        ))
        body.append(_button("返回市场全景", action("overview"), disabled=simulation))

    return _bounded_card(title, body)


def render_incident_detail(
    incident: GuardianIncidentRecord,
    *,
    notifications: Sequence[dict] = (),
    action=None,
    simulation: bool = False,
) -> dict:
    """Render compact native Feishu Guardian Incident Detail card (read-only, NO-LLM)."""
    st_role, st_zh = INCIDENT_STATE_LABELS.get(incident.state, ("warn", incident.state))
    sev_role, sev_zh = SEVERITY_LABELS.get(incident.current_severity, ("warn", incident.current_severity))
    title = v6.header(
        f"QUANT · 守卫事件 · {incident.symbol}",
        subtitle=SIMULATION if simulation else f"{DELIVERY_LABEL_NO_LLM} · 下单关闭 · TRADE DISABLED",
        template="red" if incident.current_severity == "CRITICAL" else "orange",
        icon="guard", status=(st_role, f"{sev_zh} · {st_zh}"),
    )
    body: list[dict] = [
        ui.caption(
            f"**类型** {_t(incident.alert_type)} · **方向/腿** {incident.position_side}/{incident.direction}"
            + (" · " + ui.colored("域外仓位", "warn") if incident.is_off_universe else "")
            + HARD_BREAK
            + f"**首次发现** {_time(incident.first_seen_ms)} · **最近观测** {_time(incident.last_seen_ms)} · "
              f"**累计确认** {incident.occurrence_count} 次"
        ),
        v6.metrics(
            v6.metric("当前/最高级别", f"{sev_zh}/{SEVERITY_LABELS[incident.max_severity][1]}", sev_role, icon="guard"),
            v6.metric("保护状态", PROTECTION_LABELS.get(incident.last_protection_status, ("warn", incident.last_protection_status))[1],
                      PROTECTION_LABELS.get(incident.last_protection_status, ("warn", ""))[0], icon="guard"),
            v6.metric("提醒次数", str(incident.reminder_count), "primary", icon="activity"),
        ),
    ]
    if incident.state == "OBSERVATION_GAP":
        body.append(v6.callout(
            f"当前处于观测缺口（{incident.evidence_freshness}）· 快照过期或订单不可见绝不视为已恢复。",
            "warn",
            icon="guard",
        ))
    elif incident.state == "RECOVERED" and incident.recovered_ms is not None:
        body.append(v6.callout(
            f"已于 {_time(incident.recovered_ms)} 经实时权威快照确认恢复。",
            "gain",
            icon="guard",
        ))
    elif incident.state == "REOPENED":
        body.append(v6.callout(
            f"条件在恢复后重新出现（第 {incident.episode_seq} 轮事件，关联前序 {_fingerprint(incident.reopened_from_incident_id)}）。",
            "stop",
            icon="guard",
        ))

    stop_dist = _ratio_pct_text(incident.last_distance_to_stop_pct) or "未知"
    liq_dist = _ratio_pct_text(incident.last_distance_to_liquidation_pct) or "未知"
    rem_txt = _time(incident.next_reminder_ms) if incident.next_reminder_ms else "无待发提醒"
    body.append(v6.metrics(
        v6.metric("距止损", stop_dist, "warn", icon="guard", value_size="heading-3"),
        v6.metric("距强平", liq_dist, "stop", icon="activity", value_size="heading-3"),
    ))
    body.append(v6.caption(f"下次提醒 {rem_txt} · 证据新鲜度 {_t(incident.evidence_freshness)}"))

    if notifications:
        n_lines = [
            f"{_time(n['time_ms'])} · {n['trigger_reason']} · {n['state']}"
            + (f" · {_fingerprint(n['message_id'])}" if n.get("message_id") else "")
            for n in notifications[:6]
        ]
        body.append(v6.panel("通知与回执记录（幂等外发箱）", "incident_notices",
                             ui.caption(HARD_BREAK.join(n_lines)), icon="audit"))

    audit_lines = [
        f"事件 ID {_fingerprint(incident.incident_id)} · 指纹 {_fingerprint(incident.fingerprint)} · 轮次 #{incident.episode_seq}",
        f"账户作用域摘要 {_fingerprint(incident.account_scope_digest)}（无原始 UID/密钥）",
        f"仓位标识 {_t(incident.source_position_key)} · 最近告警 {_fingerprint(incident.last_alert_id)}",
    ]
    body.append(v6.panel("事件审计（无隐私标识）", "incident_audit",
                         ui.caption(HARD_BREAK.join(audit_lines)), icon="audit"))

    if action:
        body.append(_actions(
            _button("返回风控中心", action("risk"), icon="guard", disabled=simulation),
            _button("市场全景", action("overview"), disabled=simulation),
        ))
    return _bounded_card(title, body)
