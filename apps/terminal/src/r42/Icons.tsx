import type { SVGProps } from 'react';

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

function BaseSvg({ size = 18, children, ...rest }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 20 20"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...rest}
    >
      {children}
    </svg>
  );
}

/** Original jade ouroboros mark: research cycle and signal core. */
export function BrandMark({ size = 26 }: { size?: number }) {
  return (
    <svg className="r42-ouroboros-mark" width={size} height={size} viewBox="0 0 28 28" fill="none" aria-hidden="true">
      <rect width="28" height="28" rx="7" fill="#10251D" />
      <path d="M19.1 7.6C15.5 4.1 9.6 5 6.7 9.1C3.8 13.3 5.3 19.1 9.9 21.6C14.6 24.1 20.1 21.8 21.9 17.6C23.1 14.8 22.7 11.7 20.7 9.5" stroke="#70DFA0" strokeWidth="2.9" strokeLinecap="round" fill="none"/><path d="M15.6 5.2L21.5 5.8L24 10.7L20.1 12L17.3 9.1L13.8 8.2Z" fill="#70DFA0"/><path d="M21.2 10.4L24 10.7" stroke="#10251D" strokeWidth="1.1" strokeLinecap="round"/><circle cx="20.5" cy="8" r=".85" fill="#10251D"/><path d="M6.5 12.4L8.4 13.8M8.8 19.7L10.1 17.9M15.8 22L15.2 19.8" stroke="#184B36" strokeWidth="1" strokeLinecap="round"/><path d="M14 10.9L17.1 14L14 17.1L10.9 14Z" fill="#70DFA0" opacity=".65"/>
    </svg>
  );
}

/** Authentic geometric vector emblems for financial assets (zero generic text squares). */
export function AssetIcon({ symbol, size = 28 }: { symbol: string; size?: number }) {
  const base = symbol.replace('USDT', '');
  const tones: Record<string, { bg: string; fg: string }> = {
    BTC: { bg: 'var(--r42-asset-btc-bg)', fg: 'var(--r42-asset-btc-fg)' },
    ETH: { bg: 'var(--r42-asset-eth-bg)', fg: 'var(--r42-asset-eth-fg)' },
    SOL: { bg: 'var(--r42-asset-sol-bg)', fg: 'var(--r42-asset-sol-fg)' },
    LINK: { bg: 'var(--r42-asset-link-bg)', fg: 'var(--r42-asset-link-fg)' },
    HYPE: { bg: 'var(--r42-asset-hype-bg)', fg: 'var(--r42-asset-hype-fg)' },
    XRP: { bg: 'var(--r42-asset-xrp-bg)', fg: 'var(--r42-asset-xrp-fg)' },
  };
  const t = tones[base] ?? { bg: 'var(--r42-surface-2)', fg: 'var(--r42-ink-2)' };
  const inner = Math.round(size * 0.6);

  return (
    <span
      className="r42-asset-icon"
      style={{ width: size, height: size, background: t.bg, color: t.fg }}
      aria-hidden="true"
    >
      {base === 'BTC' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <path
            d="M8.2 3.2v13.6M11.1 3.2v13.6M6.5 5.4h5.1a2.4 2.4 0 010 4.8H6.5m0 0h5.7a2.5 2.5 0 010 5H6.5"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      )}
      {base === 'ETH' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <polygon points="10,2.4 15.2,10.2 10,13.1 4.8,10.2" stroke="currentColor" strokeWidth="1.55" strokeLinejoin="round" />
          <path d="M4.8 12.2L10 17.6l5.2-5.4" stroke="currentColor" strokeWidth="1.55" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      )}
      {base === 'SOL' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <path
            d="M4.8 6.4h9.2l1.6-1.8H6.4L4.8 6.4zm10.4 3.6H6l-1.6 1.8h9.2l1.6-1.8zm-10.4 5.4h9.2l1.6-1.8H6.4l-1.6 1.8z"
            fill="currentColor"
          />
        </svg>
      )}
      {base === 'LINK' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <polygon
            points="10,2.8 16,6.3 16,13.7 10,17.2 4,13.7 4,6.3"
            stroke="currentColor"
            strokeWidth="2.1"
            strokeLinejoin="round"
          />
        </svg>
      )}
      {base === 'HYPE' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <path
            d="M4.5 10c0-2.6 2-4.6 4.5-4.6 1.8 0 3.2 1.2 4 3 .8 1.8 1.8 3.2 3.3 3.2 1.2 0 2.2-1 2.2-2.4"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
          />
          <path
            d="M15.5 10c0 2.6-2 4.6-4.5 4.6-1.8 0-3.2-1.2-4-3-.8-1.8-1.8-3.2-3.3-3.2-1.2 0-2.2 1-2.2 2.4"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
          />
        </svg>
      )}
      {base === 'XRP' && (
        <svg width={inner} height={inner} viewBox="0 0 20 20" fill="none">
          <path d="M4.5 4.8l4.1 3.9a2 2 0 002.8 0l4.1-3.9M4.5 15.2l4.1-3.9a2 2 0 012.8 0l4.1 3.9" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
      )}
      {!['BTC', 'ETH', 'SOL', 'LINK', 'HYPE', 'XRP'].includes(base) && (
        <span style={{ fontSize: 10, fontWeight: 700 }}>{base.slice(0, 2)}</span>
      )}
    </span>
  );
}

