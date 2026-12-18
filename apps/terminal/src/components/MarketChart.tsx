import { useEffect, useMemo, useRef } from 'react';
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  createChart,
  type AutoscaleInfo,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts';
import { decimal, list, obj, visible, type Snapshot, type ThemeName, type Wire } from '../contracts';
import { Empty } from './Primitives';

// A01: chart number conversions are visualization-only, never used for order sizing.
export interface MarketChartProps {
  bars: Snapshot;
  geometry?: Wire;
  levels: boolean;
  theme?: ThemeName;
}

function chartPalette(theme: ThemeName) {
  if (theme === 'ancient-light') {
    return {
      bg: '#fcfbf7',
      text: '#626057',
      grid: 'rgba(41, 51, 45, 0.07)',
      border: '#d9cfba',
      up: '#08764f',
      down: '#bd3046',
      upVol: 'rgba(8, 118, 79, 0.24)',
      downVol: 'rgba(189, 48, 70, 0.22)',
      entry: '#876725',
    };
  }
  return {
    bg: '#1b2b25',
    text: '#bbcfc3',
    grid: 'rgba(139, 217, 180, 0.08)',
    border: '#344c41',
    up: '#42c99a',
    down: '#f08b95',
    upVol: 'rgba(66, 201, 154, 0.28)',
    downVol: 'rgba(240, 139, 149, 0.26)',
    entry: '#8bd9b4',
  };
}

export function MarketChart({ bars, geometry, levels, theme = 'ouroboros' }: MarketChartProps) {
  const ref = useRef<HTMLDivElement>(null);
  const handles = useRef<{
    chart: IChartApi;
    candle: ISeriesApi<'Candlestick'>;
    volume: ISeriesApi<'Histogram'>;
    lines: IPriceLine[];
    key: string | null;
  } | null>(null);

  const unique = useMemo(() => {
    if (!visible(bars)) return [];
    const sorted = list(bars.bars)
      .filter(
        (b) =>
          typeof b.open_ms === 'number' &&
          Number.isSafeInteger(b.open_ms) &&
          b.open_ms >= 0 &&
          typeof b.end_ms === 'number' &&
          typeof bars.cutoff_ms === 'number' &&
          b.end_ms <= bars.cutoff_ms &&
          b.end_ms > b.open_ms &&
          ['open', 'high', 'low', 'close', 'volume'].every(
            (k) => decimal(b[k]) !== '—' && Number.isFinite(Number(b[k]))
          ) &&
          Number(b.high) >= Math.max(Number(b.open), Number(b.close), Number(b.low)) &&
          Number(b.low) <= Math.min(Number(b.open), Number(b.close)) &&
          Number(b.volume) >= 0
      )
      .sort((a, b) => Number(a.open_ms) - Number(b.open_ms));
    return Array.from(new Map(sorted.map((b) => [Math.floor(Number(b.open_ms) / 1000), b])).values());
  }, [bars]);

  const ready = unique.length > 0;
  const pal = chartPalette(theme);

  useEffect(() => {
    if (!ref.current || !ready) return;
    const chart = createChart(ref.current, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: pal.bg },
        textColor: pal.text,
        attributionLogo: true,
      },
      grid: { vertLines: { color: pal.grid }, horzLines: { color: pal.grid } },
      rightPriceScale: { borderColor: pal.border },
      timeScale: { borderColor: pal.border, timeVisible: true, secondsVisible: false },
      crosshair: { mode: 0 },
    });
    const candle = chart.addSeries(CandlestickSeries, {
      upColor: pal.up,
      downColor: pal.down,
      borderVisible: false,
      wickUpColor: pal.up,
      wickDownColor: pal.down,
    });
    const volume = chart.addSeries(HistogramSeries, {
      priceFormat: { type: 'volume' },
      priceScaleId: '',
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    handles.current = { chart, candle, volume, lines: [], key: null };
    return () => {
      handles.current = null;
      chart.remove();
    };
  }, [ready, pal.bg, pal.text, pal.grid, pal.border, pal.up, pal.down]);

  useEffect(() => {
    const h = handles.current;
    if (!h || !ready) return;
    h.candle.setData(
      unique.map((b) => ({
        time: Math.floor(Number(b.open_ms) / 1000) as UTCTimestamp,
        open: Number(b.open),
        high: Number(b.high),
        low: Number(b.low),
        close: Number(b.close),
      }))
    );
    h.volume.setData(
      unique.map((b) => ({
        time: Math.floor(Number(b.open_ms) / 1000) as UTCTimestamp,
        value: Number(b.volume),
        color: Number(b.close) >= Number(b.open) ? pal.upVol : pal.downVol,
      }))
    );
    const key = String(bars.symbol) + ':' + String(bars.frame);
    if (h.key !== key) {
      h.chart.timeScale().fitContent();
      h.key = key;
    }
  }, [bars.symbol, bars.frame, ready, unique, pal.upVol, pal.downVol]);

  useEffect(() => {
    const h = handles.current;
    if (!h || !ready) return;
    for (const line of h.lines) h.candle.removePriceLine(line);
    h.lines = [];
    const priceLevels: number[] = [];
    if (levels && geometry) {
      const g = obj(geometry);
      const low = g.entry_low ?? g.entry_price ?? g.entry;
      const same =
        decimal(low) !== '—' && decimal(g.entry_high) !== '—' && Number(low) === Number(g.entry_high);
      const lines: [string, unknown, string][] = [
        [same ? 'ENTRY' : 'ENTRY LOW', low, pal.entry],
        ['ENTRY HIGH', same ? null : g.entry_high, pal.entry],
        ['SL', g.hard_stop, pal.down],
        ...list(g.targets).map((t, i): [string, unknown, string] => ['TP' + (i + 1), t.price, pal.up]),
      ];
      for (const [title, p, color] of lines) {
        if (decimal(p) !== '—' && Number.isFinite(Number(p)) && Number(p) > 0) {
          priceLevels.push(Number(p));
          h.lines.push(
            h.candle.createPriceLine({
              price: Number(p),
              color,
              title,
              lineWidth: 1,
              lineStyle: 2,
              axisLabelVisible: true,
            })
          );
        }
      }
    }
    h.candle.applyOptions({
      autoscaleInfoProvider: priceLevels.length
        ? (original: () => AutoscaleInfo | null) => {
            const info = original();
            if (!info?.priceRange) return info;
            return {
              ...info,
              priceRange: {
                minValue: Math.min(info.priceRange.minValue, ...priceLevels),
                maxValue: Math.max(info.priceRange.maxValue, ...priceLevels),
              },
            };
          }
        : null,
    });
  }, [geometry, levels, ready, pal.entry, pal.down, pal.up]);

  return ready ? (
    <div className="chart-wrap">
      <div ref={ref} className="market-chart" aria-label="交互式已闭合 K 线" />
      <a className="attribution" href="https://www.tradingview.com/" target="_blank" rel="noreferrer">
        TradingView Lightweight Charts™
      </a>
    </div>
  ) : (
    <Empty data={bars} label="没有已闭合 K 线" />
  );
}
