import type {
  IChartApi,
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesAttachedParameter,
  Time,
  UTCTimestamp,
} from 'lightweight-charts';
import type { ChartPalette } from './theme';

/** Genuine Lightweight Charts v5 ISeriesPrimitive drawing a shaded Entry Price Band on the exact shared price scale. */
export class ShadedPriceBandPrimitive implements ISeriesPrimitive<Time> {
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
export class LollipopStemPrimitive implements ISeriesPrimitive<Time> {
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
