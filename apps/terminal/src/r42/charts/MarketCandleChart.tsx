import { useEffect, useRef, useState } from 'react';
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  createChart,
  type AutoscaleInfo,
  type IChartApi,
  type UTCTimestamp,
} from 'lightweight-charts';
import type { PriceBar } from '../../types/terminal';
import type { ResolvedTheme } from '../helpers';
import { ShadedPriceBandPrimitive } from './primitives';
import { formatAdaptivePrice, formatOhlcPrice, getPalette } from './theme';

export function MarketCandleChart({
  bars,
  strategyGeometry,
  positionOverlay,
  showStrategy,
  showPosition,
  viewScope,
  theme,
  height = 460,
  resetNonce = 0,
  compactOverlay = false,
}: {
  bars: PriceBar[];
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
  showStrategy: boolean;
  showPosition: boolean;
  viewScope: 'market' | 'plan';
  theme: ResolvedTheme;
  height?: number;
  resetNonce?: number;
  compactOverlay?: boolean;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const chartApiRef = useRef<IChartApi | null>(null);
  const [hoverOhlc, setHoverOhlc] = useState<{ o: number; h: number; l: number; c: number } | null>(null);

  useEffect(() => {
    const el = hostRef.current;
    if (!el || bars.length === 0) return;
    const t = getPalette(theme);

    const chart = createChart(el, {
      localization: {
        locale: 'zh-CN',
        dateFormat: 'yyyy-MM-dd',
        priceFormatter: formatAdaptivePrice,
      },
      autoSize: true,
      height,
      layout: {
        background: { type: ColorType.Solid, color: t.bg },
        textColor: t.text,
        fontSize: compactOverlay ? 10.5 : 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: t.gridVert },
        horzLines: { color: t.gridHorz },
      },
      rightPriceScale: {
        borderColor: t.border,
        scaleMargins: { top: compactOverlay ? 0.1 : 0.08, bottom: 0.16 },
      },
      timeScale: {
        borderColor: t.border,
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 2,
        fixLeftEdge: true,
        fixRightEdge: true,
      },
      crosshair: {
        mode: 0,
        vertLine: { color: t.crosshair, labelBackgroundColor: t.crosshairLabelBg },
        horzLine: { color: t.crosshair, labelBackgroundColor: t.crosshairLabelBg },
      },
    });
    chartApiRef.current = chart;

    const candle = chart.addSeries(CandlestickSeries, {
      upColor: t.profit,
      downColor: t.loss,
      borderVisible: false,
      wickUpColor: t.profit,
      wickDownColor: t.loss,
    });
    candle.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
      }))
    );

    const volume = chart.addSeries(HistogramSeries, {
      priceFormat: { type: 'volume' },
      priceScaleId: '',
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.9, bottom: 0 } });
    volume.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        value: b.volume,
        color: b.close >= b.open ? t.profitBar : t.lossBar,
      }))
    );

    const planScaleLevels: number[] = [];

    if (showStrategy && strategyGeometry) {
      const lo = Number(strategyGeometry.entry_low);
      const hi = Number(strategyGeometry.entry_high);
      if (Number.isFinite(lo) && Number.isFinite(hi) && lo > 0 && hi > 0) {
        candle.attachPrimitive(new ShadedPriceBandPrimitive(lo, hi, t.bandFill, t.bandStroke, t.accent));
        planScaleLevels.push(lo, hi);
      }

      const stopVal = Number(strategyGeometry.hard_stop);
      if (Number.isFinite(stopVal) && stopVal > 0) {
        planScaleLevels.push(stopVal);
        candle.createPriceLine({
          price: stopVal,
          color: t.loss,
          title: '趋势止损',
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: true,
        });
      }

      const posTpPrices =
        showPosition && positionOverlay
          ? positionOverlay.tp_targets.map((tp) => Number(tp.price)).filter((n) => Number.isFinite(n))
          : [];

      strategyGeometry.targets.forEach((tg) => {
        const val = Number(tg.price);
        if (Number.isFinite(val) && val > 0) {
          planScaleLevels.push(val);
          const overlapsPosTp = posTpPrices.some((pv) => Math.abs(pv - val) < 0.01);
          candle.createPriceLine({
            price: val,
            color: t.profit,
            title: overlapsPosTp ? `持仓 / 趋势${tg.label}` : `趋势${tg.label}`,
            lineWidth: overlapsPosTp ? 2 : 1,
            lineStyle: overlapsPosTp ? 0 : 2,
            axisLabelVisible: true,
          });
        }
      });
    }

    if (showPosition && positionOverlay) {
      const stratTpPrices =
        showStrategy && strategyGeometry
          ? strategyGeometry.targets.map((tg) => Number(tg.price)).filter((n) => Number.isFinite(n))
          : [];

      const entryVal = Number(positionOverlay.entry_price);
      if (Number.isFinite(entryVal) && entryVal > 0) {
        planScaleLevels.push(entryVal);
        candle.createPriceLine({
          price: entryVal,
          color: t.posEntry,
          title: positionOverlay.side === 'LONG' ? '多仓均价' : '空仓均价',
          lineWidth: 2,
          lineStyle: 0,
          axisLabelVisible: true,
        });
      }
      if (positionOverlay.sl_price) {
        const slVal = Number(positionOverlay.sl_price);
        if (Number.isFinite(slVal) && slVal > 0) {
          planScaleLevels.push(slVal);
          candle.createPriceLine({
            price: slVal,
            color: t.warn,
            title: '持仓止损',
            lineWidth: 1,
            lineStyle: 0,
            axisLabelVisible: true,
          });
        }
      }
      positionOverlay.tp_targets.forEach((tp, idx) => {
        const tpVal = Number(tp.price);
        if (Number.isFinite(tpVal) && tpVal > 0) {
          const alreadyMerged = stratTpPrices.some((sv) => Math.abs(sv - tpVal) < 0.01);
          if (alreadyMerged) return;
          planScaleLevels.push(tpVal);
          candle.createPriceLine({
            price: tpVal,
            color: t.profit,
            title: positionOverlay.tp_targets.length > 1 ? `持仓TP${idx + 1}` : '持仓止盈',
            lineWidth: 1,
            lineStyle: 0,
            axisLabelVisible: true,
          });
        }
      });
    }

    if (viewScope === 'plan' && planScaleLevels.length > 0) {
      candle.applyOptions({
        autoscaleInfoProvider: (orig: () => AutoscaleInfo | null) => {
          const info = orig();
          if (!info?.priceRange) return info;
          return {
            ...info,
            priceRange: {
              minValue: Math.min(info.priceRange.minValue, ...planScaleLevels),
              maxValue: Math.max(info.priceRange.maxValue, ...planScaleLevels),
            },
          };
        },
      });
    }

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.seriesData.size) {
        setHoverOhlc(null);
        return;
      }
      const d = param.seriesData.get(candle) as
        | { open?: number; high?: number; low?: number; close?: number }
        | undefined;
      if (d && typeof d.open === 'number' && typeof d.close === 'number') {
        setHoverOhlc({ o: d.open, h: d.high ?? d.open, l: d.low ?? d.open, c: d.close });
      } else {
        setHoverOhlc(null);
      }
    });

    chart.timeScale().fitContent();
    return () => {
      chartApiRef.current = null;
      chart.remove();
    };
  }, [bars, strategyGeometry, positionOverlay, showStrategy, showPosition, viewScope, theme, height, compactOverlay]);

  useEffect(() => {
    if (resetNonce > 0 && chartApiRef.current) {
      chartApiRef.current.timeScale().fitContent();
    }
  }, [resetNonce]);

  const latest =
    hoverOhlc ??
    (bars.length > 0
      ? {
          o: bars[bars.length - 1].open,
          h: bars[bars.length - 1].high,
          l: bars[bars.length - 1].low,
          c: bars[bars.length - 1].close,
        }
      : null);

  const refPrice = bars.length > 0 ? bars[bars.length - 1].close : latest?.c ?? 0;

  return (
    <div className={`r42-chart-stage ${compactOverlay ? 'is-overlay' : ''}`}>
      {!compactOverlay && (
        <div className="r42-chart-legend r42-num">
          {latest && (
            <div className="r42-ohlc">
              <span>开 {formatOhlcPrice(latest.o, refPrice)}</span>
              <span>高 {formatOhlcPrice(latest.h, refPrice)}</span>
              <span>低 {formatOhlcPrice(latest.l, refPrice)}</span>
              <span className={latest.c >= latest.o ? 'positive' : 'negative'}>
                收 {formatOhlcPrice(latest.c, refPrice)}
              </span>
            </div>
          )}
          <div className="r42-layer-legend">
            {showStrategy && strategyGeometry && (
              <span className="r42-legend-chip">
                <i className="r42-swatch strategy" /> 趋势入场带与目标
              </span>
            )}
            {showPosition && positionOverlay && (
              <span className="r42-legend-chip">
                <i className="r42-swatch position" /> 当前持仓与保护
              </span>
            )}
            <span className="r42-chart-credit">专业图表</span>
          </div>
        </div>
      )}

      <div className="r42-lwc-wrap" style={{ height }}>
        {compactOverlay && latest && (
          <div className="r42-ohlc-overlay r42-num" aria-label="K 线开高低收">
            <span>开 {formatOhlcPrice(latest.o, refPrice)}</span>
            <span>高 {formatOhlcPrice(latest.h, refPrice)}</span>
            <span>低 {formatOhlcPrice(latest.l, refPrice)}</span>
            <span className={latest.c >= latest.o ? 'positive' : 'negative'}>
              收 {formatOhlcPrice(latest.c, refPrice)}
            </span>
          </div>
        )}
        <div ref={hostRef} className="r42-lwc-host" style={{ height }} aria-label="市场行情 K 线与策略图表" />
      </div>
    </div>
  );
}
