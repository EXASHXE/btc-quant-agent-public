import { useEffect, useRef } from 'react';
import {
  AreaSeries,
  BaselineSeries,
  ColorType,
  LineSeries,
  LineType,
  createChart,
  type AutoscaleInfo,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts';
import type { CurveMetric, DisplayCurrency, TimeSeriesPoint } from '../../types/terminal';
import type { ResolvedTheme } from '../helpers';
import { LollipopStemPrimitive } from './primitives';
import { formatAdaptivePrice, getPalette } from './theme';

export function PortfolioChart({
  data,
  metric,
  theme,
  hide,
  currency,
  height = 196,
  minimal = false,
  onHover,
}: {
  data: TimeSeriesPoint[];
  metric: CurveMetric | 'daily_realized';
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  height?: number;
  minimal?: boolean;
  onHover?: (info: { time: string; value: string; sub?: string } | null) => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = hostRef.current;
    if (!el || data.length === 0) return;
    const t = getPalette(theme);

    const chart = createChart(el, {
      localization: {
        locale: 'zh-CN',
        dateFormat: 'yyyy-MM-dd',
        priceFormatter: (p: number) => {
          if (metric === 'drawdown') return `${p.toFixed(2)}%`;
          if (currency === 'BTC') return p.toFixed(5);
          return formatAdaptivePrice(p);
        },
      },
      autoSize: true,
      height,
      layout: {
        background: { type: ColorType.Solid, color: t.bg },
        textColor: t.text,
        fontFamily: 'Inter, -apple-system, PingFang SC, sans-serif',
        fontSize: 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { visible: false },
        horzLines: { visible: !minimal, color: t.gridHorz },
      },
      rightPriceScale: {
        visible: !minimal && !hide,
        borderVisible: false,
        scaleMargins: metric === 'daily_realized' ? { top: 0.2, bottom: 0.18 } : { top: 0.14, bottom: 0.14 },
      },
      timeScale: {
        visible: !minimal,
        borderColor: t.border,
        timeVisible: false,
      },
      crosshair: {
        mode: minimal ? 2 : 0,
        vertLine: { color: t.crosshair, width: 1, style: 2, labelBackgroundColor: t.crosshairLabelBg },
        horzLine: { color: t.crosshair, width: 1, style: 2, labelBackgroundColor: t.crosshairLabelBg },
      },
      handleScroll: false,
      handleScale: false,
    });

    const ratio =
      metric === 'drawdown'
        ? 1
        : currency === 'BTC'
        ? 1 / 98426.8
        : currency === 'CNY'
        ? 7.25
        : 1;
    const prec = currency === 'BTC' && metric !== 'drawdown' ? 5 : 2;
    const scaled = data.map((d) => ({
      time: d.time as UTCTimestamp,
      value: Number((d.value * ratio).toFixed(prec)),
    }));

    let primarySeries: ISeriesApi<'Area'> | ISeriesApi<'Baseline'> | ISeriesApi<'Line'>;
    let bucketByTime: Map<number, number> | null = null;

    if (metric === 'equity') {
      primarySeries = chart.addSeries(AreaSeries, {
        lineColor: t.accent,
        topColor: t.accentTop,
        bottomColor: t.accentBottom,
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: !minimal && !hide,
        priceFormat: { type: 'price', precision: prec, minMove: currency === 'BTC' ? 0.00001 : 0.01 },
      });
      primarySeries.setData(scaled);
    } else if (metric === 'cum_pnl') {
      primarySeries = chart.addSeries(BaselineSeries, {
        baseValue: { type: 'price', price: 0 },
        topLineColor: t.profit,
        topFillColor1: t.profitTop,
        topFillColor2: 'rgba(0,0,0,0)',
        bottomLineColor: t.loss,
        bottomFillColor1: 'rgba(0,0,0,0)',
        bottomFillColor2: t.lossBottom,
        lineWidth: 2,
        priceLineVisible: !minimal,
        lastValueVisible: !minimal && !hide,
        priceFormat: { type: 'price', precision: prec, minMove: currency === 'BTC' ? 0.00001 : 0.01 },
      });
      primarySeries.setData(scaled);
      if (!minimal) {
        primarySeries.createPriceLine({
          price: 0,
          color: t.zeroLine,
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: false,
          title: '',
        });
      }
    } else if (metric === 'drawdown') {
      // Dedicated inverted underwater drawdown curve anchored at 0%
      primarySeries = chart.addSeries(BaselineSeries, {
        baseValue: { type: 'price', price: 0 },
        topLineColor: t.profit,
        topFillColor1: 'rgba(0,0,0,0)',
        topFillColor2: 'rgba(0,0,0,0)',
        bottomLineColor: t.loss,
        bottomFillColor1: 'rgba(0,0,0,0)',
        bottomFillColor2: t.lossBottom,
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: !minimal && !hide,
        priceFormat: { type: 'percent' },
      });
      primarySeries.setData(scaled);
      if (!minimal) {
        primarySeries.createPriceLine({
          price: 0,
          color: t.zeroLine,
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: false,
          title: '峰值 0%',
        });
      }
    } else if (metric === 'daily_realized') {
      // Discrete Dot-and-Stem (Lollipop) visualization replacing clunky vertical histogram bars
      const lineHost = chart.addSeries(LineSeries, {
        color: 'rgba(0,0,0,0)',
        lineWidth: 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: true,
        crosshairMarkerRadius: 5,
        crosshairMarkerBorderColor: t.accent,
        crosshairMarkerBackgroundColor: t.dotHalo,
        priceFormat: { type: 'price', precision: prec, minMove: currency === 'BTC' ? 0.00001 : 0.01 },
        autoscaleInfoProvider: (orig: () => AutoscaleInfo | null) => {
          const info = orig();
          if (!info?.priceRange) return info;
          return {
            ...info,
            priceRange: {
              minValue: Math.min(info.priceRange.minValue, 0),
              maxValue: Math.max(info.priceRange.maxValue, 0),
            },
          };
        },
      });
      lineHost.setData(scaled);
      lineHost.attachPrimitive(new LollipopStemPrimitive(scaled, t));
      primarySeries = lineHost;
    } else {
      // fee_funding: Cumulative Step-Line Cashflow (LineType.WithSteps) anchored at zero — truthful & zero blocky bars
      let running = 0;
      bucketByTime = new Map<number, number>();
      const cumulative = scaled.map((pt) => {
        bucketByTime!.set(pt.time, pt.value);
        running = Number((running + pt.value).toFixed(prec));
        return { time: pt.time, value: running };
      });
      primarySeries = chart.addSeries(BaselineSeries, {
        baseValue: { type: 'price', price: 0 },
        lineType: LineType.WithSteps,
        topLineColor: t.profit,
        topFillColor1: t.profitTop,
        topFillColor2: 'rgba(0,0,0,0)',
        bottomLineColor: t.loss,
        bottomFillColor1: 'rgba(0,0,0,0)',
        bottomFillColor2: t.lossBottom,
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: !minimal && !hide,
        priceFormat: { type: 'price', precision: prec, minMove: currency === 'BTC' ? 0.00001 : 0.01 },
      });
      primarySeries.setData(cumulative);
      primarySeries.createPriceLine({
        price: 0,
        color: t.zeroLine,
        lineWidth: 1,
        lineStyle: 2,
        axisLabelVisible: false,
        title: '',
      });
    }

    chart.timeScale().fitContent();

    if (onHover && !minimal) {
      chart.subscribeCrosshairMove((param) => {
        if (!param.time || !param.seriesData.size) {
          onHover(null);
          return;
        }
        const pt = param.seriesData.get(primarySeries) as { value?: number } | undefined;
        if (!pt || typeof pt.value !== 'number') {
          onHover(null);
          return;
        }
        const ts =
          typeof param.time === 'number'
            ? new Date(param.time * 1000).toISOString().slice(5, 16).replace('T', ' ')
            : String(param.time);
        const unit = metric === 'drawdown' ? '%' : ` ${currency}`;
        const fmtVal = (n: number) =>
          hide
            ? '••••••'
            : `${n > 0 && metric !== 'equity' ? '+' : ''}${n.toLocaleString('en-US', {
                minimumFractionDigits: prec,
                maximumFractionDigits: prec,
              })}${unit}`;
        let sub: string | undefined;
        if (metric === 'fee_funding' && bucketByTime && typeof param.time === 'number') {
          const b = bucketByTime.get(param.time);
          if (typeof b === 'number') {
            sub = `当期净流 ${fmtVal(b)}`;
          }
        }
        onHover({
          time: ts,
          value: metric === 'fee_funding' ? `累计净流 ${fmtVal(pt.value)}` : fmtVal(pt.value),
          sub,
        });
      });
    }

    return () => chart.remove();
  }, [data, metric, theme, hide, currency, height, minimal, onHover]);

  return (
    <div
      ref={hostRef}
      className="r42-lwc-host"
      data-chart-metric={metric}
      style={{ height }}
      aria-label="账户绩效曲线"
    />
  );
}
