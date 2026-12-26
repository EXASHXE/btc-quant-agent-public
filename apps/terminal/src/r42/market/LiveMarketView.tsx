import { lazy, Suspense, useRef, useState } from 'react';
import { frames, symbols } from '../../contracts';
import type { FrameKey, UniverseSymbol } from '../../types/terminal';
import { useHorizontalTabSwipe } from '../gestures';
import type { ResolvedTheme } from '../helpers';
import { label } from '../labels';
import type { Service } from '../session';

// Start the chunk and the bars request together on entry to Market.
const MarketChart = lazy(async () => {
  const { MarketCandleChart } = await import('../charts/MarketCandleChart');
  return {
    default: ({ bars, theme, mobile }: { bars: Service['bars']; theme: ResolvedTheme; mobile: boolean }) =>
      bars.length ? (
        <MarketCandleChart bars={bars} showStrategy={false} showPosition={false}
          viewScope="market" theme={theme} height={mobile ? 330 : 460} />
      ) : <p>暂无已收盘的 K 线数据</p>,
  };
});

export function LiveMarketView({
  service,
  symbol,
  select,
  theme,
  frame,
  setFrame,
  mobile,
}: {
  service: Service;
  symbol: UniverseSymbol;
  select: (s: UniverseSymbol) => void;
  theme: ResolvedTheme;
  frame: FrameKey;
  setFrame: (f: FrameKey) => void;
  mobile: boolean;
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
  const row = service.data.market.find((m) => m.symbol === symbol);
  return (
    <section ref={liveMarketRef} className="r42-surface r42-market-chart-panel">
      <div
        key={symbol}
        ref={liveMarketStageRef}
        className={`r42-tab-stage ${symDir === 'left' ? 'enter-from-right' : symDir === 'right' ? 'enter-from-left' : ''}`}
      >
        <div className="r42-section-head">
          <select
            className="r42-input"
            aria-label="交易合约"
            value={symbol}
            onChange={(e) => changeLiveSymbol(e.target.value as UniverseSymbol)}
          >
            {symbols.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
          <span className="r42-sub-tag">{label(row?.freshness_status)}</span>
        </div>
        {row && (
          <div className="r42-ledger-kv compact r42-num">
            <div>
              <span>标记价</span>
              <strong>{row.mark_price}</strong>
            </div>
            <div>
              <span>资金费率</span>
              <strong>{row.funding_rate}</strong>
            </div>
            <div>
              <span>持仓量</span>
              <strong>{row.open_interest}</strong>
            </div>
            <div>
              <span>价差（bps）</span>
              <strong>{row.spread_bps}</strong>
            </div>
          </div>
        )}
        <div className="r42-segmented" aria-label="K 线周期">
          {frames.map((f) => (
            <button className={f === frame ? 'active' : ''} key={f} onClick={() => setFrame(f)}>
              {f}
            </button>
          ))}
        </div>
        <Suspense fallback={<p>正在加载 K 线…</p>}>
          <MarketChart bars={service.bars} theme={theme} mobile={mobile} />
        </Suspense>
      </div>
    </section>
  );
}
