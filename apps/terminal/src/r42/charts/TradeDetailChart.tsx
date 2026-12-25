import { useEffect, useRef } from 'react';
import {
  BaselineSeries,
  CandlestickSeries,
  ColorType,
  LineSeries,
  createChart,
  createSeriesMarkers,
  type AutoscaleInfo,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts';
import type { FillMarker, PriceBar, SingleTradePnlPoint } from '../../types/terminal';
import type { ResolvedTheme } from '../helpers';
import { formatAdaptivePrice, getPalette } from './theme';

export function TradeDetailChart({
  mode,
  pnlSeries,
  priceBars,
  fillMarkers,
  entryPrice,
  slPrice,
  tpPrices,
  markPrice,
  theme,
  hide,
  height = 230,
}: {
  mode: 'pnl' | 'price';
  pnlSeries: SingleTradePnlPoint[];
  priceBars: PriceBar[];
  fillMarkers: FillMarker[];
  entryPrice: string;
  slPrice: string | null;
  tpPrices: { label: string; price: string }[];
  markPrice?: string;
  theme: ResolvedTheme;
  hide: boolean;
  height?: number;
}) {
  const hostRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    if (mode === 'pnl' && pnlSeries.length === 0) return;
    if (mode === 'price' && priceBars.length === 0) return;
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
        fontSize: 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { visible: mode === 'price', color: t.gridVert },
        horzLines: { color: t.gridHorz },
      },
      rightPriceScale: { visible: !hide, borderVisible: false },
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
      handleScroll: { mouseWheel: false, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
      handleScale: { mouseWheel: false, pinch: true },
    });

    if (mode === 'pnl') {
      const totalSeries = chart.addSeries(BaselineSeries, {
        baseValue: { type: 'price', price: 0 },
        topLineColor: t.profit,
        topFillColor1: t.profitTop,
        topFillColor2: 'rgba(0,0,0,0)',
        bottomLineColor: t.loss,
        bottomFillColor1: 'rgba(0,0,0,0)',
        bottomFillColor2: t.lossBottom,
        lineWidth: 2,
        title: '毛盈亏',
      });
      totalSeries.setData(pnlSeries.map((pt) => ({ time: pt.time as UTCTimestamp, value: pt.total })));

      const realizedSeries = chart.addSeries(LineSeries, {
        color: t.accent,
        lineWidth: 2,
        lineStyle: 2,
        title: '已实现',
      });
      realizedSeries.setData(pnlSeries.map((pt) => ({ time: pt.time as UTCTimestamp, value: pt.realized })));
    } else {
      const candle = chart.addSeries(CandlestickSeries, {
        upColor: t.profit,
        downColor: t.loss,
        borderVisible: false,
        wickUpColor: t.profit,
        wickDownColor: t.loss,
        lastValueVisible: !markPrice,
        priceLineVisible: !markPrice,
      });
      candle.setData(
        priceBars.map((b) => ({
          time: b.time as UTCTimestamp,
          open: b.open,
          high: b.high,
          low: b.low,
          close: b.close,
        }))
      );

      const levels: number[] = [];
      const addLine = (raw: string | null | undefined, title: string, color: string, style = 2) => {
        if (!raw) return;
        const val = Number(raw);
        if (!Number.isFinite(val) || val <= 0) return;
        levels.push(val);
        candle.createPriceLine({
          price: val,
          color,
          title,
          lineWidth: 1,
          lineStyle: style,
          axisLabelVisible: true,
        });
      };

      addLine(entryPrice, '开仓均价', t.posEntry, 0);
      addLine(slPrice, '止损 SL', t.loss, 2);
      tpPrices.forEach((tp) => addLine(tp.price, tp.label, t.profit, 2));
      addLine(markPrice, '标记价', t.warn, 1);

      if (levels.length > 0) {
        candle.applyOptions({
          autoscaleInfoProvider: (orig: () => AutoscaleInfo | null) => {
            const info = orig();
            if (!info?.priceRange) return info;
            return {
              ...info,
              priceRange: {
                minValue: Math.min(info.priceRange.minValue, ...levels),
                maxValue: Math.max(info.priceRange.maxValue, ...levels),
              },
            };
          },
        });
      }

      if (fillMarkers.length > 0) {
        const markers: SeriesMarker<Time>[] = fillMarkers.map((m) => ({
          time: m.time as UTCTimestamp,
          position: m.side === 'BUY' ? 'belowBar' : 'aboveBar',
          color: m.side === 'BUY' ? t.profit : t.loss,
          shape: m.side === 'BUY' ? 'arrowUp' : 'arrowDown',
          text: m.label,
        }));
        createSeriesMarkers(candle, markers);
      }
    }

    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [mode, pnlSeries, priceBars, fillMarkers, entryPrice, slPrice, tpPrices, markPrice, theme, hide, height]);

  return <div ref={hostRef} className="r42-lwc-host" style={{ height }} aria-label="单笔交易分析图表" />;
}
