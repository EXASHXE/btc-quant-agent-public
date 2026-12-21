import { SettingsSheet } from './SettingsSheet';
import { keys, persist, push, read, useService } from './session';
import { label } from './labels';
import type { SecureStorage } from '../platform/secureStorage';
import { createAppLifecycle } from '../platform/appLifecycle';
import type { Frame } from '../contracts';
import { OPPORTUNITIES } from '../data/fixtures';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { DisplayCurrency, TradeOrderState, UniverseSymbol } from '../types/terminal';
import { LiveAccountView, AccountView, type R42ActionTarget, type R42DetailSelection } from './AccountView';
import { ActionSheet } from './ActionSheet';
import { useHorizontalTabSwipe } from './gestures';
import {
  R42_POS_LAYOUT_KEY,
  R42_THEME_KEY,
  readInitialPosLayout,
  readInitialTab,
  readInitialThemePref,
  resolveTheme,
  type PositionLayoutMode,
  type R42Tab,
  type ResolvedTheme,
  type ThemePref,
} from './helpers';
import {
  BrandMark,
  IconAssistant,
  IconCandles,
  IconCompass,
  IconEye,
  IconEyeOff,
  IconMonitor,
  IconMoon,
  IconPortfolio,
  IconSun,
} from './Icons';
import { LiveMarketView, MarketView } from './MarketView';
import { LiveOpportunitiesView, OpportunitiesView } from './OpportunitiesView';
import {
  amendOpenOrder,
  applyOrderFill,
  cancelOpenOrder,
  createInitialSimState,
  deriveAccount,
  derivePositions,
  savePositionProtection,
  setOrderLifecycleDrill,
  submitCloseOrder,
  type SimState,
  type TpTargetConfig,
} from './simEngine';
import { LiveSystemView, SystemView } from './SystemView';
import { TradeDetailView } from './TradeDetailView';

const NAV_ITEMS: { id: R42Tab; label: string; shortLabel: string }[] = [
  { id: 'account', label: '账户与交易', shortLabel: '账户' },
  { id: 'market', label: '行情工作台', shortLabel: '行情' },
  { id: 'opportunities', label: '交易机会', shortLabel: '机会' },
  { id: 'system', label: 'AI 与系统', shortLabel: 'AI' },
];
const TAB_IDS: R42Tab[] = NAV_ITEMS.map((item) => item.id);

