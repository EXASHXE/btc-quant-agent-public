import type { ReactNode } from 'react';
import { decimal, freshness, stamp, text, type Snapshot, type Wire } from '../contracts';

export function Status({ value }: { value: unknown }) {
  const s = freshness(value);
  return <span className={'status ' + s.toLowerCase()}>{s}</span>;
}

export function Source({ data }: { data: Snapshot }) {
  return (
    <div className="source">
      <Status value={data.freshness_status} />
      <span>{stamp(data.as_of_ms)}</span>
      {data.reason && <span>{data.reason}</span>}
    </div>
  );
}

export function Empty({ data, label = '数据不可用' }: { data: Snapshot; label?: string }) {
  return (
    <div className="empty" role="status">
      <Status value={data.freshness_status} />
      <p>{label}</p>
      <small>{data.reason || '等待授权或有效快照'}</small>
    </div>
  );
}

export function Metric({
  label,
  value,
  kind = 'decimal',
  className = '',
}: {
  label: string;
  value: unknown;
  kind?: 'decimal' | 'text';
  className?: string;
}) {
  return (
    <div className={'metric ' + className}>
      <span>{label}</span>
      <strong>{kind === 'decimal' ? decimal(value) : text(value)}</strong>
    </div>
  );
}

export function Panel({
  title,
  extra,
  children,
  className = '',
}: {
  title: string;
  extra?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={'panel ' + className}>
      <div className="panel-head">
        <h2>{title}</h2>
        {extra}
      </div>
      {children}
    </section>
  );
}

export function Fields({ rows }: { rows: [string, unknown, ('decimal' | 'text')?][] }) {
  return (
    <dl className="fields">
      {rows.map(([label, value, kind]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{kind === 'text' ? text(value) : decimal(value)}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Protection({ row }: { row: Wire }) {
  const s = text(row.protection_status);
  const labels: Record<string, string> = {
    EXCHANGE_PROTECTED: '已保护',
    PARTIAL_PROTECTION: '部分保护',
    UNPROTECTED: '无保护',
    PROTECTION_UNKNOWN: '待核实',
    UNKNOWN: '待核实',
  };
  return (
    <span title={s} aria-label={s} className={'protection ' + (s === 'EXCHANGE_PROTECTED' ? 'positive' : 'warning')}>
      {labels[s] || s}
    </span>
  );
}

export function LaneBadge({ mode }: { mode: unknown }) {
  const m = text(mode);
  const isShadow = m === 'SHADOW_OBSERVATION' || m === 'SHADOW';
  return (
    <span className={'badge ' + (isShadow ? 'shadow' : 'eligible')}>
      {isShadow ? 'SHADOW' : m === 'ELIGIBLE' ? 'ELIGIBLE' : m}
    </span>
  );
}

export function Icon({ name }: { name: string }) {
  const paths: Record<string, string> = {
    market: 'M3 19V9m6 10V4m6 15v-7m6 7V6',
    opps: 'M13 2 4 14h7l-1 8 10-13h-7z',
    risk: 'M3 6h18v13H3z M3 10h18m-5 4h2',
    ops: 'M3 12h4l3-7 4 14 3-7h4',
    ai: 'M12 3l2.2 5.3L20 10l-4.5 3.6L17 20l-5-3.2L7 20l1.5-6.4L4 10l5.8-1.7z',
    theme: 'M12 3a9 9 0 1 0 9 9 7 7 0 0 1-9-9z',
    settings: 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v3m0 14v3M2 12h3m14 0h3',
    eye: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7-10-7-10-7z M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  };
  return (
    <svg
      width="19"
      height="19"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name] || paths.market} />
    </svg>
  );
}
