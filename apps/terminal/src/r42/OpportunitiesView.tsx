import { decimal, list, type PreviewInput, type Snapshot } from "../contracts";
import type { Service } from "./session";
import { label } from "./labels";
import { useEffect, useMemo, useRef, useState } from 'react';
import { MARKET_SYMBOLS, OPPORTUNITIES } from '../data/fixtures';
import type { DisplayCurrency, FrameKey, OpportunityRecord, UniverseSymbol } from '../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../utils/format';
import { useSwipeRightBack } from './gestures';
import {
  baseAsset,
  bindingConstraintText,
  formatEntryPositionText,
  formatPctDistance,
  formatShortStamp,
  frameRoleText,
  oppFamilyText,
  oppStatusText,
  regimeText,
  sideText,
} from './helpers';
import {
  AssetIcon,
  IconAlert,
  IconArrowDownRight,
  IconArrowUpRight,
  IconBack,
  IconCandles,
  IconChevronDown,
  IconChevronRight,
  IconMinus,
  IconShield,
} from './Icons';
import { computeOpportunitySizing, type DerivedAccount, type DerivedPosition } from './simEngine';

const MATRIX_FRAMES: FrameKey[] = ['1d', '4h', '1h', '15m', '5m'];

/** Spatially accurate horizontal Price Geometry Ladder (LONG & SHORT aware + live mark pin + existing position SL marker). */
function PriceGeometryLadder({
  opp,
  markPrice,
  linkedPos,
  hide,
}: {
  opp: OpportunityRecord;
  markPrice: string;
  linkedPos?: DerivedPosition;
  hide: boolean;
}) {
  const stop = Number(opp.hard_stop);
  const lo = Number(opp.entry_low);
  const hi = Number(opp.entry_high);
  const mark = Number(markPrice);
  const posSl = linkedPos?.sl_price ? Number(linkedPos.sl_price) : null;
  const tps = opp.targets.map((t) => ({ ...t, val: Number(t.price) }));

  const allVals = [stop, lo, hi, mark, ...(posSl ? [posSl] : []), ...tps.map((t) => t.val)].filter((n) =>
    Number.isFinite(n)
  );
  const rawMin = Math.min(...allVals);
  const rawMax = Math.max(...allVals);
  const pad = Math.max(0.0001, (rawMax - rawMin) * 0.08);
  const min = rawMin - pad;
  const max = rawMax + pad;
  const pct = (v: number) => Math.max(3, Math.min(97, ((v - min) / (max - min)) * 100));

  const bandLeft = pct(Math.min(lo, hi));
  const rawBandWidth = pct(Math.max(lo, hi)) - bandLeft;
  const isNarrowBand = rawBandWidth < 1.8;
  const bandCenter = (bandLeft + pct(Math.max(lo, hi))) / 2;

  type LadderNode = { id: string; role: string; price: string; sub: string; tone: 'loss' | 'accent' | 'profit' };
  const priceNodes: LadderNode[] = (
    [
      {
        id: 'stop',
        role: '策略硬止损',
        price: opp.hard_stop,
        sub: formatPctDistance(markPrice, opp.hard_stop),
        tone: 'loss',
      },
      {
        id: 'entry',
        role: '趋势入场带',
        price: `${formatPrice(opp.entry_low, hide)}–${formatPrice(opp.entry_high, hide)}`,
        sub: opp.direction === 'LONG' ? '顺势回踩区' : '反抽阻力区',
        tone: 'accent',
      },
      ...tps.map((t) => ({
        id: t.label,
        role: `${t.label} (${Math.round(Number(t.fraction) * 100)}%)`,
        price: t.price,
        sub: `${formatPctDistance(markPrice, t.price)} · +${t.net_r}R`,
        tone: 'profit' as const,
      })),
    ] as LadderNode[]
  ).sort((a, b) => {
    const valOf = (node: LadderNode) => (node.id === 'entry' ? (lo + hi) / 2 : Number(node.price));
    return valOf(a) - valOf(b);
  });

  return (
    <div className="r42-ladder" data-testid={`price-ladder-${opp.symbol}`}>
      <div className="r42-ladder-head">
        <span>价格几何坐标（低价 → 高价按比例分布）</span>
        <span className="r42-ladder-legend">
          <span className="r42-muted-xs"><i className="r42-mini-dot loss" /> 止损</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot accent" /> 入场带</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot profit" /> 止盈</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot ink" /> 现价</span>
          {posSl !== null && (
            <span className="r42-muted-xs">
              <i className="r42-mini-dot warn" /> 实盘持仓 SL {formatPrice(linkedPos!.sl_price, hide)}
            </span>
          )}
        </span>
      </div>

      <div className="r42-ladder-track" aria-label="策略价位比例尺">
        {isNarrowBand ? (
          <div
            className="r42-ladder-band is-narrow"
            data-narrow-band="true"
            style={{ left: `${bandCenter}%` }}
            title="趋势入场带"
          />
        ) : (
          <div
            className="r42-ladder-band"
            data-narrow-band="false"
            style={{ left: `${bandLeft}%`, width: `${rawBandWidth}%` }}
            title="趋势入场带"
          />
        )}
        {posSl !== null && (
          <div
            className="r42-ladder-tick pos-sl"
            style={{ left: `${pct(posSl)}%` }}
            title={`当前持仓保护止损 ${linkedPos!.sl_price}`}
          />
        )}
        <div className="r42-ladder-tick loss" style={{ left: `${pct(stop)}%` }} title={`策略硬止损 ${opp.hard_stop}`} />
        {tps.map((t) => (
          <div
            key={t.label}
            className="r42-ladder-tick profit"
            style={{ left: `${pct(t.val)}%` }}
            title={`${t.label} ${t.price}`}
          />
        ))}
        <div className="r42-ladder-pin" style={{ left: `${pct(mark)}%` }} title={`当前标记价 ${markPrice}`}>
          <span className="r42-pin-tag r42-num">现价</span>
        </div>
      </div>

      <div className="r42-ladder-cards r42-num">
        {priceNodes.map((n) => (
          <div key={n.id} className={`r42-ladder-card ${n.tone}`}>
            <span className="r42-lc-role">{n.role}</span>
            <strong>{n.id === 'entry' ? n.price : formatPrice(n.price, hide)}</strong>
            <span className="r42-lc-sub">{n.sub}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

export function OpportunitiesView({
  initialSymbol, openDetail,
  account,
  positions,
  hide,
  currency,
  isMobile,
  onOpenChart,
  onRegisterBackHandler,
  onOverlayChange,
}: {
  openDetail: boolean;
  initialSymbol: UniverseSymbol | null;
  account: DerivedAccount;
  positions: DerivedPosition[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onOpenChart: (sym: UniverseSymbol) => void;
  onRegisterBackHandler?: (handler: (() => boolean) | null) => void;
  onOverlayChange?: (open: boolean) => void;
}) {
  const defaultOpp =
    OPPORTUNITIES.find((o) => o.symbol === initialSymbol) ??
    OPPORTUNITIES.find((o) => o.market_status === 'ELIGIBLE') ??
    OPPORTUNITIES[0];

  const [selectedId, setSelectedId] = useState<string>(defaultOpp.episode_id);
  const [mobileDetailOpen, setMobileDetailOpen] = useState<boolean>(openDetail);
  const [riskTier, setRiskTier] = useState<'2.0' | '3.0' | '4.0'>('2.0');
  const mobileDetailRef = useRef<HTMLElement>(null);

  useSwipeRightBack({
    enabled: isMobile && mobileDetailOpen,
    onBack: () => setMobileDetailOpen(false),
    containerRef: mobileDetailRef,
  });

  useEffect(() => {
    const active = isMobile && mobileDetailOpen;
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        setMobileDetailOpen(false);
        return true;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, mobileDetailOpen, onOverlayChange, onRegisterBackHandler]);

  const selectedOpp = useMemo(
    () => OPPORTUNITIES.find((o) => o.episode_id === selectedId) ?? OPPORTUNITIES[0],
    [selectedId]
  );

  const symData = MARKET_SYMBOLS.find((m) => m.symbol === selectedOpp.symbol) ?? MARKET_SYMBOLS[0];
  const linkedPos = positions.find((p) => p.symbol === selectedOpp.symbol);
  const entryPos = formatEntryPositionText(symData.mark_price, selectedOpp.entry_low, selectedOpp.entry_high);

  // Dynamic Sizing synchronized with live simulated account equity & Fixed-R state (Section 4.2)
  const dynamicSizing = useMemo(
    () => computeOpportunitySizing(selectedOpp, account, riskTier),
    [selectedOpp, account, riskTier]
  );

  const eligibleCount = OPPORTUNITIES.filter((o) => o.market_status === 'ELIGIBLE').length;
  const watchCount = OPPORTUNITIES.filter((o) => o.market_status === 'WATCH').length;

  const handleSelectOpp = (opp: OpportunityRecord) => {
    setSelectedId(opp.episode_id);
    setRiskTier('2.0');
    if (isMobile) setMobileDetailOpen(true);
  };

  const renderThesis = (opp: OpportunityRecord) => {
    if (opp.market_status === 'ELIGIBLE') {
      return `${baseAsset(opp.symbol)} 处于 1D / 4H / 1H 三周期多头共振趋势中，当前价格已回踩至顺势入场参考带内，止损结构清晰，净盈亏比达 ${opp.net_rr}。`;
    }
    if (opp.market_status === 'WATCH') {
      return `${baseAsset(opp.symbol)} 大周期维持多头结构，但当前价格仍略高于理想回踩带且 15m 触发条件尚未收口；保持观察，不提前追单。`;
    }
    return `${baseAsset(opp.symbol)} 当前 1D 级别处于无方向震荡区间，与 4H 偏空信号冲突，不符合顺势入场前提，系统已阻断执行草案。`;
  };

  const renderChecklist = (opp: OpportunityRecord) => {
    if (opp.market_status === 'ELIGIBLE') {
      return [
        { ok: true, label: '大周期方向对齐', detail: '1D / 4H / 1H 同向多头趋势' },
        { ok: true, label: '入场价格位置', detail: entryPos.label },
        { ok: true, label: '净盈亏比门槛', detail: `预估净盈亏比 ${opp.net_rr}（已扣手续费）` },
        {
          ok: account.fixed_r.budget_status === 'COMPLETE',
          label: '组合风控前置校验',
          detail:
            account.fixed_r.budget_status === 'UNPROTECTED_BLOCKED'
              ? `存在未设止损持仓（${account.fixed_r.unprotected_risk_symbols.map(baseAsset).join('、')}），补设后解锁净余量`
              : '持仓止损风险均已受控（实盘执行通道关闭）',
        },
      ];
    }
    if (opp.market_status === 'WATCH') {
      return [
        { ok: true, label: '大周期多头趋势', detail: '1D / 4H / 1H / 15m 均呈偏多结构' },
        { ok: false, label: '等待回踩触发', detail: `${entryPos.label}，待 15m 回踩收口确认` },
        { ok: false, label: '状态升级限制', detail: '当前仅供观察，尚不可审查' },
      ];
    }
    return [
      { ok: false, label: '1D 市场背景不满足', detail: '1D 处于区间震荡，缺乏大周期趋势保护' },
      { ok: false, label: '4H 与 1H 结构分歧', detail: '4H 偏空但 1H 仍处震荡，结构未收敛' },
      { ok: false, label: '执行草案已阻断', detail: '无机会时不提供任何固定风险仓位试算' },
    ];
  };

  const renderList = () => (
    <div className="r42-opp-list" role="listbox" aria-label="交易机会列表">
      <div className="r42-opp-list-head">
        <h2 style={{ fontSize: 16, margin: 0 }}>趋势机会雷达</h2>
        <p className="r42-row-sub">
          {eligibleCount} 项可审查 · {watchCount} 项观察中 · 按权威状态分层
        </p>
      </div>

      {OPPORTUNITIES.map((opp) => {
        const m = MARKET_SYMBOLS.find((s) => s.symbol === opp.symbol);
        const isSel = opp.episode_id === selectedOpp.episode_id && (!isMobile || mobileDetailOpen);
        const isNoSetup = opp.market_status === 'NO_SETUP';
        const isWatch = opp.market_status === 'WATCH';
        const ep = m ? formatEntryPositionText(m.mark_price, opp.entry_low, opp.entry_high) : null;

        return (
          <button
            key={opp.episode_id}
            type="button"
            role="option"
            aria-selected={isSel}
            className={`r42-opp-item ${isSel ? 'active' : ''} state-${opp.market_status.toLowerCase()}`}
            onClick={() => handleSelectOpp(opp)}
            data-testid={`opp-card-${opp.symbol}`}
          >
            <div className="r42-opp-item-top">
              <div className="r42-sym-line">
                <AssetIcon symbol={opp.symbol} size={26} />
                <strong>{baseAsset(opp.symbol)} 永续</strong>
                {!isNoSetup && (
                  <span className={`r42-pill ${opp.direction === 'LONG' ? 'long' : 'short'}`}>
                    {sideText(opp.direction)}
                  </span>
                )}
              </div>
              <span
                className={`r42-pill ${
                  opp.market_status === 'ELIGIBLE'
                    ? 'status-eligible'
                    : opp.market_status === 'WATCH'
                    ? 'status-watch'
                    : 'status-none'
                }`}
              >
                {oppStatusText(opp.market_status)}
              </span>
            </div>

            {opp.market_status === 'ELIGIBLE' && (
              <>
                <div className="r42-opp-item-metrics r42-num">
                  <div>
                    <span>入场参考带</span>
                    <strong>
                      {formatPrice(opp.entry_low, hide)} – {formatPrice(opp.entry_high, hide)}
                    </strong>
                  </div>
                  <div className="right">
                    <span>净盈亏比</span>
                    <strong className="positive">{opp.net_rr}</strong>
                  </div>
                </div>
                <div className="r42-opp-item-foot">
                  <span className="r42-entry-status in">{ep?.label}</span>
                  {isMobile && <IconChevronRight size={14} />}
                </div>
              </>
            )}

            {isWatch && (
              <>
                <div className="r42-opp-watch-note">
                  {oppFamilyText(opp.family)} · 1D/4H/1H 多头对齐，等待 15m 触发确认
                </div>
                <div className="r42-opp-item-foot r42-num">
                  <span>{ep?.label}</span>
                  {isMobile && <IconChevronRight size={14} />}
                </div>
              </>
            )}

            {isNoSetup && (
              <div className="r42-opp-nosetup-note">
                <span>周期冲突 · 1D 震荡不满足顺势准入</span>
                {isMobile && <IconChevronRight size={14} />}
              </div>
            )}
          </button>
        );
      })}
    </div>
  );

  const renderSizingModule = (opp: OpportunityRecord) => {
    if (!dynamicSizing) return null;
    const isWatch = opp.market_status === 'WATCH';
    return (
      <div className="r42-sub-panel" data-testid="fixed-r-panel">
        <div className="r42-section-head" style={{ flexWrap: 'wrap' }}>
          <div>
            <h3>{isWatch ? '观察期仓位动态试算（不可执行）' : '固定风险动态仓位试算 (Fixed-R)'}</h3>
            <p className="r42-row-sub r42-num" data-testid="sizing-equity-basis">
              基准模拟净值 {formatMoney(dynamicSizing.equity_basis_usdt, { hide, currency })} {currency} · 参考入场{' '}
              {formatPrice(dynamicSizing.entry_ref_price, hide)} · 止损距 {dynamicSizing.stop_distance_pct}%
              {dynamicSizing.is_live_recomputed && (
                <span className="r42-pill accent xs" style={{ marginLeft: 6 }}>
                  已同步最新模拟净值
                </span>
              )}
            </p>
          </div>
          <div className="r42-periods" role="group" aria-label="1R 风险档位">
            {(['2.0', '3.0', '4.0'] as const).map((tier) => (
              <button
                key={tier}
                type="button"
                className={`r42-period-btn ${riskTier === tier ? 'active' : ''}`}
                onClick={() => setRiskTier(tier)}
                data-testid={`fixed-r-${tier}`}
              >
                {tier}%
              </button>
            ))}
          </div>
        </div>

        <div className="r42-draft-grid r42-num">
          <div>
            <span>建议开仓数量</span>
            <strong data-testid="sizing-qty-value">
              {hide ? '••••' : dynamicSizing.qty} {baseAsset(opp.symbol)}
            </strong>
          </div>
          <div>
            <span>名义敞口</span>
            <strong data-testid="sizing-notional-value">
              {formatMoney(dynamicSizing.notional_usdt, { hide, currency })} {currency}
            </strong>
          </div>
          <div>
            <span>实际 1R 止损风险</span>
            <strong className="negative" data-testid="sizing-risk-value">
              -{formatMoney(dynamicSizing.actual_risk_usdt, { hide, currency })} {currency}
            </strong>
          </div>
          <div>
            <span>预估手续费 / 保证金</span>
            <strong>
              {formatMoney(dynamicSizing.est_fee_usdt, { hide, currency, signed: true })} /{' '}
              {formatMoney(dynamicSizing.est_margin_usdt, { hide, currency })}
            </strong>
          </div>
        </div>

        <div className="r42-sizing-meta">
          <div className="r42-muted-xs" data-testid="sizing-gate-note">
            {dynamicSizing.portfolio_gate_note}
          </div>
          <div className="r42-draft-foot">
            <span className="r42-muted-xs" data-testid="sizing-plan-sha">
              试算约束：{bindingConstraintText(dynamicSizing.binding_constraint)}
            </span>
            <span className="r42-sub-tag">
              {isWatch ? '观察期仅试算，不可执行' : '只读试算 · 实盘通道关闭'}
            </span>
          </div>
        </div>
      </div>
    );
  };

  const renderDetail = () => {
    const opp = selectedOpp;
    const isNoSetup = opp.market_status === 'NO_SETUP';
    const checklist = renderChecklist(opp);

    return (
      <article ref={mobileDetailRef} className="r42-surface r42-opp-detail" data-testid={`opp-detail-${opp.symbol}`}>
        {isMobile && (
          <div className="r42-m-detail-bar">
            <button
              type="button"
              className="r42-btn ghost sm"
              onClick={() => setMobileDetailOpen(false)}
              data-testid="opp-mobile-back"
            >
              <IconBack size={16} />
              <span>返回机会</span>
            </button>
            <div className="r42-sym-line">
              <span className="r42-muted-xs r42-num">至 {formatShortStamp(opp.expiry_ms)} UTC</span>
              <button
                type="button"
                className="r42-btn subtle sm"
                onClick={() => onOpenChart(opp.symbol)}
                data-testid="opp-open-chart-btn"
              >
                <IconCandles size={13} />
                <span>K 线</span>
              </button>
            </div>
          </div>
        )}

        {/* Compact Decision-First Header */}
        <header className="r42-opp-head">
          <div className="r42-head-left">
            <AssetIcon symbol={opp.symbol} size={isMobile ? 28 : 34} />
            <div>
              <div className="r42-sym-line">
                <h2 style={{ fontSize: isMobile ? 16 : 19, margin: 0 }}>{baseAsset(opp.symbol)} / USDT</h2>
                {!isNoSetup && (
                  <span className={`r42-pill ${opp.direction === 'LONG' ? 'long' : 'short'}`}>
                    {sideText(opp.direction)} · {oppFamilyText(opp.family)}
                  </span>
                )}
                <span
                  className={`r42-pill ${
                    opp.market_status === 'ELIGIBLE'
                      ? 'status-eligible'
                      : opp.market_status === 'WATCH'
                      ? 'status-watch'
                      : 'status-none'
                  }`}
                >
                  {oppStatusText(opp.market_status)}
                </span>
              </div>
              {!isMobile && (
                <div className="r42-row-sub r42-num">
                  现价 {formatPrice(symData.mark_price, hide)} · {oppFamilyText(opp.family)}策略 · 有效期至{' '}
                  {formatShortStamp(opp.expiry_ms)} UTC
                </div>
              )}
            </div>
          </div>

          {!isMobile && (
            <button
              type="button"
              className="r42-btn subtle sm"
              onClick={() => onOpenChart(opp.symbol)}
              data-testid="opp-open-chart-btn"
            >
              <IconCandles size={15} />
              <span>前往 K 线图查看</span>
            </button>
          )}
        </header>

        {/* DECISION-FIRST HERO STRIP: Key Numbers Immediately Above Fold (Zero Prose Wall!) */}
        {!isNoSetup && (
          <div className="r42-opp-hero-strip r42-num" data-testid="opp-decision-strip">
            <div>
              <span>当前标记价</span>
              <strong>{formatPrice(symData.mark_price, hide)}</strong>
            </div>
            <div>
              <span>预估净盈亏比</span>
              <strong className="positive">{opp.net_rr}</strong>
            </div>
            <div className="right">
              <span>入场带状态</span>
              <strong className={`r42-entry-status ${entryPos.tone}`}>{entryPos.shortLabel}</strong>
            </div>
          </div>
        )}

        {/* Compact 1-Line Live Position Exposure Indicator (Never bloats mobile fold!) */}
        {linkedPos && (
          <div className="r42-opp-pos-chip r42-num" data-testid="opp-linked-position">
            <IconShield size={14} />
            <span>
              当前持仓：{baseAsset(linkedPos.symbol)} {sideText(linkedPos.side)} {hide ? '••••' : linkedPos.qty} · 浮盈{' '}
              <strong className={hide ? '' : signedTone(linkedPos.unrealized_pnl_usdt)}>
                {formatMoney(linkedPos.unrealized_pnl_usdt, { hide, currency, signed: true })}
              </strong>{' '}
              · 1R 风险{' '}
              <strong>
                {linkedPos.stop_risk_usdt ? formatMoney(linkedPos.stop_risk_usdt, { hide, currency }) : '未设止损'}
              </strong>
            </span>
          </div>
        )}

        {/* PRIMARY TRADING GEOMETRY IMMEDIATELY VISIBLE */}
        {!isNoSetup ? (
          <PriceGeometryLadder opp={opp} markPrice={symData.mark_price} linkedPos={linkedPos} hide={hide} />
        ) : (
          <div className="r42-unavailable" data-testid="opp-nosetup-block">
            <div className="r42-unavail-head">
              <IconAlert size={16} />
              <strong>当前不构成有效入场机会</strong>
            </div>
            <p>{opp.invalidation_note}</p>
            <details className="r42-disclosure">
              <summary>查看策略诊断参考价位（仅研究参考，非可执行方案）</summary>
              <div style={{ marginTop: 12 }}>
                <PriceGeometryLadder opp={opp} markPrice={symData.mark_price} linkedPos={linkedPos} hide={hide} />
              </div>
            </details>
          </div>
        )}

        {/* Dynamic Fixed-R Sizing Module */}
        {!isNoSetup && renderSizingModule(opp)}

        {/* Supporting Strategy Evidence: Open 2-Col on Desktop, Progressive Disclosure on Mobile! */}
        {isMobile ? (
          <div className="r42-m-opp-accordions">
            <details className="r42-accordion" data-testid="opp-evidence-disclosure">
              <summary>
                <span>准入检查与失效条件</span>
                <IconChevronDown size={14} />
              </summary>
              <div className="r42-accordion-body">
                <p className="r42-row-sub" style={{ marginBottom: 10 }}>
                  {renderThesis(opp)}
                </p>
                <ul className="r42-checklist">
                  {checklist.map((item) => (
                    <li key={item.label} className={item.ok ? 'pass' : 'pending'}>
                      <span className="r42-check-mark" aria-hidden="true">
                        {item.ok ? '✓' : '○'}
                      </span>
                      <div>
                        <strong>{item.label}</strong>
                        <p>{item.detail}</p>
                      </div>
                    </li>
                  ))}
                </ul>
                <div className="r42-inval-line">
                  <strong>失效边界：</strong>
                  <span>{opp.invalidation_note}</span>
                </div>
              </div>
            </details>

            <details className="r42-accordion">
              <summary>
                <span>多周期结构佐证（1D – 5m）</span>
                <IconChevronDown size={14} />
              </summary>
              <div className="r42-accordion-body">
                <div className="r42-mtf-matrix compact">
                  {MATRIX_FRAMES.map((fk) => {
                    const reg = symData.regimes[fk];
                    return (
                      <div key={fk} className="r42-mtf-row static">
                        <div className="r42-mtf-tf">
                          <strong className="r42-num">{fk}</strong>
                          <span>{frameRoleText(fk)}</span>
                        </div>
                        <div className="r42-mtf-state">
                          {reg === 'TREND_UP' ? (
                            <IconArrowUpRight size={14} className="positive" />
                          ) : reg === 'TREND_DOWN' ? (
                            <IconArrowDownRight size={14} className="negative" />
                          ) : (
                            <IconMinus size={14} className="r42-muted-icon" />
                          )}
                          <span
                            className={
                              reg === 'TREND_UP' ? 'positive' : reg === 'TREND_DOWN' ? 'negative' : 'r42-muted-xs'
                            }
                          >
                            {regimeText(reg)}
                          </span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            </details>
          </div>
        ) : (
          <div className="r42-opp-two-col">
            <div className="r42-sub-panel">
              <h3>准入与失效检查</h3>
              <p className="r42-row-sub" style={{ marginBottom: 4 }}>
                {renderThesis(opp)}
              </p>
              <ul className="r42-checklist">
                {checklist.map((item) => (
                  <li key={item.label} className={item.ok ? 'pass' : 'pending'}>
                    <span className="r42-check-mark" aria-hidden="true">
                      {item.ok ? '✓' : '○'}
                    </span>
                    <div>
                      <strong>{item.label}</strong>
                      <p>{item.detail}</p>
                    </div>
                  </li>
                ))}
              </ul>
              <div className="r42-inval-line">
                <strong>失效边界：</strong>
                <span>{opp.invalidation_note}</span>
              </div>
            </div>

            <div className="r42-sub-panel">
              <h3>多周期结构佐证</h3>
              <div className="r42-mtf-matrix compact">
                {MATRIX_FRAMES.map((fk) => {
                  const reg = symData.regimes[fk];
                  return (
                    <div key={fk} className="r42-mtf-row static">
                      <div className="r42-mtf-tf">
                        <strong className="r42-num">{fk}</strong>
                        <span>{frameRoleText(fk)}</span>
                      </div>
                      <div className="r42-mtf-state">
                        {reg === 'TREND_UP' ? (
                          <IconArrowUpRight size={14} className="positive" />
                        ) : reg === 'TREND_DOWN' ? (
                          <IconArrowDownRight size={14} className="negative" />
                        ) : (
                          <IconMinus size={14} className="r42-muted-icon" />
                        )}
                        <span
                          className={
                            reg === 'TREND_UP' ? 'positive' : reg === 'TREND_DOWN' ? 'negative' : 'r42-muted-xs'
                          }
                        >
                          {regimeText(reg)}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        )}
      </article>
    );
  };

  return (
    <div className="r42-stack">
      {isMobile ? (
        mobileDetailOpen ? renderDetail() : renderList()
      ) : (
        <section className="r42-opp-layout" aria-label="交易机会分析中心">
          {renderList()}
          {renderDetail()}
        </section>
      )}
    </div>
  );
}

const ruleNames = {
  tick_size:'价格步长',step_size:'数量步长',min_qty:'最小数量',max_qty:'最大数量',min_notional:'最小名义金额',
  min_price:'最低价',max_price:'最高价',taker_fee_rate:'市价费率',maker_fee_rate:'挂单费率',
};
type LiveOpportunity = Service['data']['opportunities'][number];

function PreviewForm({opp,service,hide}:{opp:LiveOpportunity;service:Service;hide:boolean}) {
  const [rules,setRules] = useState(() => Object.fromEntries(Object.keys(ruleNames).map(k=>
    [k,decimal(opp.rules[k]) === '—' ? '' : decimal(opp.rules[k])])) as PreviewInput['rules']);
  const [qty,setQty] = useState('');
  const [leverage,setLeverage] = useState('');
  const [result,setResult] = useState<Snapshot>();
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState(false);
  const order = opp.hint.profile === 'POST_ONLY_TTL' ? 'POST_ONLY_TTL' : opp.hint.profile === 'TAKER' ? 'MARKET' : 'LIMIT';
  const expired = () => opp.expiry_ms !== undefined && opp.expiry_ms <= Date.now();
  const ready = service.connected && !expired() && opp.freshness_status==='AVAILABLE' && opp.market_status==='ELIGIBLE'
    && opp.direction && opp.revision && [qty,leverage,opp.entry,opp.hard_stop,...Object.values(rules),
      ...opp.targets.flatMap(t=>[t.price,t.fraction])].every(v=>decimal(v)!=='—');
  async function preview() {
    if (!ready || !service.client || !opp.revision || busy || expired()) return;
    setBusy(true);
    setResult(undefined);
    setError(false);
    const input: PreviewInput = {
      intent_id:'preview-'+opp.episode_id.slice(0,100),revision:opp.revision,symbol:opp.symbol,
      side:opp.direction==='LONG'?'BUY':'SELL',order_type:order,quantity:qty,leverage,
      limit_price:order==='MARKET'?null:opp.entry,reference_price:order==='MARKET'?opp.entry:null,
      sl_price:opp.hard_stop,tp_targets:opp.targets.map(({price,fraction})=>({price,fraction})),
      risk_pct:null,rules,use_account:false,maintenance_margin_rate:null,
      exit_policy:{policy_kind:typeof opp.policy==='string'?opp.policy:opp.targets.length?'FIXED_TP_SL':'DYNAMIC_STOP_ONLY',
        has_fixed_tp:!!opp.targets.length,hard_stop_required:true},
      ...(opp.strategy_id!=='—' && {strategy_id:opp.strategy_id}),
      ...(order==='POST_ONLY_TTL' && {ttl_ms:typeof opp.hint.ttl_ms==='number'?opp.hint.ttl_ms:undefined,
        fallback_to_taker:opp.hint.fallback_to_taker===true}),
    };
    try { setResult(await service.client.preview(input)); }
    catch { setError(true); }
    finally { setBusy(false); }
  }
  return <form className="r42-stack" onChange={()=>setResult(undefined)} onSubmit={e=>{e.preventDefault();void preview();}}>
    <p>仅预览 · {label(opp.hint.profile,'限价')} · {opp.targets.length?'固定止盈':'动态出场'}，不会提交订单</p>
    <label>数量<input className="r42-input" inputMode="decimal" disabled={busy} value={qty} onChange={e=>setQty(e.target.value)}/></label>
    <label>杠杆倍数<input className="r42-input" inputMode="decimal" disabled={busy} value={leverage} onChange={e=>setLeverage(e.target.value)}/></label>
    <details><summary>合约规则（请核实并补齐）</summary>
      <div className="r42-ledger-kv">{(Object.keys(ruleNames) as (keyof typeof ruleNames)[]).map(k=>
        <div key={k}><span>{ruleNames[k]}</span><input className="r42-input" inputMode="decimal" aria-label={ruleNames[k]}
          value={rules[k]} disabled={busy} onChange={e=>setRules({...rules,[k]:e.target.value})}/></div>)}</div>
    </details>
    <button className="r42-btn primary" disabled={!ready || busy}>预览方案</button>
    {error && <p>未能获取预览，请核对参数与连接</p>}
    {result && <div className="r42-ledger-kv">
      <strong>{result.valid===true?'预览通过':'预览未通过，请核对交易规则和风险限制'}</strong>
      {!hide && <>
        {list(result.legs).map((leg,i)=><div key={i}><span>{label(leg.role,'委托')}</span><strong>{decimal(leg.quantity)} × {decimal(leg.price ?? leg.stop_price)}</strong></div>)}
        <div><span>预计费用</span><strong>{decimal(result.estimated_fee)}</strong></div>
        <div><span>净盈亏比</span><strong>{decimal(result.estimated_net_rr)}</strong></div>
      </>}
    </div>}
  </form>;
}

export function LiveOpportunitiesView({service,episode,select,onChart,hide,isMobile=false,onRegisterBackHandler,onOverlayChange}:{
  service:Service; episode:string|null; select:(id:string|null)=>void; onChart:(s:UniverseSymbol)=>void; hide:boolean;
  isMobile?:boolean; onRegisterBackHandler?:(handler:(()=>boolean)|null)=>void; onOverlayChange?:(open:boolean)=>void;
}) {
  const rows = service.data.opportunities;
  const selected = episode ? rows.find(o=>o.episode_id===episode) : rows[0];
  useEffect(() => {
    const active = isMobile && !!episode;
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        select(null);
        return true;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, episode, select, onOverlayChange, onRegisterBackHandler]);
  return <>
    <div className="r42-opp-list">
      <div className="r42-opp-list-head"><strong>交易机会</strong></div>
      {rows.map(o=><button key={o.episode_id} className={`r42-opp-item ${selected===o?'active':''}`} onClick={()=>select(o.episode_id)}>
        <div className="r42-opp-item-top"><strong>{o.symbol}{o.direction?' · '+label(o.direction):''}</strong>
          <span>{o.shadow?'影子观察':label(o.market_status)}</span></div>
        <span>{label(o.strategy_id,label(o.family,'策略详情待更新'))} · {label(o.freshness_status)}</span>
      </button>)}
    </div>
    {!selected ? <p>{episode?'该机会已失效或暂无数据':'暂无数据'}</p> :
      <article className="r42-surface r42-opp-detail">
        <header className="r42-opp-head"><strong>{selected.symbol}</strong>
          <button className="r42-btn subtle sm" onClick={()=>onChart(selected.symbol)}>查看 K 线</button></header>
        {selected.shadow && <p className="r42-muted-xs">影子观察仅用于策略对照记录，不进入执行通道</p>}
        <div className="r42-ledger-kv">
          <div><span>参考入场价</span><strong>{selected.entry}</strong></div>
          <div><span>止损价</span><strong>{selected.hard_stop}</strong></div>
          {selected.targets.map(t=><div key={t.label}><span>{t.label}</span><strong>{t.price}</strong></div>)}
        </div>
        <PreviewForm key={selected.episode_id+':'+selected.revision} opp={selected} service={service} hide={hide}/>
      </article>}
  </>;
}
