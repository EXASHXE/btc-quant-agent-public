import type { RefObject } from 'react';
import { MARKET_SYMBOLS } from '../../data/fixtures';
import type { DisplayCurrency, FrameKey, OpportunityRecord, PriceBar, UniverseSymbol } from '../../types/terminal';
import { formatPct, formatPrice, signedTone } from '../../utils/format';
import type { R42ActionTarget, R42DetailSelection } from '../AccountView';
import { MarketCandleChart } from '../Charts';
import {
  baseAsset,
  formatShortStamp,
  oppStatusText,
  regimeShort,
  regimeText,
  type ResolvedTheme,
} from '../helpers';
import {
  AssetIcon,
  IconAlert,
  IconChevronDown,
  IconClose,
  IconExpand,
  IconLayers,
  IconRefresh,
  IconSearch,
} from '../Icons';
import type { DerivedPosition } from '../simEngine';
import { FRAMES, MATRIX_FRAMES, MarketPosition, RegimeArrow } from './shared';

type MarketSymbolRow = (typeof MARKET_SYMBOLS)[number];

export function MobileMarketView({
  mobileMarketRef,
  mobileMarketStageRef,
  symbol,
  symDir,
  activeSym,
  activePos,
  activeOpp,
  bars,
  alignment,
  strategyGeometry,
  positionOverlay,
  frame,
  showStrategy,
  showPosition,
  viewScope,
  expanded,
  activeLayerCount,
  resetNonce,
  theme,
  hide,
  currency,
  onOpenPicker,
  onOpenLayers,
  onChangeFrame,
  onToggleExpand,
  onSelectDetail,
  onManage,
  onOpenOpportunity,
}: {
  mobileMarketRef: RefObject<HTMLDivElement | null>;
  mobileMarketStageRef: RefObject<HTMLDivElement | null>;
  symbol: UniverseSymbol;
  symDir: 'left' | 'right' | null;
  activeSym: MarketSymbolRow;
  activePos?: DerivedPosition;
  activeOpp?: OpportunityRecord;
  bars: PriceBar[];
  alignment: { headline: string; tone: 'long' | 'short' | 'muted' };
  strategyGeometry?: {
    entry_low: string;
    entry_high: string;
    hard_stop: string;
    targets: { label: string; price: string }[];
  };
  positionOverlay?: {
    entry_price: string;
    sl_price: string | null;
    tp_targets: { price: string }[];
    side: 'LONG' | 'SHORT';
  };
  frame: FrameKey;
  showStrategy: boolean;
  showPosition: boolean;
  viewScope: 'market' | 'plan';
  expanded: boolean;
  activeLayerCount: number;
  resetNonce: number;
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  onOpenPicker: () => void;
  onOpenLayers: () => void;
  onChangeFrame: (f: FrameKey) => void;
  onToggleExpand: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onOpenOpportunity: (sym: UniverseSymbol) => void;
}) {
  return (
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
            onClick={onOpenPicker}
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
                  onClick={() => onChangeFrame(f)}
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
                onClick={onOpenLayers}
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
                onClick={onToggleExpand}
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
                  onClick={() => onChangeFrame(fk)}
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
          {activePos && (
            <MarketPosition
              mobile
              pos={activePos}
              hide={hide}
              currency={currency}
              onSelectDetail={onSelectDetail}
              onManage={onManage}
            />
          )}
        </section>
      </div>
    </div>
  );
}

export function MobileSymbolPickerSheet({
  symbol,
  pickerQuery,
  filteredPickerSymbols,
  positions,
  hide,
  onChangeQuery,
  onSelectSymbol,
  onClose,
}: {
  symbol: UniverseSymbol;
  pickerQuery: string;
  filteredPickerSymbols: readonly MarketSymbolRow[];
  positions: DerivedPosition[];
  hide: boolean;
  onChangeQuery: (q: string) => void;
  onSelectSymbol: (sym: UniverseSymbol) => void;
  onClose: () => void;
}) {
  return (
    <div
      className="r42-overlay is-sheet"
      role="dialog"
      aria-modal="true"
      aria-label="选择交易合约"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="r42-sheet-panel" data-testid="mobile-symbol-sheet">
        <div className="r42-sheet-handle" aria-hidden="true" />
        <header className="r42-drawer-head">
          <strong>选择交易合约</strong>
          <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭">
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
              onChange={(e) => onChangeQuery(e.target.value)}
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
                  onClick={() => onSelectSymbol(m.symbol)}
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
  );
}

export function MobileLayerSheet({
  hasStrategy,
  hasPosition,
  showStrategy,
  showPosition,
  viewScope,
  onToggleStrategy,
  onTogglePosition,
  onChangeViewScope,
  onResetZoom,
  onClose,
}: {
  hasStrategy: boolean;
  hasPosition: boolean;
  showStrategy: boolean;
  showPosition: boolean;
  viewScope: 'market' | 'plan';
  onToggleStrategy: () => void;
  onTogglePosition: () => void;
  onChangeViewScope: (scope: 'market' | 'plan') => void;
  onResetZoom: () => void;
  onClose: () => void;
}) {
  return (
    <div
      className="r42-overlay is-sheet"
      role="dialog"
      aria-modal="true"
      aria-label="图表叠加图层与视野控制"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="r42-sheet-panel" data-testid="mobile-layer-sheet">
        <div className="r42-sheet-handle" aria-hidden="true" />
        <header className="r42-drawer-head">
          <strong>图表图层与纵轴视野</strong>
          <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭">
            <IconClose size={16} />
          </button>
        </header>
        <div className="r42-drawer-body">
          <div className="r42-layer-sheet-list">
            {hasStrategy && (
              <button
                type="button"
                className={`r42-layer-row ${showStrategy ? 'active' : ''}`}
                onClick={onToggleStrategy}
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

            {hasPosition && (
              <button
                type="button"
                className={`r42-layer-row ${showPosition ? 'active' : ''}`}
                onClick={onTogglePosition}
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
                  onClick={() => onChangeViewScope('market')}
                  data-testid="sheet-scope-market"
                >
                  聚焦近期行情
                </button>
                <button
                  type="button"
                  className={viewScope === 'plan' ? 'active' : ''}
                  onClick={() => onChangeViewScope('plan')}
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
              onClick={onResetZoom}
            >
              <IconRefresh size={14} />
              <span>重置 K 线缩放与时间轴</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
