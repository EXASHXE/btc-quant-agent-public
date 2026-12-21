import { useEffect, useRef, useState } from 'react';
import {
  AreaSeries,
  BaselineSeries,
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  LineType,
  createChart,
  createSeriesMarkers,
  type AutoscaleInfo,
  type IChartApi,
  type IPrimitivePaneRenderer,
  type IPrimitivePaneView,
  type ISeriesApi,
  type ISeriesPrimitive,
  type SeriesAttachedParameter,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts';
import type {
  CurveMetric,
  DisplayCurrency,
  FillMarker,
  PriceBar,
  SingleTradePnlPoint,
  TimeSeriesPoint,
} from '../types/terminal';
import type { ResolvedTheme } from './helpers';

interface ChartPalette {
  bg: string;
  text: string;
  gridVert: string;
  gridHorz: string;
  border: string;
  crosshair: string;
  crosshairLabelBg: string;
  accent: string;
  accentTop: string;
  accentBottom: string;
  bandFill: string;
  bandStroke: string;
  profit: string;
  profitSoft: string;
  profitTop: string;
  profitBar: string;
  loss: string;
  lossSoft: string;
  lossBottom: string;
  lossBar: string;
  warn: string;
  posEntry: string;
  zeroLine: string;
  dotHalo: string;
}

export function formatAdaptivePrice(p: number): string {
  if (!Number.isFinite(p)) return '—';
  const abs = Math.abs(p);
  if (abs >= 1000) {
    const isWhole = Math.abs(p - Math.round(p)) < 0.005;
    return p.toLocaleString('en-US', {
      minimumFractionDigits: isWhole ? 0 : 2,
      maximumFractionDigits: isWhole ? 0 : 2,
    });
  }
  if (abs >= 10) {
    const isWhole = Math.abs(p - Math.round(p)) < 0.005;
    return p.toLocaleString('en-US', {
      minimumFractionDigits: 0,
      maximumFractionDigits: isWhole ? 0 : 2,
    });
  }
  return p.toLocaleString('en-US', {
    minimumFractionDigits: 0,
    maximumFractionDigits: 4,
  });
}

function formatOhlcPrice(p: number, refPrice: number): string {
  if (!Number.isFinite(p)) return '—';
  const absRef = Math.abs(refPrice);
  const dp = absRef >= 1000 ? 2 : absRef >= 10 ? 2 : 4;
  return p.toLocaleString('en-US', {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
  });
}

function getPalette(theme: ResolvedTheme): ChartPalette {
  if (theme === 'light' || theme === 'ancient-light') {
    const relic = theme === 'ancient-light';
    return {
      bg: 'transparent',
      text: relic ? '#686b60' : '#747169',
      gridVert: 'rgba(20, 20, 19, 0.035)',
      gridHorz: 'rgba(20, 20, 19, 0.055)',
      border: relic ? '#ded5c3' : '#E5E2D9',
      crosshair: relic ? '#918779' : '#8D99A8',
      crosshairLabelBg: relic ? '#5e5545' : '#2C3A4C',
      accent: relic ? '#876725' : '#8B6834',
      accentTop: relic ? 'rgba(154,120,45,.16)' : 'rgba(139, 104, 52, 0.15)',
      accentBottom: relic ? 'rgba(154,120,45,0)' : 'rgba(139, 104, 52, 0.0)',
      bandFill: relic ? 'rgba(154,120,45,.14)' : 'rgba(139, 104, 52, 0.11)',
      bandStroke: relic ? 'rgba(154,120,45,.55)' : 'rgba(139, 104, 52, 0.56)',
      profit: relic ? '#08764f' : '#0E8A5E',
      profitSoft: 'rgba(14, 138, 94, 0.24)',
      profitTop: 'rgba(14, 138, 94, 0.13)',
      profitBar: 'rgba(14, 138, 94, 0.12)',
      loss: relic ? '#bd3046' : '#C9384B',
      lossSoft: 'rgba(201, 56, 75, 0.24)',
      lossBottom: 'rgba(201, 56, 75, 0.13)',
      lossBar: 'rgba(201, 56, 75, 0.12)',
      warn: relic ? '#99500e' : '#B86214',
      posEntry: '#1E252D',
      zeroLine: 'rgba(20, 20, 19, 0.18)',
      dotHalo: relic ? '#fcfbf7' : '#FFFFFF',
    };
  }
  // Both dark themes retain identical financial semantic colors.
  const ancient = theme === 'ancient';
  const ouro = theme === 'ouroboros';
  const green = theme === 'green' || ancient || ouro;
  const accent = ancient ? '#79c69e' : ouro ? '#78c9a5' : green ? '#c6f572' : '#c5a9ff';
  const rgb = ancient ? '121,198,158' : ouro ? '120,201,165' : green ? '198,245,114' : '197,169,255';
  return {
    bg: 'transparent',
    text: ouro ? '#b4c5bb' : green ? '#a3afa1' : '#b2aac6',
    gridVert: green ? 'rgba(161,185,150,.065)' : 'rgba(179,162,224,.065)',
    gridHorz: green ? 'rgba(161,185,150,.09)' : 'rgba(179,162,224,.09)',
    border: ouro ? '#3b5147' : green ? '#364136' : '#393449',
    crosshair: ouro ? '#91ad9e' : green ? '#83977c' : '#9687b2',
    crosshairLabelBg: green ? '#354331' : '#403550',
    accent,
    accentTop: 'rgba(' + rgb + ',.19)',
    accentBottom: 'rgba(' + rgb + ',0)',
    bandFill: 'rgba(' + rgb + ',.11)',
    bandStroke: 'rgba(' + rgb + ',.56)',
    profit: ouro ? '#42c99a' : '#34BE90',
    profitSoft: 'rgba(52,190,144,.28)',
    profitTop: 'rgba(52,190,144,.16)',
    profitBar: 'rgba(52,190,144,.12)',
    loss: ouro ? '#f08b95' : '#E67682',
    lossSoft: 'rgba(230,118,130,.28)',
    lossBottom: 'rgba(230,118,130,.16)',
    lossBar: 'rgba(230,118,130,.12)',
    warn: ouro ? '#e3b66b' : '#D8A258',
    posEntry: green ? '#dce8d8' : '#e3d8f5',
    zeroLine: green ? 'rgba(161,185,150,.28)' : 'rgba(179,162,224,.28)',
    dotHalo: ancient ? '#19251f' : ouro ? '#14211c' : green ? '#191e19' : '#211d2b',
  };
}

/** Genuine Lightweight Charts v5 ISeriesPrimitive drawing a shaded Entry Price Band on the exact shared price scale. */
class ShadedPriceBandPrimitive implements ISeriesPrimitive<Time> {
  private _series: ISeriesApi<'Candlestick'> | null = null;
  private _low: number;
  private _high: number;
  private _fill: string;
  private _stroke: string;
  private _labelColor: string;
  private _views: IPrimitivePaneView[];

  constructor(low: number, high: number, fill: string, stroke: string, labelColor: string) {
    this._low = Math.min(low, high);
    this._high = Math.max(low, high);
    this._fill = fill;
    this._stroke = stroke;
    this._labelColor = labelColor;

    const renderer: IPrimitivePaneRenderer = {
      draw: (target) => {
        if (!this._series) return;
        const yHigh = this._series.priceToCoordinate(this._high);
        const yLow = this._series.priceToCoordinate(this._low);
        if (yHigh === null || yLow === null) return;
        target.useMediaCoordinateSpace((scope) => {
          const ctx = scope.context;
          const top = Math.min(yHigh, yLow);
          const height = Math.max(2, Math.abs(yLow - yHigh));
          const width = scope.mediaSize.width;
          ctx.save();
          ctx.fillStyle = this._fill;
          ctx.fillRect(0, top, width, height);
          ctx.strokeStyle = this._stroke;
          ctx.lineWidth = 1;
          ctx.setLineDash([4, 4]);
          ctx.beginPath();
          ctx.moveTo(0, top + 0.5);
          ctx.lineTo(width, top + 0.5);
          ctx.moveTo(0, top + height - 0.5);
          ctx.lineTo(width, top + height - 0.5);
          ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = this._labelColor;
          ctx.globalAlpha = 0.85;
          ctx.font = '600 10px Inter, -apple-system, "PingFang SC", sans-serif';
          ctx.textBaseline = height >= 14 ? 'middle' : 'bottom';
          const textY = height >= 14 ? top + height / 2 : top - 3;
          ctx.fillText('入场带', 8, textY);
          ctx.restore();
        });
      },
    };

    this._views = [{ zOrder: () => 'bottom', renderer: () => renderer }];
  }

  attached(param: SeriesAttachedParameter<Time>) {
    this._series = param.series as ISeriesApi<'Candlestick'>;
  }

  detached() {
    this._series = null;
  }

  paneViews() {
    return this._views;
  }
}

/**
 * Refined Discrete Dot-and-Stem (Lollipop) Primitive for Daily Realized PnL (Section 3.2).
 * Replaces clunky histogram bars with clean zero-anchored vertical stems & crisp color-coded nodes.
 */
class LollipopStemPrimitive implements ISeriesPrimitive<Time> {
  private _chart: IChartApi | null = null;
  private _series: ISeriesApi<'Line'> | null = null;
  private _points: { time: UTCTimestamp; value: number }[];
  private _palette: ChartPalette;
  private _views: IPrimitivePaneView[];

  constructor(points: { time: UTCTimestamp; value: number }[], palette: ChartPalette) {
    this._points = points;
    this._palette = palette;

    const renderer: IPrimitivePaneRenderer = {
      draw: (target) => {
        if (!this._chart || !this._series) return;
        const ts = this._chart.timeScale();
        const yZero = this._series.priceToCoordinate(0);
        if (yZero === null) return;

        target.useMediaCoordinateSpace((scope) => {
          const ctx = scope.context;
          const width = scope.mediaSize.width;
          ctx.save();

          // Crisp zero baseline
          ctx.strokeStyle = this._palette.zeroLine;
          ctx.lineWidth = 1;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          ctx.moveTo(0, Math.round(yZero) + 0.5);
          ctx.lineTo(width, Math.round(yZero) + 0.5);
          ctx.stroke();
          ctx.setLineDash([]);

          for (const pt of this._points) {
            const x = ts.timeToCoordinate(pt.time);
            const y = this._series!.priceToCoordinate(pt.value);
            if (x === null || y === null) continue;
            const isPos = pt.value >= 0;
            const strokeColor = isPos ? this._palette.profit : this._palette.loss;
            const softColor = isPos ? this._palette.profitSoft : this._palette.lossSoft;

            // Translucent ribbon glow behind stem
            ctx.strokeStyle = softColor;
            ctx.lineWidth = 4;
            ctx.lineCap = 'round';
            ctx.beginPath();
            ctx.moveTo(x, yZero);
            ctx.lineTo(x, y);
            ctx.stroke();

            // Crisp 1.6px core stem
            ctx.strokeStyle = strokeColor;
            ctx.lineWidth = 1.6;
            ctx.beginPath();
            ctx.moveTo(x, yZero);
            ctx.lineTo(x, y);
            ctx.stroke();

            // Luminous node dot with surface halo
            ctx.fillStyle = this._palette.dotHalo;
            ctx.beginPath();
            ctx.arc(x, y, 5.2, 0, Math.PI * 2);
            ctx.fill();

            ctx.fillStyle = strokeColor;
            ctx.beginPath();
            ctx.arc(x, y, 3.8, 0, Math.PI * 2);
            ctx.fill();
          }

          ctx.restore();
        });
      },
    };

    this._views = [{ zOrder: () => 'normal', renderer: () => renderer }];
  }

  attached(param: SeriesAttachedParameter<Time>) {
    this._chart = param.chart;
    this._series = param.series as ISeriesApi<'Line'>;
  }

  detached() {
    this._chart = null;
    this._series = null;
  }

  paneViews() {
    return this._views;
  }
}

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
        locale: "zh-CN",
        dateFormat: "yyyy-MM-dd",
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
        locale: "zh-CN",
        dateFormat: "yyyy-MM-dd",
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
      timeScale: { borderColor: t.border, timeVisible: true, secondsVisible: false, rightOffset: 2, fixLeftEdge: true, fixRightEdge: true },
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
        locale: "zh-CN",
        dateFormat: "yyyy-MM-dd",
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
      timeScale: { borderColor: t.border, timeVisible: true, secondsVisible: false, rightOffset: 2, fixLeftEdge: true, fixRightEdge: true },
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
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.90, bottom: 0 } });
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