export function IconPortfolio(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M3 5.8A2 2 0 015 3.8h10a2 2 0 012 2v8.4a2 2 0 01-2 2H5a2 2 0 01-2-2V5.8z" />
      <path d="M3 8.2h14M12.8 11.8h1.8" />
    </BaseSvg>
  );
}

export function IconCandles(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M5.5 15.2v-2.4m0-5.6V4.8M10 15.8v-1.8m0-7.6V4.2M14.5 13.8v-1.8m0-5.8V4.2" />
      <rect x="4.2" y="7.2" width="2.6" height="5.6" rx="0.7" />
      <rect x="8.7" y="6.4" width="2.6" height="7.6" rx="0.7" />
      <rect x="13.2" y="6.2" width="2.6" height="5.8" rx="0.7" />
    </BaseSvg>
  );
}

export function IconCompass(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <circle cx="10" cy="10" r="7.2" />
      <polygon points="12.9,7.1 11.2,11.2 7.1,12.9 8.8,8.8" strokeWidth="1.5" />
    </BaseSvg>
  );
}

export function IconAssistant(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M10 2.8l1.5 4.2 4.2 1.5-4.2 1.5-1.5 4.2-1.5-4.2-4.2-1.5 4.2-1.5L10 2.8z" />
      <circle cx="15.4" cy="15.2" r="1.4" />
    </BaseSvg>
  );
}

export function IconGrid(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <rect x="3.2" y="3.5" width="5.6" height="5.4" rx="1.2" />
      <rect x="11.2" y="3.5" width="5.6" height="5.4" rx="1.2" />
      <rect x="3.2" y="11.1" width="5.6" height="5.4" rx="1.2" />
      <rect x="11.2" y="11.1" width="5.6" height="5.4" rx="1.2" />
    </BaseSvg>
  );
}

export function IconTable(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M3.2 5.4h13.6M3.2 10h13.6M3.2 14.6h13.6" />
    </BaseSvg>
  );
}

export function IconLayers(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <polygon points="10,3.2 16.8,7 10,10.8 3.2,7" />
      <path d="M3.2 10.6L10 14.4l6.8-3.8M3.2 14.1L10 17.8l6.8-3.7" />
    </BaseSvg>
  );
}

export function IconEye(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M2.2 10s2.8-4.8 7.8-4.8 7.8 4.8 7.8 4.8-2.8 4.8-7.8 4.8-7.8-4.8-7.8-4.8z" />
      <circle cx="10" cy="10" r="2.1" />
    </BaseSvg>
  );
}

