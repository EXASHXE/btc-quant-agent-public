import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { getMarketBars } from '../src/data/fixtures';
import { syncSystemBarsForTheme } from '../src/platform/systemUi';
import { AssetIcon } from '../src/r42/Icons';
import { R42App } from '../src/r42/R42App';
import { shouldIgnoreTabSwipeStart } from '../src/r42/gestures';
import { storage } from '../src/r42/session';
import type { FrameKey, UniverseSymbol } from '../src/types/terminal';

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async () => ({ value: null })),
    set: vi.fn(async () => undefined),
  },
}));
vi.mock('../src/r42/Charts', () => ({
  PortfolioChart: () => <div className="r42-lwc-host" data-testid="mock-portfolio-chart" />,
  MarketCandleChart: () => <div className="r42-lwc-host" data-testid="mock-market-chart" />,
  TradeDetailChart: () => <div className="r42-lwc-host" data-testid="mock-detail-chart" />,
}));

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    writable: true,
    configurable: true,
    value: width,
  });
  window.dispatchEvent(new Event('resize'));
}

function makeTouchEvent(type: 'touchstart' | 'touchmove' | 'touchend' | 'touchcancel', x: number, y: number) {
  const touch = { clientX: x, clientY: y, identifier: 1 };
  const ev = new Event(type, { bubbles: true, cancelable: true });
  Object.defineProperty(ev, 'touches', { value: type === 'touchstart' || type === 'touchmove' ? [touch] : [] });
  Object.defineProperty(ev, 'changedTouches', { value: [touch] });
  return ev;
}

afterEach(async () => {
  cleanup();
  localStorage.clear();
  await storage.clear();
  vi.unstubAllGlobals();
  delete (globalThis as Record<string, unknown>).Capacitor;
  setViewportWidth(1280);
});

