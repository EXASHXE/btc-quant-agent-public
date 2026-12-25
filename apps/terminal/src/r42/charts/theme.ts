import type { ResolvedTheme } from '../helpers';

export interface ChartPalette {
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

export function formatOhlcPrice(p: number, refPrice: number): string {
  if (!Number.isFinite(p)) return '—';
  const absRef = Math.abs(refPrice);
  const dp = absRef >= 1000 ? 2 : absRef >= 10 ? 2 : 4;
  return p.toLocaleString('en-US', {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
  });
}

export function getPalette(theme: ResolvedTheme): ChartPalette {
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