export function IconEyeOff(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M3 3l14 14M8.4 5.3A7.8 7.8 0 0110 5.2c5 0 7.8 4.8 7.8 4.8a13 13 0 01-2.5 3M5.4 6.5A13 13 0 002.2 10s2.8 4.8 7.8 4.8c1.1 0 2.1-.2 3-.6" />
    </BaseSvg>
  );
}

export function IconSun(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <circle cx="10" cy="10" r="3.1" />
      <path d="M10 2.6v1.5m10 15.9v1.5m2.6 10h1.5m15.9 10h1.5m4.8 4.8l1.1 1.1M14.1 14.1l1.1 1.1M15.2 4.8l-1.1 1.1M5.9 14.1l-1.1 1.1" />
    </BaseSvg>
  );
}

export function IconMoon(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M15.5 12.2A6.2 6.2 0 017.8 4.5a6.3 6.3 0 107.7 7.7z" />
    </BaseSvg>
  );
}

export function IconMonitor(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <rect x="2.6" y="3.6" width="14.8" height="10" rx="1.8" />
      <path d="M7.2 16.4h5.6M10 13.6v2.8" />
    </BaseSvg>
  );
}

export function IconShield(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M10 2.6l5.8 2.3v4.6c0 3.6-2.5 6.6-5.8 7.6-3.3-1-5.8-4-5.8-7.6V4.9L10 2.6z" />
      <path d="M7.6 10.1l1.7 1.7 3.2-3.4" />
    </BaseSvg>
  );
}

export function IconAlert(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M10 3.3L17 15.8H3L10 3.3z" />
      <path d="M10 8v3.4" />
      <circle cx="10" cy="13.7" r="0.7" fill="currentColor" stroke="none" />
    </BaseSvg>
  );
}

export function IconSearch(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <circle cx="9" cy="9" r="5.4" />
      <path d="M13.1 13.1L16.8 16.8" />
    </BaseSvg>
  );
}

export function IconFilter(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M3.2 5.2h13.6M5.8 10h8.4M8.4 14.8h3.2" />
    </BaseSvg>
  );
}

export function IconBack(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M12.4 4.6L7 10l5.4 5.4" />
    </BaseSvg>
  );
}

export function IconClose(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M5.2 5.2l9.6 9.6M14.8 5.2l-9.6 9.6" />
    </BaseSvg>
  );
}

export function IconChevronRight(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M7.6 4.6L13 10l-5.4 5.4" />
    </BaseSvg>
  );
}

export function IconChevronDown(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M4.6 7.6L10 13l5.4-5.4" />
    </BaseSvg>
  );
}

export function IconExpand(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M12.5 3.5h4v4M7.5 16.5h-4v-4M16.5 3.5l-4.5 4.5m3.5 16.5l4.5-4.5" />
    </BaseSvg>
  );
}

export function IconRefresh(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M15.8 10a5.8 5.8 0 11-1.5-3.9M15.8 3.6v3.1h-3.1" />
    </BaseSvg>
  );
}

export function IconPlus(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M10 4.5v11M4.5 10h11" />
    </BaseSvg>
  );
}

export function IconTrash(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M3.8 5.5h12.4M7.6 5.5V4.2a1 1 0 011-1h2.8a1 1 0 011 1v1.3M5.8 5.5l.6 10.2a1.4 1.4 0 001.4 1.3h4.4a1.4 1.4 0 001.4-1.3l.6-10.2" />
    </BaseSvg>
  );
}

export function IconArrowUpRight(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M6 14L14 6M8 6h6v6" />
    </BaseSvg>
  );
}

export function IconArrowDownRight(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M6 6l8 8M8 14h6V8" />
    </BaseSvg>
  );
}

export function IconMinus(p: IconProps) {
  return (
    <BaseSvg {...p}>
      <path d="M4.5 10h11" />
    </BaseSvg>
  );
}
