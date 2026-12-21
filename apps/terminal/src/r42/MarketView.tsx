import { label } from "./labels";
import { frames, symbols } from "../contracts";
import type { Service } from "./session";
import { useEffect, useMemo, useRef, useState } from 'react';
import { getMarketBars, MARKET_SYMBOLS, OPPORTUNITIES } from '../data/fixtures';
import type { DisplayCurrency, FrameKey, UniverseSymbol } from '../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../utils/format';
import type { R42ActionTarget, R42DetailSelection } from './AccountView';
import { MarketCandleChart } from './Charts';
import { useHorizontalTabSwipe } from './gestures';
import {
  baseAsset,
  formatShortStamp,
  frameRoleText,
  oppStatusText,
  regimeShort,
  regimeText,
  sideText,
  type ResolvedTheme,
} from './helpers';
import {
  AssetIcon,
  IconAlert,
  IconArrowDownRight,
  IconArrowUpRight,
  IconChevronDown,
  IconClose,
  IconExpand,
  IconLayers,
  IconMinus,
  IconRefresh,
  IconSearch,
} from './Icons';
import type { DerivedPosition } from './simEngine';

const FRAMES: FrameKey[] = ['5m', '15m', '1h', '4h', '1d'];
const MATRIX_FRAMES: FrameKey[] = ['1d', '4h', '1h', '15m', '5m'];
const MARKET_SYMBOL_IDS: readonly UniverseSymbol[] = MARKET_SYMBOLS.map((m) => m.symbol);

function summarizeAlignment(regimes: Record<FrameKey, 'TREND_UP' | 'TREND_DOWN' | 'RANGE'>): {
  headline: string;
  tone: 'long' | 'short' | 'muted';
} {
  const macro = [regimes['1d'], regimes['4h'], regimes['1h']];
  if (macro.every((r) => r === 'TREND_UP')) {
    return regimes['15m'] === 'TREND_UP'
      ? { headline: '大中小周期多头共振（1D / 4H / 1H / 15m 同向偏多）', tone: 'long' }
      : { headline: '大周期多头对齐（1D / 4H / 1H），短周期 15m 震荡回踩等待触发', tone: 'long' };
  }
  if (macro.every((r) => r === 'TREND_DOWN')) {
    return { headline: '大周期空头共振（1D / 4H / 1H 同步偏空）', tone: 'short' };
  }
  if (regimes['1d'] === 'RANGE' && regimes['4h'] === 'TREND_DOWN') {
    return { headline: '周期分歧：1D 区间震荡与 4H 偏空冲突，不符合顺势准入', tone: 'muted' };
  }
  return { headline: '多周期处于震荡整理阶段，暂无明确顺势共振方向', tone: 'muted' };
}

function RegimeArrow({ regime, size = 14 }: { regime: 'TREND_UP' | 'TREND_DOWN' | 'RANGE'; size?: number }) {
  if (regime === 'TREND_UP') return <IconArrowUpRight size={size} className="positive" />;
  if (regime === 'TREND_DOWN') return <IconArrowDownRight size={size} className="negative" />;
  return <IconMinus size={size} className="r42-muted-icon" />;
}