export function R42App({initialBase = null,initialStorage}: {initialBase?:string|null;initialStorage?:SecureStorage}) {
  const [settings,setSettings] = useState(false);
  const [texture,setTexture] = useState(() => read(keys.texture) || 'standard');
  const [hidden,setHidden] = useState(() => read(keys.hidden) === 'true');
  const [interval,setInterval] = useState(() => {
    const value = Number(read(keys.interval) ?? 30);
    return [0,15,30,60].includes(value) ? value : 30;
  });
  const [frame,setFrame] = useState<Frame>('1h');
  const [episode,setEpisode] = useState(() => push.episodeFromUrl(location.href));
  const closeSettings = useCallback(() => setSettings(false),[]);
  const openSettings = () => setSettings(true);
  useEffect(() => {
    document.documentElement.dataset.textureMode = texture;
    persist(keys.texture,texture);
    persist(keys.hidden,String(hidden));
    persist(keys.interval,String(interval));
  },[texture,hidden,interval]);
  const [tab, setTab] = useState<R42Tab>(readInitialTab);
  const [tabDir, setTabDir] = useState<'none' | 'left' | 'right'>('none');
  const [tabOverlayOpen, setTabOverlayOpen] = useState(false);
  const tabBackHandlerRef = useRef<(() => boolean) | null>(null);
  const mainRef = useRef<HTMLElement>(null);
  const registerTabBackHandler = useCallback((handler: (() => boolean) | null) => {
    tabBackHandlerRef.current = handler;
  }, []);
  const navigateTab = useCallback((next: R42Tab, dir?: 'left' | 'right') => {
    setTab((prev) => {
      if (prev === next) return prev;
      if (dir) {
        setTabDir(dir);
      } else {
        setTabDir(TAB_IDS.indexOf(next) > TAB_IDS.indexOf(prev) ? 'left' : 'right');
      }
      return next;
    });
  }, []);
  const [themePref, setThemePref] = useState<ThemePref>(readInitialThemePref);
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(() => resolveTheme(readInitialThemePref()));
  const [posLayout, setPosLayout] = useState<PositionLayoutMode>(readInitialPosLayout);
  const [hideBalances, setHideBalances] = useState(hidden);
  const [currency, setCurrency] = useState<DisplayCurrency>('USDT');
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth <= 960 : false
  );

  const [marketSymbol, setMarketSymbol] = useState<UniverseSymbol>('BTCUSDT');
  const [oppFocusSymbol, setOppFocusSymbol] = useState<UniverseSymbol | null>(null);

  const service = useService(initialBase,interval,marketSymbol,frame,initialStorage);
  const {client,data,connected,mode} = service;
  const openEpisode = useCallback((id:string) => {
    setEpisode(id);
    setTab('opportunities');
    setSettings(false);
    setActionTarget(null);
    setDetailSelection(null);
  },[]);
  useEffect(() => push.subscribeLinks(openEpisode),[openEpisode]);
  useEffect(() => { if (episode) setTab('opportunities'); },[episode]);
  useEffect(() => { setActionTarget(null); setDetailSelection(null); },[client]);

  const [simState, setSimState] = useState<SimState>(createInitialSimState);
  const simRef = useRef<SimState>(simState);
  simRef.current = simState;

  const positions = useMemo(() => derivePositions(simState), [simState]);
  const account = useMemo(() => deriveAccount(simState, positions), [simState, positions]);

  const [detailSelection, setDetailSelection] = useState<R42DetailSelection | null>(null);
  const [actionTarget, setActionTarget] = useState<R42ActionTarget | null>(null);

  // Deterministic Android system back-button priority stack (topmost wins).
  const backStateRef = useRef({ settings, detailSelection, actionTarget, tab });
  backStateRef.current = { settings, detailSelection, actionTarget, tab };

  useEffect(() => {
    const lifecycle = createAppLifecycle();
    return lifecycle.onBackButton(() => {
      const s = backStateRef.current;
      if (s.actionTarget) {
        setActionTarget(null);
        return true;
      }
      if (s.settings) {
        setSettings(false);
        return true;
      }
      if (s.detailSelection) {
        setDetailSelection(null);
        return true;
      }
      if (tabBackHandlerRef.current?.()) {
        return true;
      }
      if (s.tab !== 'account') {
        navigateTab('account', 'right');
        return true;
      }
      return false;
    });
  }, [navigateTab]);

  useHorizontalTabSwipe({
    enabled: isMobile && !settings && !detailSelection && !actionTarget && !tabOverlayOpen,
    tabs: TAB_IDS,
    activeTab: tab,
    onChangeTab: navigateTab,
    containerRef: mainRef,
  });

  useEffect(() => {
    const onResize = () => setIsMobile(window.innerWidth <= 960);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    const apply = (pref: ThemePref) => {
      const next = resolveTheme(pref);
      setResolvedTheme(next);
      document.documentElement.setAttribute('data-theme', next);
      document.documentElement.setAttribute('data-theme-pref', pref);
      document.documentElement.style.colorScheme = (next === 'light' || next === 'ancient-light') ? 'light' : 'dark';
    };
    apply(themePref);
    persist(R42_THEME_KEY,themePref);

    if (themePref === 'system' && window.matchMedia) {
      const mq = window.matchMedia('(prefers-color-scheme: dark)');
      const handler = () => apply('system');
      mq.addEventListener('change', handler);
      return () => mq.removeEventListener('change', handler);
    }
    return undefined;
  }, [themePref]);

  const handleChangePosLayout = useCallback((mode: PositionLayoutMode) => {
    setPosLayout(mode);
    persist(R42_POS_LAYOUT_KEY,mode);
  }, []);

  const handleSubmitClose = useCallback(
    (params: {
      positionId: string;
      orderType: 'LIMIT' | 'MARKET';
      qty: string;
      limitPrice: string;
      idempotencyKey: string;
    }): { orderId: string; state: TradeOrderState; duplicate: boolean } => {
      const res = submitCloseOrder(simRef.current, params);
      simRef.current = res.next;
      setSimState(res.next);
      return { orderId: res.orderId, state: res.state, duplicate: res.duplicate };
    },
    []
  );

  const handleSimulateFill = useCallback((orderId: string, fraction: number) => {
    const res = applyOrderFill(simRef.current, orderId, fraction);
    simRef.current = res.next;
    setSimState(res.next);
  }, []);

  const handleSaveProtection = useCallback(
    (params: {
      positionId: string;
      slPrice: string | null;
      tpTargets: TpTargetConfig[];
      idempotencyKey: string;
    }): { duplicate: boolean } => {
      const res = savePositionProtection(simRef.current, params);
      simRef.current = res.next;
      setSimState(res.next);
      return { duplicate: res.duplicate };
    },
    []
  );

  const handleAmendOrder = useCallback(
    (params: { orderId: string; price: string; qty: string; idempotencyKey: string }) => {
      const next = amendOpenOrder(simRef.current, params);
      simRef.current = next;
      setSimState(next);
    },
    []
  );

  const handleCancelOrder = useCallback((params: { orderId: string; idempotencyKey?: string }) => {
    const next = cancelOpenOrder(simRef.current, params);
    simRef.current = next;
    setSimState(next);
  }, []);

  const handleDrillState = useCallback((orderId: string, nextState: 'UNKNOWN' | 'ACKNOWLEDGED') => {
    const next = setOrderLifecycleDrill(simRef.current, orderId, nextState);
    simRef.current = next;
    setSimState(next);
  }, []);

  const handleResetFixtures = useCallback(() => {
    const fresh = createInitialSimState();
    simRef.current = fresh;
    setSimState(fresh);
    setDetailSelection(null);
    setActionTarget(null);
  }, []);

  const renderNavIcon = (id: R42Tab, size = 18) => {
    switch (id) {
      case 'account':
        return <IconPortfolio size={size} />;
      case 'market':
        return <IconCandles size={size} />;
      case 'opportunities':
        return <IconCompass size={size} />;
      case 'system':
        return <IconAssistant size={size} />;
    }
  };

  const openIncidentsCount = client ? data.incidents.filter(i=>i.state === 'OPEN').length : account.unprotected_positions.length;

  return (
    <div className="r42-shell" data-r42-app="quant-r42" data-resolved-theme={resolvedTheme}>
      <header className="r42-topbar">
        <div className="r42-topbar-inner">
          <div className="r42-brand" onClick={() => setTab('account')} role="button" tabIndex={0}>
            <BrandMark size={isMobile ? 23 : 26} />
            <div className="r42-brand-word">
              <strong>QUANT</strong>
              <span className="r42-brand-sub" data-testid="sim-mode-badge">
                {!client ? '演示' : connected ? label(mode,'仅预览') : '已断开'}
              </span>
            </div>
          </div>

          {!isMobile && (
            <nav className="r42-nav" aria-label="主导航">
              {NAV_ITEMS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`r42-nav-btn ${tab === item.id ? 'active' : ''}`}
                  aria-current={tab === item.id ? 'page' : undefined}
                  onClick={() => navigateTab(item.id)}
                  data-testid={`nav-${item.id}`}
                >
                  {renderNavIcon(item.id, 16)}
                  <span>{item.label}</span>
                  {item.id === 'system' && openIncidentsCount > 0 && (
                    <span className="r42-nav-dot" aria-label={`${openIncidentsCount} 项保护提醒`} />
                  )}
                </button>
              ))}
            </nav>
          )}

          <div className="r42-top-controls">
            {!client && <div className="r42-curr-group" role="group" aria-label="计价单位">
              {(['USDT', 'CNY', 'BTC'] as DisplayCurrency[]).map((c) => (
                <button
                  key={c}
                  type="button"
                  className={`r42-curr-btn ${currency === c ? 'active' : ''}`}
                  onClick={() => setCurrency(c)}
                  data-testid={`currency-${c}`}
                >
                  {c}
                </button>
              ))}
            </div>}
            <button type="button" className="r42-icon-btn" aria-label="设置" onClick={openSettings}>
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true">
                <path d="M10 2h4l.7 2.6 2 .95 2.55-.8 2 3.5-1.9 1.9v3.7l1.9 1.9-2 3.5-2.55-.8-2 .95L14 22h-4l-.7-2.6-2-.95-2.55.8-2-3.5 1.9-1.9v-3.7l-1.9-1.9 2-3.5 2.55.8 2-.95z"/>
                <circle cx="12" cy="12" r="3.5"/>
              </svg>
            </button>
            <button
              type="button"
              className={`r42-icon-btn ${hideBalances ? 'active' : ''}`}
              onClick={() => setHideBalances((v) => !v)}
              aria-label={hideBalances ? '显示资产金额' : '隐藏资产金额'}
              aria-pressed={hideBalances}
              title={hideBalances ? '显示金额' : '隐藏金额'}
              data-testid="privacy-toggle"
            >
              {hideBalances ? <IconEyeOff size={16} /> : <IconEye size={16} />}
            </button>

            {!isMobile && (
              <div className="r42-theme-seg" role="group" aria-label="外观主题">
                {(
                  [
                    ['ouroboros', '暗玉', IconMoon],
                    ['ancient', '远古', IconMoon],
                    ['ancient-light', '晨光', IconSun],
                    ['system', '跟随系统', IconMonitor],
                  ] as const
                ).map(([id, label, IconComp]) => (
                  <button
                    key={id}
                    type="button"
                    className={`r42-theme-btn ${themePref === id ? 'active' : ''}`}
                    onClick={() => setThemePref(id)}
                    aria-label={`切换至${label}模式`}
                    aria-pressed={themePref === id}
                    title={`${label}模式`}
                    data-testid={`theme-${id}`}
                  >
                    <IconComp size={14} />
                    <span>{label}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      </header>

      <main className="r42-main" id="r42-main" ref={mainRef}>
        <div
          key={`${client ? 'live' : 'demo'}-${tab}`}
          className={`r42-tab-stage ${tabDir === 'left' ? 'enter-from-right' : tabDir === 'right' ? 'enter-from-left' : ''}`}
        >
        {client && <div className="r42-stack" key={service.base}>
          <div className="r42-section-head">
            <span className="r42-muted-xs">{connected ? label(service.status) : data.account.freshness_status === 'REVOKED' ? '授权失效' : '服务未连接'}</span>
            <button className="r42-btn subtle sm" onClick={service.refresh}>刷新</button>
          </div>
          {tab === 'account' && <LiveAccountView data={data} hide={hideBalances} layout={posLayout} mobile={isMobile}/>}
          {tab === 'market' && <LiveMarketView service={service} symbol={marketSymbol} select={setMarketSymbol}
            theme={resolvedTheme} frame={frame} setFrame={setFrame} mobile={isMobile}/>}
          {tab === 'opportunities' && <LiveOpportunitiesView service={service} episode={episode} select={setEpisode}
            hide={hideBalances} isMobile={isMobile} onRegisterBackHandler={registerTabBackHandler}
            onOverlayChange={setTabOverlayOpen} onChart={sym=>{setMarketSymbol(sym); navigateTab('market');}}/>}
          {tab === 'system' && <LiveSystemView service={service} onSettings={openSettings} hide={hideBalances}/>}
        </div>}
        {!client && tab === 'account' && (
          <AccountView
            account={account}
            positions={positions}
            openOrders={simState.openOrders}
            orderHistory={simState.orderHistory}
            fills={simState.fills}
            simLogs={simState.simLogs}
            theme={resolvedTheme}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            posLayout={posLayout}
            onChangePosLayout={handleChangePosLayout}
            onSelectDetail={setDetailSelection}
            onManage={setActionTarget}
            onSimulateFill={handleSimulateFill}
            onResetFixtures={handleResetFixtures}
          />
        )}

        {!client && tab === 'market' && (
          <MarketView
            symbol={marketSymbol}
            onSelectSymbol={setMarketSymbol}
            positions={positions}
            theme={resolvedTheme}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            onSelectDetail={setDetailSelection}
            onManage={setActionTarget}
            onRegisterBackHandler={registerTabBackHandler}
            onOverlayChange={setTabOverlayOpen}
            onOpenOpportunity={(sym) => {
              setEpisode(null); setOppFocusSymbol(sym);
              navigateTab('opportunities');
            }}
          />
        )}

        {!client && tab === 'opportunities' && (
          <OpportunitiesView
            key={episode} initialSymbol={OPPORTUNITIES.find(o=>o.episode_id===episode)?.symbol ?? oppFocusSymbol} openDetail={!!episode}
            account={account}
            positions={positions}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            onRegisterBackHandler={registerTabBackHandler}
            onOverlayChange={setTabOverlayOpen}
            onOpenChart={(sym) => {
              setMarketSymbol(sym);
              navigateTab('market');
            }}
          />
        )}

        {!client && tab === 'system' && (
          <SystemView onSettings={openSettings}
            account={account}
            positions={positions}
            openOrders={simState.openOrders}
            hide={hideBalances}
            currency={currency}
            onJumpAccount={() => navigateTab('account')}
            onJumpMarket={(sym) => {
              setMarketSymbol(sym);
              navigateTab('market');
            }}
            onJumpOpportunity={(sym) => {
              setEpisode(null); setOppFocusSymbol(sym);
              navigateTab('opportunities');
            }}
            onManage={setActionTarget}
          />
        )}
        </div>
      </main>

      {isMobile && (
        <nav className="r42-bottom-nav" aria-label="移动端主导航">
          {NAV_ITEMS.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`r42-bnav-btn ${tab === item.id ? 'active' : ''}`}
              aria-current={tab === item.id ? 'page' : undefined}
              onClick={() => navigateTab(item.id)}
              data-testid={`mnav-${item.id}`}
            >
              <span className="r42-bnav-icon">
                {renderNavIcon(item.id, 19)}
                {item.id === 'system' && openIncidentsCount > 0 && <i className="r42-nav-dot" />}
              </span>
              <span>{item.shortLabel}</span>
            </button>
          ))}
        </nav>
      )}

      {settings && <SettingsSheet service={service} mobile={isMobile} close={closeSettings} theme={themePref}
        setTheme={setThemePref} texture={texture} setTexture={setTexture} hidden={hidden}
        setHidden={v=>{setHidden(v); setHideBalances(v);}} layout={posLayout} setLayout={handleChangePosLayout}
        interval={interval} setInterval={setInterval} openEpisode={openEpisode}/>}
      {!client && detailSelection && (
        <TradeDetailView
          selection={detailSelection}
          positions={positions}
          openOrders={simState.openOrders}
          orderHistory={simState.orderHistory}
          theme={resolvedTheme}
          hide={hideBalances}
          currency={currency}
          isMobile={isMobile}
          onClose={() => setDetailSelection(null)}
          onManage={(t) => setActionTarget(t)}
          onSimulateFill={handleSimulateFill}
          onOpenRelated={setDetailSelection}
        />
      )}

      {!client && actionTarget && (
        <ActionSheet
          target={actionTarget}
          positions={positions}
          openOrders={simState.openOrders}
          hide={hideBalances}
          currency={currency}
          isMobile={isMobile}
          onClose={() => setActionTarget(null)}
          onSubmitClose={handleSubmitClose}
          onSimulateFill={handleSimulateFill}
          onSaveProtection={handleSaveProtection}
          onAmendOrder={handleAmendOrder}
          onCancelOrder={handleCancelOrder}
          onDrillState={handleDrillState}
        />
      )}
    </div>
  );
}
