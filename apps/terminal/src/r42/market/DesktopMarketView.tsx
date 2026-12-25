import { MARKET_SYMBOLS } from '../../data/fixtures';
import type { DisplayCurrency, FrameKey, OpportunityRecord, PriceBar, UniverseSymbol } from '../../types/terminal';
import { formatPct, formatPrice, signedTone } from '../../utils/format';
import type { R42ActionTarget, R42DetailSelection } from '../AccountView';
import { MarketCandleChart } from '../Charts';
import {
  baseAsset,
  formatShortStamp,
  frameRoleText,
  oppStatusText,
  regimeText,
  type ResolvedTheme,
} from '../helpers';
import { AssetIcon, IconAlert, IconExpand, IconRefresh } from '../Icons';
import type { DerivedPosition } from '../simEngine';
import { FRAMES, MATRIX_FRAMES, MarketPosition, RegimeArrow } from './shared';

type MarketSymbolRow = (typeof MARKET_SYMBOLS)[number];

export function DesktopMarketView({
  symbol,
  activeSym,
  activePos,
  activeOpp,
  bars,
  alignment,
  strategyGeometry,
  positionOverlay,
  positions,
  frame,
  showStrategy,
  showPosition,
  viewScope,
  expanded,
  resetNonce,
  theme,
  hide,
  currency,
  onChangeSymbol,
  onChangeFrame,
  onToggleStrategy,
  onTogglePosition,
  onToggleViewScope,
  onResetZoom,
  onToggleExpand,
  onSelectDetail,
  onManage,
  onOpenOpportunity,
}: {
  symbol: UniverseSymbol;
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
  positions: DerivedPosition[];
  frame: FrameKey;
  showStrategy: boolean;
  showPosition: boolean;
  viewScope: 'market' | 'plan';
  expanded: boolean;
  resetNonce: number;
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  onChangeSymbol: (next: UniverseSymbol) => void;
  onChangeFrame: (f: FrameKey) => void;
  onToggleStrategy: () => void;
  onTogglePosition: () => void;
  onToggleViewScope: () => void;
  onResetZoom: () => void;
  onToggleExpand: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onOpenOpportunity: (sym: UniverseSymbol) => void;
}) {
  const coreSymbols = MARKET_SYMBOLS.filter((m) => !m.opt_in);
  const optInSymbols = MARKET_SYMBOLS.filter((m) => m.opt_in);

  return (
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
                onClick={() => onChangeSymbol(m.symbol)}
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
              onClick={() => onChangeSymbol(m.symbol)}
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
                  onClick={() => onChangeFrame(f)}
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
                  onClick={onToggleStrategy}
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
                  onClick={onTogglePosition}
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
                  onClick={onToggleViewScope}
                  data-testid="toggle-view-scope"
                >
                  <span>{viewScope === 'plan' ? '视图: 完整策略' : '视图: 聚焦行情'}</span>
                </button>
              )}
              <button
                type="button"
                className="r42-icon-btn sm"
                onClick={onResetZoom}
                aria-label="重置图表缩放"
                title="重置图表缩放"
              >
                <IconRefresh size={14} />
              </button>
              <button
                type="button"
                className={`r42-icon-btn sm ${expanded ? 'active' : ''}`}
                onClick={onToggleExpand}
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
                    onClick={() => onChangeFrame(fk)}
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

          {activePos && (
            <MarketPosition
              pos={activePos}
              hide={hide}
              currency={currency}
              onSelectDetail={onSelectDetail}
              onManage={onManage}
            />
          )}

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
  );
}