function MarketPosition({pos,hide,currency,onSelectDetail,onManage,mobile=false}: {
  pos:DerivedPosition; hide:boolean; currency:DisplayCurrency; mobile?:boolean;
  onSelectDetail:(sel:R42DetailSelection)=>void; onManage:(target:R42ActionTarget)=>void;
}) {
  const money=(v:string|null)=>v===null?'—':formatMoney(v,{hide,currency});
  return <div className={'r42-surface r42-side-card '+(mobile?'r42-market-pos-mobile':'')} data-testid="market-active-position">
    <div className="r42-section-head">
      <div className="r42-sym-line"><h3>当前持仓</h3><span className={'r42-pill '+(pos.side==='LONG'?'long':'short')}>{sideText(pos.side)} {pos.leverage}x</span></div>
      <button type="button" className="r42-link-btn" onClick={()=>onSelectDetail({kind:'position',positionId:pos.position_id})}>盈亏分析</button>
    </div>
    <div className="r42-market-pos-meta">{pos.margin_mode==='ISOLATED'?'逐仓':'全仓'} · 持仓 {pos.duration_label}</div>
    <div className="r42-market-pos-hero r42-num">
      <div><small>未实现盈亏 ({currency})</small><strong className={hide?'':signedTone(pos.unrealized_pnl_usdt)}>{formatMoney(pos.unrealized_pnl_usdt,{hide,currency,signed:true})}</strong></div>
      <div className="r42-market-roi"><small>保证金 ROI</small><strong className={hide?'':signedTone(pos.roi_margin_pct)}>{formatPct(pos.roi_margin_pct,hide,true)}</strong></div>
    </div>
    <div className="r42-market-pos-grid r42-num">
      <div><span>持仓数量</span><strong>{hide?'••••':pos.qty} {baseAsset(pos.symbol)}</strong></div>
      <div><span>名义敞口 ({currency})</span><strong>{money(pos.notional_usdt)}</strong></div>
      <div><span>开仓均价</span><strong>{formatPrice(pos.entry_price,hide)}</strong></div>
      <div><span>标记价格</span><strong>{formatPrice(pos.mark_price,hide)}</strong></div>
      <div><span>保证金 ({currency})</span><strong>{money(pos.margin_usdt)}</strong></div>
      <div><span>预估强平价</span><strong className="r42-warn-text">{pos.liquidation_price?formatPrice(pos.liquidation_price,hide):'—'}</strong></div>
    </div>
    <div className="r42-market-protection r42-num">
      <div><span>保护止损 SL</span><strong className={pos.sl_price?'':'r42-warn-text'}>{pos.sl_price?formatPrice(pos.sl_price,hide):'未设置'}</strong></div>
      {pos.tp_targets.length?pos.tp_targets.map((t,i)=><div key={i}><span>止盈 TP{i+1}</span><strong>{formatPrice(t.price,hide)}</strong></div>):<div><span>止盈 TP</span><strong>未设置</strong></div>}
      <div><span>止损风险 ({currency})</span><strong className={pos.stop_risk_status==='BOUNDED'?'':'r42-warn-text'}>{pos.stop_risk_usdt===null?'未受保护':money(pos.stop_risk_usdt)}</strong></div>
    </div>
    <div className="r42-pos-card-btns cols-2" style={{marginTop:12}}>
      <button type="button" className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`} onClick={()=>onManage({action:'SET_TP_SL',positionId:pos.position_id})}>止盈止损</button>
      <button type="button" className="r42-btn danger-soft sm" onClick={()=>onManage({action:'CLOSE_POSITION',positionId:pos.position_id})}>平仓</button>
    </div>
  </div>;
}

export function MarketView({
  symbol,
  onSelectSymbol,
  positions,
  theme,
  hide,
  currency,
  isMobile,
  onSelectDetail,
  onManage,
  onOpenOpportunity,
  onRegisterBackHandler,
  onOverlayChange,
}: {
  symbol: UniverseSymbol;
  onSelectSymbol: (sym: UniverseSymbol) => void;
  positions: DerivedPosition[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onOpenOpportunity: (sym: UniverseSymbol) => void;
  onRegisterBackHandler?: (handler: (() => boolean) | null) => void;
  onOverlayChange?: (open: boolean) => void;
}) {
  const [frame, setFrame] = useState<FrameKey>('1h');
  const [showStrategy, setShowStrategy] = useState(true);
  const [showPosition, setShowPosition] = useState(true);
  const [viewScope, setViewScope] = useState<'market' | 'plan'>('market');
  const [expanded, setExpanded] = useState(false);
  const [resetNonce, setResetNonce] = useState(0);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [layerSheetOpen, setLayerSheetOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState('');
  const [symDir, setSymDir] = useState<'left' | 'right' | null>(null);
  const mobileMarketRef = useRef<HTMLDivElement>(null);
  const mobileMarketStageRef = useRef<HTMLDivElement>(null);

  const changeSymbol = (next: UniverseSymbol, dir?: 'left' | 'right') => {
    if (next === symbol) return;
    setSymDir(
      dir ?? (MARKET_SYMBOL_IDS.indexOf(next) > MARKET_SYMBOL_IDS.indexOf(symbol) ? 'left' : 'right')
    );
    onSelectSymbol(next);
  };

  useHorizontalTabSwipe({
    enabled: isMobile && !pickerOpen && !layerSheetOpen,
    tabs: MARKET_SYMBOL_IDS,
    activeTab: symbol,
    containerRef: mobileMarketRef,
    stageRef: mobileMarketStageRef,
    onChangeTab: (next, dir) => {
      setSymDir(dir);
      onSelectSymbol(next);
    },
  });

  useEffect(() => {
    if (!pickerOpen && !layerSheetOpen) return undefined;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPickerOpen(false);
        setLayerSheetOpen(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [pickerOpen, layerSheetOpen]);

  useEffect(() => {
    const active = isMobile && (pickerOpen || layerSheetOpen || expanded);
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        if (pickerOpen) {
          setPickerOpen(false);
          return true;
        }
        if (layerSheetOpen) {
          setLayerSheetOpen(false);
          return true;
        }
        if (expanded) {
          setExpanded(false);
          return true;
        }
        return false;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, pickerOpen, layerSheetOpen, expanded, onOverlayChange, onRegisterBackHandler]);

  const activeSym = MARKET_SYMBOLS.find((m) => m.symbol === symbol) ?? MARKET_SYMBOLS[0];
  const activePos = positions.find((p) => p.symbol === symbol);
  const activeOpp = OPPORTUNITIES.find((o) => o.symbol === symbol);
  const bars = useMemo(() => getMarketBars(symbol, frame), [symbol, frame]);
  const alignment = summarizeAlignment(activeSym.regimes);

  const strategyGeometry = useMemo(() => {
    if (!activeOpp) return undefined;
    return {
      entry_low: activeOpp.entry_low,
      entry_high: activeOpp.entry_high,
      hard_stop: activeOpp.hard_stop,
      targets: activeOpp.targets.map((t) => ({ label: t.label, price: t.price })),
    };
  }, [activeOpp]);

  const positionOverlay = useMemo(() => {
    if (!activePos) return undefined;
    return {
      entry_price: activePos.entry_price,
      sl_price: activePos.sl_price,
      tp_targets: activePos.tp_targets.map((t) => ({ price: t.price })),
      side: activePos.side,
    };
  }, [activePos]);

  const coreSymbols = MARKET_SYMBOLS.filter((m) => !m.opt_in);
  const optInSymbols = MARKET_SYMBOLS.filter((m) => m.opt_in);
  const activeLayerCount =
    (showStrategy && strategyGeometry ? 1 : 0) + (showPosition && positionOverlay ? 1 : 0);

  const filteredPickerSymbols = useMemo(() => {
    const q = pickerQuery.trim().toUpperCase();
    if (!q) return MARKET_SYMBOLS;
    return MARKET_SYMBOLS.filter((m) => m.symbol.includes(q));
  }, [pickerQuery]);

  return (
    <div className="r42-stack">
      {/* ====================================================================
          DESKTOP WORKSTATION vs COMPACT CHART-FIRST MOBILE WORKSTATION (Sec 3.4)
         ==================================================================== */}
      {!isMobile ? (
        <>
          <section className="r42-ticker-strip" aria-label="交易标的切换">
            <div className="r42-ticker-group">
              {coreSymbols.map((m) => {
                const hasPos = positions.some((p) => p.symbol === m.symbol);
                return (
                  <button
                    key={m.symbol}
                    type="button"
                    className={`r42-ticker-item ${m.symbol === symbol ? 'active' : ''}`}
                    onClick={() => changeSymbol(m.symbol)}
                    data-testid={`market-sym-${m.symbol}`}
                  >
                    <AssetIcon symbol={m.symbol} size={22} />
                    <div className="r42-ticker-meta r42-num">
                      <div className="r42-sym-line">
                        <strong>{baseAsset(m.symbol)}</strong>
                        {hasPos && <span className="r42-dot accent" title="持有仓位" />}
                      </div>
                      <div className="r42-ticker-price">
                        <span>{formatPrice(m.mark_price, hide)}</span>
                        <em className={signedTone(m.change_24h_pct)}>{formatPct(m.change_24h_pct, false)}</em>
                      </div>
                    </div>
                  </button>
                );
              })}
            </div>
            <div className="r42-ticker-divider" aria-hidden="true" />
            <div className="r42-ticker-group">
              <span className="r42-ticker-group-label">观察池</span>
              {optInSymbols.map((m) => (
                <button
                  key={m.symbol}
                  type="button"
                  className={`r42-ticker-item ${m.symbol === symbol ? 'active' : ''}`}
                  onClick={() => changeSymbol(m.symbol)}
                  data-testid={`market-sym-${m.symbol}`}
                >
                  <AssetIcon symbol={m.symbol} size={20} />
                  <div className="r42-ticker-meta r42-num">
                    <div className="r42-sym-line">
                      <strong>{baseAsset(m.symbol)}</strong>
                      {m.freshness_status === 'STALE' && <span className="r42-pill warn xs">陈旧</span>}
                    </div>
                    <div className="r42-ticker-price">
                      <span>{formatPrice(m.mark_price, hide)}</span>
                      <em className={signedTone(m.change_24h_pct)}>{formatPct(m.change_24h_pct, false)}</em>
                    </div>
                  </div>
                </button>
              ))}
            </div>
          </section>

          {activeSym.freshness_status === 'STALE' && (
            <div className="r42-guard-banner warn" data-testid="market-stale-banner">
              <div className="r42-guard-row">
                <IconAlert size={15} />
                <span>
                  {baseAsset(activeSym.symbol)} 行情快照已延迟（更新于 {formatShortStamp(activeSym.as_of_ms)} UTC），仅供参考，不用于实时触发判断。
                </span>
              </div>
            </div>
          )}

          <section className={`r42-market-grid ${expanded ? 'expanded' : ''}`}>
            <div className="r42-surface r42-market-chart-panel">
              <div className="r42-market-telemetry r42-num">
                <div className="r42-telemetry-main">
                  <AssetIcon symbol={activeSym.symbol} size={28} />
                  <div>
                    <div className="r42-sym-line">
                      <strong style={{ fontSize: 16 }}>{baseAsset(activeSym.symbol)} / USDT 永续</strong>
                      {activeSym.opt_in && <span className="r42-sub-tag">观察池</span>}
                    </div>
                    <div className="r42-row-sub">标记价格快照 · {formatShortStamp(activeSym.as_of_ms)} UTC</div>
                  </div>
                  <div className="r42-mark-price">
                    <strong>{formatPrice(activeSym.mark_price, hide)}</strong>
                    <span className={signedTone(activeSym.change_24h_pct)}>
                      {formatPct(activeSym.change_24h_pct, false)}
                    </span>
                  </div>
                </div>

                <div className="r42-telemetry-stats">
                  <div>
                    <span>资金费率</span>
                    <strong>{activeSym.funding_rate}</strong>
                  </div>
                  <div>
                    <span>持仓量 OI</span>
                    <strong>{activeSym.open_interest}</strong>
                  </div>
                  <div>
                    <span>盘口价差</span>
                    <strong>{activeSym.spread_bps} bps</strong>
                  </div>
                  <div>
                    <span>行情状态</span>
                    <strong className={activeSym.freshness_status === 'STALE' ? 'r42-warn-text' : 'positive'}>
                      {activeSym.freshness_status === 'STALE' ? '数据陈旧' : '正常'}
                    </strong>
                  </div>
                </div>
              </div>

              <div className="r42-chart-controls">
                <div className="r42-periods" role="group" aria-label="K线周期">
                  {FRAMES.map((f) => (
                    <button
                      key={f}
                      type="button"
                      className={`r42-period-btn ${frame === f ? 'active' : ''}`}
                      onClick={() => setFrame(f)}
                      data-testid={`frame-btn-${f}`}
                    >
                      {f}
                    </button>
                  ))}
                </div>

                <div className="r42-layer-toggles">
                  {strategyGeometry && (
                    <button
                      type="button"
                      className={`r42-toggle-pill ${showStrategy ? 'active' : ''}`}
                      onClick={() => setShowStrategy((v) => !v)}
                      data-testid="toggle-strategy-overlay"
                    >
                      <i className="r42-swatch strategy" />
                      <span>趋势策略带</span>
                    </button>
                  )}
                  {positionOverlay && (
                    <button
                      type="button"
                      className={`r42-toggle-pill ${showPosition ? 'active' : ''}`}
                      onClick={() => setShowPosition((v) => !v)}
                      data-testid="toggle-position-overlay"
                    >
                      <i className="r42-swatch position" />
                      <span>我的持仓</span>
                    </button>
                  )}
                  {(strategyGeometry || positionOverlay) && (
                    <button
                      type="button"
                      className={`r42-toggle-pill ${viewScope === 'plan' ? 'active' : ''}`}
                      onClick={() => setViewScope((v) => (v === 'market' ? 'plan' : 'market'))}
                      data-testid="toggle-view-scope"
                    >
                      <span>{viewScope === 'plan' ? '视图: 完整策略' : '视图: 聚焦行情'}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="r42-icon-btn sm"
                    onClick={() => setResetNonce((n) => n + 1)}
                    aria-label="重置图表缩放"
                    title="重置图表缩放"
                  >
                    <IconRefresh size={14} />
                  </button>
                  <button
                    type="button"
                    className={`r42-icon-btn sm ${expanded ? 'active' : ''}`}
                    onClick={() => setExpanded((v) => !v)}
                    aria-label={expanded ? '退出宽屏图表' : '展开宽屏图表'}
                    title={expanded ? '退出宽屏' : '宽屏图表'}
                    data-testid="toggle-chart-expand"
                  >
                    <IconExpand size={14} />
                  </button>
                </div>
              </div>

              <MarketCandleChart
                bars={bars}
                strategyGeometry={strategyGeometry}
                positionOverlay={positionOverlay}
                showStrategy={showStrategy}
                showPosition={showPosition}
                viewScope={viewScope}
                theme={theme}
                height={expanded ? 560 : 448}
                resetNonce={resetNonce}
              />
            </div>

            <div className="r42-market-rail">
              <div className="r42-surface r42-mtf-card">
                <div className="r42-section-head">
                  <h3>多周期结构对齐</h3>
                  <span className={`r42-pill ${alignment.tone}`}>
                    {alignment.tone === 'long' ? '偏多共振' : alignment.tone === 'short' ? '偏空共振' : '震荡分歧'}
                  </span>
                </div>
                <p className="r42-mtf-summary">{alignment.headline}</p>

                <div className="r42-mtf-matrix" role="list" aria-label="多周期趋势矩阵">
                  {MATRIX_FRAMES.map((fk) => {
                    const reg = activeSym.regimes[fk];
                    return (
                      <button
                        key={fk}
                        type="button"
                        className={`r42-mtf-row ${frame === fk ? 'active' : ''}`}
                        onClick={() => setFrame(fk)}
                        data-testid={`mtf-row-${fk}`}
                      >
                        <div className="r42-mtf-tf">
                          <strong className="r42-num">{fk}</strong>
                          <span>{frameRoleText(fk)}</span>
                        </div>
                        <div className="r42-mtf-state">
                          <RegimeArrow regime={reg} />
                          <span
                            className={
                              reg === 'TREND_UP' ? 'positive' : reg === 'TREND_DOWN' ? 'negative' : 'r42-muted-xs'
                            }
                          >
                            {regimeText(reg)}
                          </span>
                        </div>
                      </button>
                    );
                  })}
                </div>
                <div className="r42-muted-xs" style={{ marginTop: 8 }}>
                  点击任意周期即可同步切换主图 K 线。
                </div>
              </div>

              {activePos && <MarketPosition pos={activePos} hide={hide} currency={currency} onSelectDetail={onSelectDetail} onManage={onManage} />}

              {activeOpp && (
                <div className="r42-surface-quiet r42-side-card">
                  <div className="r42-section-head">
                    <h3>趋势策略结构</h3>
                    <span
                      className={`r42-pill ${
                        activeOpp.market_status === 'ELIGIBLE'
                          ? 'status-eligible'
                          : activeOpp.market_status === 'WATCH'
                          ? 'status-watch'
                          : 'status-none'
                      }`}
                    >
                      {oppStatusText(activeOpp.market_status)}
                    </span>
                  </div>
                  {activeOpp.market_status === 'NO_SETUP' ? (
                    <p className="r42-row-sub" style={{ marginTop: 6 }}>
                      当前周期结构冲突（1D 震荡），暂不构成顺势入场机会。
                    </p>
                  ) : (
                    <div className="r42-ledger-kv compact r42-num" style={{ marginTop: 6 }}>
                      <div>
                        <span>入场参考带</span>
                        <strong>
                          {formatPrice(activeOpp.entry_low, hide)} – {formatPrice(activeOpp.entry_high, hide)}
                        </strong>
                      </div>
                      <div>
                        <span>失效止损 / 净盈亏比</span>
                        <strong>
                          {formatPrice(activeOpp.hard_stop, hide)} · {activeOpp.net_rr}
                        </strong>
                      </div>
                    </div>
                  )}
                  <button
                    type="button"
                    className="r42-btn subtle sm"
                    style={{ width: '100%', marginTop: 12 }}
                    onClick={() => onOpenOpportunity(activeOpp.symbol)}
                  >
                    前往机会中心深度审查
                  </button>
                </div>
              )}
            </div>
          </section>
        </>
      ) : (
        /* ====================================================================
           MOBILE CHART-FIRST WORKSTATION (Ultra-Compact Header + Unified Layer Button)
           ==================================================================== */
        <div ref={mobileMarketRef} className="r42-m-market">
          <div
            key={symbol}
            ref={mobileMarketStageRef}
            className={`r42-tab-stage ${symDir === 'left' ? 'enter-from-right' : symDir === 'right' ? 'enter-from-left' : ''}`}
          >
          {/* Compact 1-Row Instrument & Mark Bar */}
          <section className="r42-m-sym-bar" aria-label="当前市场标的">
            <button
              type="button"
              className="r42-m-sym-picker"
              onClick={() => setPickerOpen(true)}
              data-testid="mobile-symbol-picker-btn"
            >
              <AssetIcon symbol={activeSym.symbol} size={24} />
              <div style={{ textAlign: 'left' }}>
                <div className="r42-sym-line">
                  <strong style={{ fontSize: 15 }}>{baseAsset(activeSym.symbol)}/USDT</strong>
                  <IconChevronDown size={13} />
                  {activeSym.opt_in && <span className="r42-pill muted xs">观察</span>}
                  {activeSym.freshness_status === 'STALE' && <span className="r42-pill warn xs">陈旧</span>}
                </div>
                <div className="r42-muted-xs r42-num">
                  费率 {activeSym.funding_rate} · 价差 {activeSym.spread_bps}bps
                </div>
              </div>
            </button>
            <div className="right r42-num">
              <div style={{ fontSize: 16, fontWeight: 700, lineHeight: 1.15 }}>
                {formatPrice(activeSym.mark_price, hide)}
              </div>
              <div className={signedTone(activeSym.change_24h_pct)} style={{ fontSize: 11, fontWeight: 600 }}>
                {formatPct(activeSym.change_24h_pct, false)}
              </div>
            </div>
          </section>

          {activeSym.freshness_status === 'STALE' && (
            <div className="r42-guard-banner warn compact" data-testid="market-stale-banner">
              <div className="r42-guard-row">
                <IconAlert size={14} />
                <span>{baseAsset(activeSym.symbol)} 行情快照延迟（{formatShortStamp(activeSym.as_of_ms)} UTC）</span>
              </div>
            </div>
          )}

          {/* Edge-Efficient Chart Container: Single Consolidated Toolbar + Tall Canvas */}
          <section className="r42-surface r42-m-chart-shell" data-testid="mobile-chart-shell">
            <div className="r42-m-chart-toolbar">
              <div className="r42-periods compact" role="group" aria-label="K线周期">
                {FRAMES.map((f) => (
                  <button
                    key={f}
                    type="button"
                    className={`r42-period-btn ${frame === f ? 'active' : ''}`}
                    onClick={() => setFrame(f)}
                    data-testid={`frame-btn-${f}`}
                  >
                    {f}
                  </button>
                ))}
              </div>

              <div className="r42-m-chart-tools">
                <button
                  type="button"
                  className={`r42-m-layer-btn ${activeLayerCount > 0 ? 'active' : ''}`}
                  onClick={() => setLayerSheetOpen(true)}
                  aria-label="管理图表叠加图层与视野"
                  data-testid="mobile-layer-btn"
                >
                  <IconLayers size={14} />
                  <span>图层</span>
                  {activeLayerCount > 0 && <em className="r42-num">{activeLayerCount}</em>}
                </button>
                <button
                  type="button"
                  className={`r42-icon-btn sm ${expanded ? 'active' : ''}`}
                  onClick={() => setExpanded((v) => !v)}
                  aria-label={expanded ? '恢复标准高度' : '放大 K 线高度'}
                  data-testid="mobile-fullscreen-chart-btn"
                >
                  <IconExpand size={14} />
                </button>
              </div>
            </div>

            <MarketCandleChart
              bars={bars}
              strategyGeometry={strategyGeometry}
              positionOverlay={positionOverlay}
              showStrategy={showStrategy}
              showPosition={showPosition}
              viewScope={viewScope}
              theme={theme}
              height={expanded ? 500 : 392}
              resetNonce={resetNonce}
              compactOverlay
            />
          </section>

          {/* Compact 5-Timeframe Interactive Summary Strip (Replaces giant stacked card!) */}
          <section className="r42-surface r42-m-mtf-strip" aria-label="五周期结构速览">
            <div className="r42-m-mtf-grid">
              {MATRIX_FRAMES.map((fk) => {
                const reg = activeSym.regimes[fk];
                return (
                  <button
                    key={fk}
                    type="button"
                    className={`r42-m-mtf-cell ${frame === fk ? 'active' : ''}`}
                    onClick={() => setFrame(fk)}
                    data-testid={`m-mtf-${fk}`}
                  >
                    <strong className="r42-num">{fk}</strong>
                    <span className={reg === 'TREND_UP' ? 'positive' : reg === 'TREND_DOWN' ? 'negative' : 'r42-muted-xs'}>
                      <RegimeArrow regime={reg} size={11} />
                      {regimeShort(reg)}
                    </span>
                  </button>
                );
              })}
            </div>

            <details className="r42-m-mtf-disclosure">
              <summary>
                <span>{alignment.headline}</span>
                <IconChevronDown size={13} />
              </summary>
              <div className="r42-m-mtf-body">
                {activeOpp && (
                  <button
                    type="button"
                    className="r42-btn subtle sm"
                    style={{ width: '100%' }}
                    onClick={() => onOpenOpportunity(activeOpp.symbol)}
                  >
                    查看 {baseAsset(activeOpp.symbol)} 趋势机会详情（{oppStatusText(activeOpp.market_status)}）
                  </button>
                )}
              </div>
            </details>
            {activePos && <MarketPosition mobile pos={activePos} hide={hide} currency={currency} onSelectDetail={onSelectDetail} onManage={onManage} />}

          </section>
          </div>
        </div>
      )}

      {/* MOBILE SEARCHABLE INSTRUMENT SELECTOR BOTTOM SHEET */}
      {isMobile && pickerOpen && (
        <div
          className="r42-overlay is-sheet"
          role="dialog"
          aria-modal="true"
          aria-label="选择交易合约"
          onClick={(e) => {
            if (e.target === e.currentTarget) setPickerOpen(false);
          }}
        >
          <div className="r42-sheet-panel" data-testid="mobile-symbol-sheet">
            <div className="r42-sheet-handle" aria-hidden="true" />
            <header className="r42-drawer-head">
              <strong>选择交易合约</strong>
              <button type="button" className="r42-icon-btn" onClick={() => setPickerOpen(false)} aria-label="关闭">
                <IconClose size={16} />
              </button>
            </header>
            <div className="r42-drawer-body">
              <label className="r42-search" style={{ width: '100%' }}>
                <IconSearch size={14} />
                <input
                  type="search"
                  placeholder="搜索 BTC / ETH / SOL / HYPE / LINK…"
                  aria-label="搜索合约"
                  value={pickerQuery}
                  onChange={(e) => setPickerQuery(e.target.value)}
                  data-testid="mobile-symbol-search"
                />
              </label>

              <div className="r42-picker-list">
                {filteredPickerSymbols.map((m) => {
                  const pos = positions.find((p) => p.symbol === m.symbol);
                  const isActive = m.symbol === symbol;
                  return (
                    <button
                      key={m.symbol}
                      type="button"
                      className={`r42-picker-row ${isActive ? 'active' : ''}`}
                      onClick={() => {
                        changeSymbol(m.symbol);
                        setPickerOpen(false);
                        setPickerQuery('');
                      }}
                      data-testid={`picker-opt-${m.symbol}`}
                    >
                      <div className="r42-sym-cell">
                        <AssetIcon symbol={m.symbol} size={28} />
                        <div style={{ textAlign: 'left' }}>
                          <div className="r42-sym-line">
                            <strong>{baseAsset(m.symbol)} / USDT</strong>
                            {m.opt_in && <span className="r42-sub-tag">观察池</span>}
                            {pos && <span className="r42-pill accent xs">持仓中</span>}
                            {m.freshness_status === 'STALE' && <span className="r42-pill warn xs">陈旧</span>}
                          </div>
                          <div className="r42-row-sub">
                            1D {regimeText(m.regimes['1d'])} · 4H {regimeText(m.regimes['4h'])}
                          </div>
                        </div>
                      </div>
                      <div className="right r42-num">
                        <strong>{formatPrice(m.mark_price, hide)}</strong>
                        <div className={`r42-row-sub ${signedTone(m.change_24h_pct)}`}>
                          {formatPct(m.change_24h_pct, false)}
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* MOBILE UNIFIED CHART LAYER & VIEWPORT CONTROL SHEET */}
      {isMobile && layerSheetOpen && (
        <div
          className="r42-overlay is-sheet"
          role="dialog"
          aria-modal="true"
          aria-label="图表叠加图层与视野控制"
          onClick={(e) => {
            if (e.target === e.currentTarget) setLayerSheetOpen(false);
          }}
        >
          <div className="r42-sheet-panel" data-testid="mobile-layer-sheet">
            <div className="r42-sheet-handle" aria-hidden="true" />
            <header className="r42-drawer-head">
              <strong>图表图层与纵轴视野</strong>
              <button type="button" className="r42-icon-btn" onClick={() => setLayerSheetOpen(false)} aria-label="关闭">
                <IconClose size={16} />
              </button>
            </header>
            <div className="r42-drawer-body">
              <div className="r42-layer-sheet-list">
                {strategyGeometry && (
                  <button
                    type="button"
                    className={`r42-layer-row ${showStrategy ? 'active' : ''}`}
                    onClick={() => setShowStrategy((v) => !v)}
                    data-testid="sheet-toggle-strategy"
                  >
                    <div>
                      <strong>趋势策略入场带与目标</strong>
                      <div className="r42-row-sub">半透明入场区间 + 虚线止损/止盈参考</div>
                    </div>
                    <span className={`r42-pill ${showStrategy ? 'accent' : 'muted'}`}>
                      {showStrategy ? '已开启' : '已隐藏'}
                    </span>
                  </button>
                )}

                {positionOverlay && (
                  <button
                    type="button"
                    className={`r42-layer-row ${showPosition ? 'active' : ''}`}
                    onClick={() => setShowPosition((v) => !v)}
                    data-testid="sheet-toggle-position"
                  >
                    <div>
                      <strong>当前实持仓与保护单</strong>
                      <div className="r42-row-sub">实线开仓均价、保护止损与止盈价位</div>
                    </div>
                    <span className={`r42-pill ${showPosition ? 'accent' : 'muted'}`}>
                      {showPosition ? '已开启' : '已隐藏'}
                    </span>
                  </button>
                )}

                <div className="r42-field">
                  <div className="r42-field-head">
                    <span>纵轴价格视野</span>
                  </div>
                  <div className="r42-segmented">
                    <button
                      type="button"
                      className={viewScope === 'market' ? 'active' : ''}
                      onClick={() => setViewScope('market')}
                      data-testid="sheet-scope-market"
                    >
                      聚焦近期行情
                    </button>
                    <button
                      type="button"
                      className={viewScope === 'plan' ? 'active' : ''}
                      onClick={() => setViewScope('plan')}
                      data-testid="sheet-scope-plan"
                    >
                      展示完整策略
                    </button>
                  </div>
                </div>

                <button
                  type="button"
                  className="r42-btn subtle"
                  style={{ width: '100%' }}
                  onClick={() => {
                    setResetNonce((n) => n + 1);
                    setLayerSheetOpen(false);
                  }}
                >
                  <IconRefresh size={14} />
                  <span>重置 K 线缩放与时间轴</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export function LiveMarketView({service,symbol,select,theme,frame,setFrame,mobile}: {
  service:Service; symbol:UniverseSymbol; select:(s:UniverseSymbol)=>void; theme:ResolvedTheme;
  frame:FrameKey; setFrame:(f:FrameKey)=>void; mobile:boolean;
}) {
  const [symDir, setSymDir] = useState<'left' | 'right' | null>(null);
  const liveMarketRef = useRef<HTMLElement>(null);
  const liveMarketStageRef = useRef<HTMLDivElement>(null);
  const changeLiveSymbol = (next: UniverseSymbol, dir?: 'left' | 'right') => {
    if (next === symbol) return;
    setSymDir(dir ?? (symbols.indexOf(next) > symbols.indexOf(symbol) ? 'left' : 'right'));
    select(next);
  };
  useHorizontalTabSwipe({
    enabled: mobile,
    tabs: symbols,
    activeTab: symbol,
    containerRef: liveMarketRef,
    stageRef: liveMarketStageRef,
    onChangeTab: (next, dir) => {
      setSymDir(dir);
      select(next);
    },
  });
  const row = service.data.market.find(m=>m.symbol===symbol);
  return <section ref={liveMarketRef} className="r42-surface r42-market-chart-panel">
    <div
      key={symbol}
      ref={liveMarketStageRef}
      className={`r42-tab-stage ${symDir === 'left' ? 'enter-from-right' : symDir === 'right' ? 'enter-from-left' : ''}`}
    >
      <div className="r42-section-head">
        <select className="r42-input" aria-label="交易合约" value={symbol} onChange={e=>changeLiveSymbol(e.target.value as UniverseSymbol)}>
          {symbols.map(s=><option key={s}>{s}</option>)}
        </select>
        <span className="r42-sub-tag">{label(row?.freshness_status)}</span>
      </div>
      {row && <div className="r42-ledger-kv compact r42-num">
        <div><span>标记价</span><strong>{row.mark_price}</strong></div>
        <div><span>资金费率</span><strong>{row.funding_rate}</strong></div>
        <div><span>持仓量</span><strong>{row.open_interest}</strong></div>
        <div><span>价差（bps）</span><strong>{row.spread_bps}</strong></div>
      </div>}
      <div className="r42-segmented" aria-label="K 线周期">{frames.map(f=>
        <button className={f===frame?'active':''} key={f} onClick={()=>setFrame(f)}>{f}</button>)}</div>
      {service.bars.length ? <MarketCandleChart bars={service.bars} showStrategy={false} showPosition={false}
        viewScope="market" theme={theme} height={mobile?330:460}/> : <p>暂无已收盘的 K 线数据</p>}
    </div>
  </section>;
}
