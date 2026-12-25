import type { OpportunityRecord } from '../../types/terminal';
import { formatPrice } from '../../utils/format';
import { formatPctDistance } from '../helpers';
import type { DerivedPosition } from '../simEngine';

/** Spatially accurate horizontal Price Geometry Ladder (LONG & SHORT aware + live mark pin + existing position SL marker). */
export function PriceGeometryLadder({
  opp,
  markPrice,
  linkedPos,
  hide,
}: {
  opp: OpportunityRecord;
  markPrice: string;
  linkedPos?: DerivedPosition;
  hide: boolean;
}) {
  const stop = Number(opp.hard_stop);
  const lo = Number(opp.entry_low);
  const hi = Number(opp.entry_high);
  const mark = Number(markPrice);
  const posSl = linkedPos?.sl_price ? Number(linkedPos.sl_price) : null;
  const tps = opp.targets.map((t) => ({ ...t, val: Number(t.price) }));

  const allVals = [stop, lo, hi, mark, ...(posSl ? [posSl] : []), ...tps.map((t) => t.val)].filter((n) =>
    Number.isFinite(n)
  );
  const rawMin = Math.min(...allVals);
  const rawMax = Math.max(...allVals);
  const pad = Math.max(0.0001, (rawMax - rawMin) * 0.08);
  const min = rawMin - pad;
  const max = rawMax + pad;
  const pct = (v: number) => Math.max(3, Math.min(97, ((v - min) / (max - min)) * 100));

  const bandLeft = pct(Math.min(lo, hi));
  const rawBandWidth = pct(Math.max(lo, hi)) - bandLeft;
  const isNarrowBand = rawBandWidth < 1.8;
  const bandCenter = (bandLeft + pct(Math.max(lo, hi))) / 2;

  type LadderNode = { id: string; role: string; price: string; sub: string; tone: 'loss' | 'accent' | 'profit' };
  const priceNodes: LadderNode[] = (
    [
      {
        id: 'stop',
        role: '策略硬止损',
        price: opp.hard_stop,
        sub: formatPctDistance(markPrice, opp.hard_stop),
        tone: 'loss',
      },
      {
        id: 'entry',
        role: '趋势入场带',
        price: `${formatPrice(opp.entry_low, hide)}–${formatPrice(opp.entry_high, hide)}`,
        sub: opp.direction === 'LONG' ? '顺势回踩区' : '反抽阻力区',
        tone: 'accent',
      },
      ...tps.map((t) => ({
        id: t.label,
        role: `${t.label} (${Math.round(Number(t.fraction) * 100)}%)`,
        price: t.price,
        sub: `${formatPctDistance(markPrice, t.price)} · +${t.net_r}R`,
        tone: 'profit' as const,
      })),
    ] as LadderNode[]
  ).sort((a, b) => {
    const valOf = (node: LadderNode) => (node.id === 'entry' ? (lo + hi) / 2 : Number(node.price));
    return valOf(a) - valOf(b);
  });

  return (
    <div className="r42-ladder" data-testid={`price-ladder-${opp.symbol}`}>
      <div className="r42-ladder-head">
        <span>价格几何坐标（低价 → 高价按比例分布）</span>
        <span className="r42-ladder-legend">
          <span className="r42-muted-xs"><i className="r42-mini-dot loss" /> 止损</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot accent" /> 入场带</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot profit" /> 止盈</span>
          <span className="r42-muted-xs"><i className="r42-mini-dot ink" /> 现价</span>
          {posSl !== null && (
            <span className="r42-muted-xs">
              <i className="r42-mini-dot warn" /> 实盘持仓 SL {formatPrice(linkedPos!.sl_price, hide)}
            </span>
          )}
        </span>
      </div>

      <div className="r42-ladder-track" aria-label="策略价位比例尺">
        {isNarrowBand ? (
          <div
            className="r42-ladder-band is-narrow"
            data-narrow-band="true"
            style={{ left: `${bandCenter}%` }}
            title="趋势入场带"
          />
        ) : (
          <div
            className="r42-ladder-band"
            data-narrow-band="false"
            style={{ left: `${bandLeft}%`, width: `${rawBandWidth}%` }}
            title="趋势入场带"
          />
        )}
        {posSl !== null && (
          <div
            className="r42-ladder-tick pos-sl"
            style={{ left: `${pct(posSl)}%` }}
            title={`当前持仓保护止损 ${linkedPos!.sl_price}`}
          />
        )}
        <div className="r42-ladder-tick loss" style={{ left: `${pct(stop)}%` }} title={`策略硬止损 ${opp.hard_stop}`} />
        {tps.map((t) => (
          <div
            key={t.label}
            className="r42-ladder-tick profit"
            style={{ left: `${pct(t.val)}%` }}
            title={`${t.label} ${t.price}`}
          />
        ))}
        <div className="r42-ladder-pin" style={{ left: `${pct(mark)}%` }} title={`当前标记价 ${markPrice}`}>
          <span className="r42-pin-tag r42-num">现价</span>
        </div>
      </div>

      <div className="r42-ladder-cards r42-num">
        {priceNodes.map((n) => (
          <div key={n.id} className={`r42-ladder-card ${n.tone}`}>
            <span className="r42-lc-role">{n.role}</span>
            <strong>{n.id === 'entry' ? n.price : formatPrice(n.price, hide)}</strong>
            <span className="r42-lc-sub">{n.sub}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
