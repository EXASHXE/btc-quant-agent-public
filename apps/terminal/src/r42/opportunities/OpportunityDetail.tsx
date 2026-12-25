import type { RefObject } from 'react';
import { MARKET_SYMBOLS } from '../../data/fixtures';
import type { DisplayCurrency, FrameKey, OpportunityRecord, UniverseSymbol } from '../../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../../utils/format';
import {
  baseAsset,
  bindingConstraintText,
  formatEntryPositionText,
  formatShortStamp,
  frameRoleText,
  oppFamilyText,
  oppStatusText,
  regimeText,
  sideText,
} from '../helpers';
import {
  AssetIcon,
  IconAlert,
  IconArrowDownRight,
  IconArrowUpRight,
  IconBack,
  IconCandles,
  IconChevronDown,
  IconMinus,
  IconShield,
} from '../Icons';
import type { DerivedAccount, DerivedPosition, DynamicOpportunitySizing } from '../simEngine';
import { PriceGeometryLadder } from './PriceGeometryLadder';

const MATRIX_FRAMES: FrameKey[] = ['1d', '4h', '1h', '15m', '5m'];

type MarketSymbolRow = (typeof MARKET_SYMBOLS)[number];

function buildThesis(opp: OpportunityRecord): string {
  if (opp.market_status === 'ELIGIBLE') {
    return `${baseAsset(opp.symbol)} 处于 1D / 4H / 1H 三周期多头共振趋势中，当前价格已回踩至顺势入场参考带内，止损结构清晰，净盈亏比达 ${opp.net_rr}。`;
  }
  if (opp.market_status === 'WATCH') {
    return `${baseAsset(opp.symbol)} 大周期维持多头结构，但当前价格仍略高于理想回踩带且 15m 触发条件尚未收口；保持观察，不提前追单。`;
  }
  return `${baseAsset(opp.symbol)} 当前 1D 级别处于无方向震荡区间，与 4H 偏空信号冲突，不符合顺势入场前提，系统已阻断执行草案。`;
}

function buildChecklist(
  opp: OpportunityRecord,
  account: DerivedAccount,
  entryPos: ReturnType<typeof formatEntryPositionText>
) {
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
}

function SizingModule({
  opp,
  dynamicSizing,
  riskTier,
  hide,
  currency,
  onChangeRiskTier,
}: {
  opp: OpportunityRecord;
  dynamicSizing: DynamicOpportunitySizing | null;
  riskTier: '2.0' | '3.0' | '4.0';
  hide: boolean;
  currency: DisplayCurrency;
  onChangeRiskTier: (tier: '2.0' | '3.0' | '4.0') => void;
}) {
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
              onClick={() => onChangeRiskTier(tier)}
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
}

function MtfMatrix({ symData }: { symData: MarketSymbolRow }) {
  return (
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
                className={reg === 'TREND_UP' ? 'positive' : reg === 'TREND_DOWN' ? 'negative' : 'r42-muted-xs'}
              >
                {regimeText(reg)}
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function OpportunityDetail({
  mobileDetailRef,
  opp,
  symData,
  linkedPos,
  entryPos,
  account,
  dynamicSizing,
  riskTier,
  hide,
  currency,
  isMobile,
  onChangeRiskTier,
  onBack,
  onOpenChart,
}: {
  mobileDetailRef: RefObject<HTMLElement | null>;
  opp: OpportunityRecord;
  symData: MarketSymbolRow;
  linkedPos?: DerivedPosition;
  entryPos: ReturnType<typeof formatEntryPositionText>;
  account: DerivedAccount;
  dynamicSizing: DynamicOpportunitySizing | null;
  riskTier: '2.0' | '3.0' | '4.0';
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onChangeRiskTier: (tier: '2.0' | '3.0' | '4.0') => void;
  onBack: () => void;
  onOpenChart: (sym: UniverseSymbol) => void;
}) {
  const isNoSetup = opp.market_status === 'NO_SETUP';
  const checklist = buildChecklist(opp, account, entryPos);
  const thesis = buildThesis(opp);

  return (
    <article ref={mobileDetailRef} className="r42-surface r42-opp-detail" data-testid={`opp-detail-${opp.symbol}`}>
      {isMobile && (
        <div className="r42-m-detail-bar">
          <button
            type="button"
            className="r42-btn ghost sm"
            onClick={onBack}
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
      {!isNoSetup && (
        <SizingModule
          opp={opp}
          dynamicSizing={dynamicSizing}
          riskTier={riskTier}
          hide={hide}
          currency={currency}
          onChangeRiskTier={onChangeRiskTier}
        />
      )}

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
                {thesis}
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
              <MtfMatrix symData={symData} />
            </div>
          </details>
        </div>
      ) : (
        <div className="r42-opp-two-col">
          <div className="r42-sub-panel">
            <h3>准入与失效检查</h3>
            <p className="r42-row-sub" style={{ marginBottom: 4 }}>
              {thesis}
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
            <MtfMatrix symData={symData} />
          </div>
        </div>
      )}
    </article>
  );
}
