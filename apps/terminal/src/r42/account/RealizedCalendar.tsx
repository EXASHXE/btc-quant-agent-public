import { useMemo, useState } from 'react';
import { DAILY_REALIZED_PNL } from '../../data/fixtures';
import type { DisplayCurrency } from '../../types/terminal';
import { formatMoney, signedTone } from '../../utils/format';

export function RealizedCalendar({ hide, currency }: { hide: boolean; currency: DisplayCurrency }) {
  const entries = useMemo(
    () =>
      DAILY_REALIZED_PNL.map((d) => ({
        date: new Date(d.time * 1000).toISOString().slice(0, 10),
        value: d.value,
      })),
    [],
  );
  const months = useMemo(() => [...new Set(entries.map((d) => d.date.slice(0, 7)))].sort(), [entries]);
  const [index, setIndex] = useState(months.length - 1);
  const [selected, setSelected] = useState<string | null>(null);
  const month = months[index];
  const [year, m] = month.split('-').map(Number);
  const days = new Date(Date.UTC(year, m, 0)).getUTCDate();
  const offset = (new Date(Date.UTC(year, m - 1, 1)).getUTCDay() + 6) % 7;
  const values = new Map(
    entries.filter((d) => d.date.startsWith(month)).map((d) => [Number(d.date.slice(-2)), d.value]),
  );
  const total = [...values.values()].reduce((a, b) => a + b, 0);
  const blanks = Math.ceil((offset + days) / 7) * 7;

  return (
    <div className="r42-calendar" data-testid="realized-calendar">
      <div className="r42-calendar-head">
        <div className="r42-calendar-month">
          <button
            type="button"
            aria-label="上个月"
            disabled={index === 0}
            onClick={() => {
              setIndex((i) => i - 1);
              setSelected(null);
            }}
          >
            ‹
          </button>
          <strong>
            {year}年{m}月
          </strong>
          <button
            type="button"
            aria-label="下个月"
            disabled={index === months.length - 1}
            onClick={() => {
              setIndex((i) => i + 1);
              setSelected(null);
            }}
          >
            ›
          </button>
        </div>
        <div className="r42-calendar-total">
          <span className="r42-muted-xs">已覆盖 {values.size} 日 · 合计</span>
          <strong className={hide ? '' : signedTone(total.toFixed(2))}>
            {formatMoney(total.toFixed(2), { hide, currency, signed: true })} {currency}
          </strong>
        </div>
      </div>
      <div className="r42-calendar-grid" role="group" aria-label="每日已实现盈亏日历 UTC">
        {['一', '二', '三', '四', '五', '六', '日'].map((d) => (
          <div key={d} className="r42-calendar-week">
            周{d}
          </div>
        ))}
        {Array.from({ length: 42 }, (_, i) => {
          const day = i - offset + 1;
          if (day < 1 || day > days) {
            return (
              <div
                key={i}
                className={'r42-calendar-day blank' + (i >= blanks ? ' trailing-week' : '')}
                aria-hidden="true"
              />
            );
          }
          const v = values.get(day);
          const label = v === undefined ? '无数据' : formatMoney(v.toFixed(2), { hide, currency, signed: true });
          const date = month + '-' + String(day).padStart(2, '0');
          const detail = date + ' · ' + label + (v === undefined ? '' : ' ' + currency);
          const cls =
            'r42-calendar-day ' +
            (v === undefined ? '' : hide ? 'has-value' : v > 0 ? 'gain' : v < 0 ? 'loss' : 'has-value');
          if (v === undefined) {
            return (
              <div key={i} className={cls} data-testid="calendar-missing" title={detail}>
                <span className="r42-calendar-date">{day}</span>
                <span className="r42-calendar-missing">—</span>
              </div>
            );
          }
          return (
            <button
              key={i}
              type="button"
              className={cls + (selected === date ? ' selected' : '')}
              data-testid="calendar-value"
              aria-label={detail}
              aria-pressed={selected === date}
              title={detail}
              onClick={() => setSelected((prev) => (prev === date ? null : date))}
            >
              <span className="r42-calendar-date">{day}</span>
              <strong className={'r42-calendar-pnl ' + (hide ? '' : signedTone(v.toFixed(2)))}>{label}</strong>
            </button>
          );
        })}
      </div>
      {selected ? (
        <div className="r42-calendar-selection r42-num" data-testid="calendar-selected-detail">
          <span>{selected} · 已实现盈亏</span>
          <strong className={hide ? '' : signedTone(values.get(Number(selected.slice(-2)))?.toFixed(2))}>
            {formatMoney(values.get(Number(selected.slice(-2)))?.toFixed(2), { hide, currency, signed: true })}{' '}
            {currency}
          </strong>
        </div>
      ) : (
        <div className="r42-calendar-selection r42-calendar-hint">选择有记录的日期，查看完整收益</div>
      )}
      <div className="r42-calendar-note">UTC · {currency} · — 无历史数据（非零收益） · 历史快照不回填模拟成交</div>
    </div>
  );
}