describe('R4.2 UI polish, standard coin SVGs, risk hierarchy and gestures', () => {
  it('renders bundled coin SVGs for BTC, ETH, SOL, LINK, XRP and keeps HYPE + fallback', () => {
    for (const sym of ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'LINKUSDT', 'XRPUSDT']) {
      const { container, unmount } = render(<AssetIcon symbol={sym} size={28} />);
      const wrapper = container.querySelector('.r42-asset-icon.has-coin-svg');
      const img = container.querySelector('img.r42-coin-img') as HTMLImageElement | null;
      expect(wrapper, `${sym} wrapper`).toBeTruthy();
      expect(img, `${sym} img`).toBeTruthy();
      expect(img?.getAttribute('src')).toBeTruthy();
      expect(img?.getAttribute('draggable')).toBe('false');
      unmount();
    }
    const { container: hypeContainer } = render(<AssetIcon symbol="HYPEUSDT" size={28} />);
    expect(hypeContainer.querySelector('img.r42-coin-img')).toBeNull();
    expect(hypeContainer.querySelector('svg')).toBeTruthy();

    const { container: unkContainer } = render(<AssetIcon symbol="DOGEUSDT" size={28} />);
    expect(unkContainer.querySelector('img.r42-coin-img')).toBeNull();
    expect(unkContainer.textContent).toContain('DO');
  });

  it('keeps fixture bar series continuous without a last-bar cliff jump', () => {
    const syms: UniverseSymbol[] = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'HYPEUSDT', 'LINKUSDT'];
    const frames: FrameKey[] = ['5m', '15m', '1h', '4h', '1d'];
    for (const sym of syms) {
      for (const frame of frames) {
        const bars = getMarketBars(sym, frame);
        expect(bars.length).toBe(72);
        const last = bars[bars.length - 1];
        const prev = bars[bars.length - 2];
        expect(Math.abs(last.close - last.open) / last.open).toBeLessThan(0.05);
        expect(Math.abs(last.open - prev.close) / prev.close).toBeLessThan(0.05);
      }
    }
  });

  it('enforces risk hierarchy and honest AI demo labels on mobile', () => {
    setViewportWidth(390);
    render(<R42App />);

    const xrpCard = screen.getByTestId('m-pos-card-XRPUSDT');
    expect(xrpCard.className).toContain('is-unprotected');
    expect(xrpCard.textContent).toContain('未设止损');
    const xrpTpsl = within(xrpCard).getByRole('button', { name: '止盈止损' });
    const xrpClose = within(xrpCard).getByRole('button', { name: '平仓' });
    expect(xrpTpsl.className).toContain('primary');
    expect(xrpClose.className).toContain('danger-soft');
    expect(xrpClose.className).not.toContain('primary');

    const btcCard = screen.getByTestId('m-pos-card-BTCUSDT');
    expect(btcCard.className).not.toContain('is-unprotected');
    const btcTpsl = within(btcCard).getByRole('button', { name: '止盈止损' });
    const btcClose = within(btcCard).getByRole('button', { name: '平仓' });
    expect(btcTpsl.className).toContain('subtle');
    expect(btcClose.className).toContain('danger-soft');

    fireEvent.click(screen.getByTestId('mnav-system'));
    expect(screen.getByTestId('ai-offline-status').textContent).toBe('AI 未连接 · 演示数据');
    expect(screen.getByTestId('ai-card-source-badge').textContent).toBe('规则摘要');
    expect(document.body.textContent).not.toContain('确定性实时摘要');
    expect(document.body.textContent).not.toContain('实时摘要');
  });

  it('follows back-button priority chain from topmost overlay down to minimizeApp', () => {
    let backListener: ((state: { canGoBack: boolean }) => void) | null = null;
    const minimizeApp = vi.fn();
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        App: {
          addListener: (eventName: string, fn: (state: { canGoBack: boolean }) => void) => {
            if (eventName === 'backButton') backListener = fn;
            return { remove: vi.fn() };
          },
          minimizeApp,
        },
      },
    };

    setViewportWidth(390);
    render(<R42App />);
    expect(backListener).toBeTruthy();
    const pressBack = () => act(() => { backListener!({ canGoBack: false }); });

    // Navigate to opportunities -> open mobile detail -> open detail drawer? No, open settings -> open action sheet?
    // Test full stack on Account: TradeDetail -> Settings -> ActionSheet
    fireEvent.click(screen.getByTestId('m-pos-card-XRPUSDT'));
    expect(screen.getByTestId('detail-drawer')).toBeTruthy();
    fireEvent.click(screen.getByTestId('detail-action-tpsl'));
    expect(screen.getByTestId('action-sheet')).toBeTruthy();
    fireEvent.click(document.querySelector('.r42-topbar [aria-label="设置"]')!);
    expect(screen.getByRole('dialog', { name: '设置' })).toBeTruthy();

    // 1. ActionSheet closes first (even if settings opened after)
    pressBack();
    expect(screen.queryByTestId('action-sheet')).toBeNull();
    expect(screen.getByRole('dialog', { name: '设置' })).toBeTruthy();

    // 2. SettingsSheet closes next
    pressBack();
    expect(screen.queryByRole('dialog', { name: '设置' })).toBeNull();
    expect(screen.getByTestId('detail-drawer')).toBeTruthy();

    // 3. TradeDetailView closes next
    pressBack();
    expect(screen.queryByTestId('detail-drawer')).toBeNull();

    // 4. Opportunities mobile detail closes before switching tab
    fireEvent.click(screen.getByTestId('mnav-opportunities'));
    fireEvent.click(screen.getByTestId('opp-card-BTCUSDT'));
    expect(screen.getByTestId('opp-detail-BTCUSDT')).toBeTruthy();
    pressBack();
    expect(screen.queryByTestId('opp-detail-BTCUSDT')).toBeNull();
    expect(screen.getByTestId('mnav-opportunities').getAttribute('aria-current')).toBe('page');

    // 5. Non-home tab returns to home account tab
    pressBack();
    expect(screen.getByTestId('mnav-account').getAttribute('aria-current')).toBe('page');
    expect(minimizeApp).not.toHaveBeenCalled();

    // 6. Home tab with no overlay delegates to minimizeApp()
    pressBack();
    expect(minimizeApp).toHaveBeenCalledTimes(1);
  });

  it('keeps top-level tabs fixed on swipe and moves horizontal swipe to ledger and system sub-tabs', () => {
    setViewportWidth(390);
    render(<R42App />);
    const main = document.getElementById('r42-main')!;

    const swipe = (target: Element, x1: number, y1: number, x2: number, y2: number) =>
      act(() => {
        target.dispatchEvent(makeTouchEvent('touchstart', x1, y1));
        target.dispatchEvent(makeTouchEvent('touchend', x2, y2));
      });

    // Swiping <main> must NOT switch top-level account -> market tab
    swipe(main, 260, 300, 120, 305);
    expect(screen.getByTestId('mnav-account').getAttribute('aria-current')).toBe('page');
    expect(screen.getByTestId('mnav-market').getAttribute('aria-current')).toBeNull();

    // Ledger sub-tabs: swipe inside 24px edge guard -> ignored
    const ledger = document.querySelector('.r42-ledger')!;
    expect(screen.getByTestId('ledger-tab-positions').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 12, 300, 180, 300);
    expect(screen.getByTestId('ledger-tab-positions').getAttribute('aria-selected')).toBe('true');

    // Ledger sub-tabs: swipe inside .r42-table-wrap -> ignored
    const tableWrap = document.createElement('div');
    tableWrap.className = 'r42-table-wrap';
    ledger.appendChild(tableWrap);
    expect(shouldIgnoreTabSwipeStart(200, 390, tableWrap, 1, ledger)).toBe(true);
    swipe(tableWrap, 260, 300, 120, 300);
    expect(screen.getByTestId('ledger-tab-positions').getAttribute('aria-selected')).toBe('true');
    ledger.removeChild(tableWrap);

    // Ledger sub-tabs: swipe left positions -> open_orders -> order_history -> fills (no wrap)
    swipe(ledger, 260, 300, 120, 302);
    expect(screen.getByTestId('ledger-tab-open_orders').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 260, 300, 120, 302);
    expect(screen.getByTestId('ledger-tab-order_history').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 260, 300, 120, 302);
    expect(screen.getByTestId('ledger-tab-fills').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 260, 300, 120, 302);
    expect(screen.getByTestId('ledger-tab-fills').getAttribute('aria-selected')).toBe('true');

    // Ledger sub-tabs: swipe right back to positions (no wrap)
    swipe(ledger, 120, 300, 260, 302);
    expect(screen.getByTestId('ledger-tab-order_history').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 120, 300, 260, 302);
    expect(screen.getByTestId('ledger-tab-open_orders').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 120, 300, 260, 302);
    expect(screen.getByTestId('ledger-tab-positions').getAttribute('aria-selected')).toBe('true');
    swipe(ledger, 120, 300, 260, 302);
    expect(screen.getByTestId('ledger-tab-positions').getAttribute('aria-selected')).toBe('true');

    // System sub-tabs: navigate via bottom nav, verify assistant <-> diagnostics swipe and .r42-ai-prompts guard
    fireEvent.click(screen.getByTestId('mnav-system'));
    const sysRoot = screen.getByTestId('system-view-root');
    const prompts = sysRoot.querySelector('.r42-ai-prompts')!;
    expect(screen.getByTestId('sys-tab-assistant').getAttribute('aria-selected')).toBe('true');

    // Swipe inside .r42-ai-prompts -> ignored
    expect(shouldIgnoreTabSwipeStart(200, 390, prompts, 1, sysRoot)).toBe(true);
    swipe(prompts, 260, 300, 120, 300);
    expect(screen.getByTestId('sys-tab-assistant').getAttribute('aria-selected')).toBe('true');

    // Swipe left on system canvas -> diagnostics
    const aiCanvas = screen.getByTestId('ai-briefing-canvas');
    swipe(aiCanvas, 260, 300, 120, 302);
    expect(screen.getByTestId('sys-tab-diagnostics').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('mnav-system').getAttribute('aria-current')).toBe('page');

    // Swipe right on diagnostics -> assistant
    const diagPanel = screen.getByTestId('system-diagnostics-panel');
    swipe(diagPanel, 120, 300, 260, 302);
    expect(screen.getByTestId('sys-tab-assistant').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('mnav-system').getAttribute('aria-current')).toBe('page');
  });

  it('shows count badges only on positions and open_orders tabs on both desktop and mobile', () => {
    for (const width of [1280, 390]) {
      setViewportWidth(width);
      const { unmount } = render(<R42App />);
      expect(screen.getByTestId('ledger-tab-positions').querySelector('.r42-count')).toBeTruthy();
      expect(screen.getByTestId('ledger-tab-open_orders').querySelector('.r42-count')).toBeTruthy();
      expect(screen.getByTestId('ledger-tab-order_history').querySelector('.r42-count')).toBeNull();
      expect(screen.getByTestId('ledger-tab-fills').querySelector('.r42-count')).toBeNull();
      unmount();
    }
  });

  it('syncs theme-color meta tag and native Android system bars for active themes', () => {
    const setSystemBars = vi.fn(async () => undefined);
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        QuantSystemUi: { setSystemBars },
      },
    };

    const cases = [
      ['ouroboros', '#080D0B', false],
      ['ancient', '#090D0A', false],
      ['ancient-light', '#F3EFE4', true],
    ] as const;

    for (const [theme, color, isLight] of cases) {
      syncSystemBarsForTheme(theme);
      const meta = document.head.querySelector('meta[name="theme-color"]');
      expect(meta?.getAttribute('content')).toBe(color);
      expect(setSystemBars).toHaveBeenCalledWith({ color, isLight });
    }
    expect(setSystemBars).toHaveBeenCalledTimes(3);
  });

  it('swipes across mobile MarketView symbols with directional animation and live drag feedback', () => {
    setViewportWidth(390);
    render(<R42App />);
    fireEvent.click(screen.getByTestId('mnav-market'));

    const marketRoot = document.querySelector('.r42-m-market') as HTMLElement;
    const symBar = marketRoot.querySelector('.r42-m-sym-bar') as HTMLElement;
    const chartHost = marketRoot.querySelector('.r42-lwc-host') as HTMLElement;
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('BTC/USDT');

    const swipe = (target: Element, x1: number, y1: number, x2: number, y2: number) =>
      act(() => {
        target.dispatchEvent(makeTouchEvent('touchstart', x1, y1));
        target.dispatchEvent(makeTouchEvent('touchend', x2, y2));
      });

    // Edge guard (<24px) must not switch symbol
    swipe(symBar, 12, 100, 180, 100);
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('BTC/USDT');

    // Swiping inside chart host must not switch symbol
    swipe(chartHost, 280, 300, 100, 302);
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('BTC/USDT');

    // Live drag feedback during touchmove (finger follows left), then clear on committed touchend
    const initialStage = marketRoot.querySelector('.r42-tab-stage') as HTMLElement;
    act(() => {
      symBar.dispatchEvent(makeTouchEvent('touchstart', 260, 100));
      symBar.dispatchEvent(makeTouchEvent('touchmove', 210, 102));
    });
    expect(initialStage.style.transform).toBe('translate3d(-50px, 0, 0)');
    expect(initialStage.style.transition).toBe('none');

    // Commit swipe left: BTC -> ETH (enter-from-right)
    act(() => {
      symBar.dispatchEvent(makeTouchEvent('touchend', 120, 102));
    });
    expect(initialStage.style.transform).toBe('');
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('ETH/USDT');
    expect(marketRoot.querySelector('.r42-tab-stage')?.className).toContain('enter-from-right');

    // Swipe left again: ETH -> SOL (enter-from-right)
    const ethSymBar = marketRoot.querySelector('.r42-m-sym-bar') as HTMLElement;
    swipe(ethSymBar, 260, 100, 120, 102);
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('SOL/USDT');
    expect(marketRoot.querySelector('.r42-tab-stage')?.className).toContain('enter-from-right');

    // Swipe right: SOL -> ETH (enter-from-left)
    const solSymBar = marketRoot.querySelector('.r42-m-sym-bar') as HTMLElement;
    swipe(solSymBar, 120, 100, 260, 102);
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('ETH/USDT');
    expect(marketRoot.querySelector('.r42-tab-stage')?.className).toContain('enter-from-left');

    // Cancelled short drag triggers spring-back then clears inline styles
    vi.useFakeTimers();
    const ethStage = marketRoot.querySelector('.r42-tab-stage') as HTMLElement;
    const cancelSymBar = marketRoot.querySelector('.r42-m-sym-bar') as HTMLElement;
    act(() => {
      cancelSymBar.dispatchEvent(makeTouchEvent('touchstart', 240, 100));
      cancelSymBar.dispatchEvent(makeTouchEvent('touchmove', 200, 102));
    });
    expect(ethStage.style.transform).toBe('translate3d(-40px, 0, 0)');
    act(() => {
      cancelSymBar.dispatchEvent(makeTouchEvent('touchend', 200, 102));
    });
    expect(ethStage.style.transform).toBe('translate3d(0, 0, 0)');
    expect(ethStage.style.transition).toContain('200ms');
    act(() => {
      vi.advanceTimersByTime(220);
    });
    expect(ethStage.style.transform).toBe('');
    expect(ethStage.style.transition).toBe('');
    vi.useRealTimers();
    expect(screen.getByTestId('mobile-symbol-picker-btn').textContent).toContain('ETH/USDT');
  });
});
