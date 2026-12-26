import { SettingsSheet } from './SettingsSheet';
import { keys, persist, push, read, useService } from './session';
import { label } from './labels';
import type { SecureStorage } from '../platform/secureStorage';
import { createAppLifecycle } from '../platform/appLifecycle';
import { syncSystemBarsForTheme } from '../platform/systemUi';
import type { Frame } from '../contracts';
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import type { DisplayCurrency, UniverseSymbol } from '../types/terminal';
import { LiveAccountView } from './account/LiveAccountView';
import type { R42ActionTarget, R42DetailSelection } from './account/types';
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
import { LiveMarketView } from './market/LiveMarketView';
import { LiveOpportunitiesView } from './opportunities/LiveOpportunitiesView';
import { LiveSystemView } from './system/LiveSystemView';

const StrategyCenterView = lazy(() => import('./strategies/StrategyCenterView'));
const demo = import.meta.env.DEV ? await import('./demo') : null;
const useSimulator = demo?.useSimulator ?? (() => null);
const LIVE_NAV: { id: R42Tab; label: string; shortLabel: string }[] = [
  { id: 'account', label: '账户', shortLabel: '账户' },
  { id: 'market', label: '行情', shortLabel: '行情' },
  { id: 'opportunities', label: '策略', shortLabel: '策略' },
  { id: 'system', label: '系统', shortLabel: '系统' },
];
const DEMO_NAV: { id: R42Tab; label: string; shortLabel: string }[] = [
  { id: 'account', label: '账户与交易', shortLabel: '账户' },
  { id: 'market', label: '行情工作台', shortLabel: '行情' },
  { id: 'opportunities', label: '交易机会', shortLabel: '机会' },
  { id: 'system', label: 'AI 与系统', shortLabel: 'AI' },
];


export function R42App({initialBase = null,initialStorage}: {initialBase?:string|null;initialStorage?:SecureStorage}) {
  const sim = useSimulator();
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
  const [requestedTab, setTab] = useState<R42Tab>(readInitialTab);
  const [marketSymbol, setMarketSymbol] = useState<UniverseSymbol>('BTCUSDT');
  const service = useService(initialBase,interval,marketSymbol,frame,initialStorage,requestedTab === 'market');
  const {client,data,connected,mode} = service;
  const offlineDemo = !!demo && !client;
  const ready = !client || data.risk.as_of_ms != null || connected;
  useEffect(() => {
    const root = document.documentElement;
    if (root.dataset.ornaments) return;
    // Let the first account paint take priority over the two full-resolution masks.
    const timer = window.setTimeout(() => { root.dataset.ornaments = 'ready'; }, ready ? 100 : 3000);
    return () => window.clearTimeout(timer);
  }, [ready]);
  const nav = offlineDemo ? DEMO_NAV : LIVE_NAV;
  const tab = requestedTab;
  const [showOpportunities, setShowOpportunities] = useState(!!episode);
  const [tabDir, setTabDir] = useState<'none' | 'left' | 'right'>('none');
  const tabBackHandlerRef = useRef<(() => boolean) | null>(null);
  const registerTabBackHandler = useCallback((handler: (() => boolean) | null) => {
    tabBackHandlerRef.current = handler;
  }, []);
  const navigateTab = useCallback((next: R42Tab, dir?: 'left' | 'right') => {
    setTab((prev) => {
      if (prev === next) return prev;
      if (dir) {
        setTabDir(dir);
      } else {
        const ids = nav.map(item => item.id);
        setTabDir(ids.indexOf(next) > ids.indexOf(prev) ? 'left' : 'right');
      }
      return next;
    });
  }, [nav]);
  const [themePref, setThemePref] = useState<ThemePref>(readInitialThemePref);
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(() => resolveTheme(readInitialThemePref()));
  const [posLayout, setPosLayout] = useState<PositionLayoutMode>(readInitialPosLayout);
  const [hideBalances, setHideBalances] = useState(hidden);
  const [currency, setCurrency] = useState<DisplayCurrency>('USDT');
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth <= 960 : false
  );

  const [oppFocusSymbol, setOppFocusSymbol] = useState<UniverseSymbol | null>(null);

  const openEpisode = useCallback((id:string) => {
    setEpisode(id);
    setShowOpportunities(true);
    setTab('opportunities');
    setSettings(false);
    setActionTarget(null);
    setDetailSelection(null);
  },[]);
  useEffect(() => push.subscribeLinks(openEpisode),[openEpisode]);
  useEffect(() => { if (episode) setTab('opportunities'); },[episode,offlineDemo]);
  useEffect(() => { setActionTarget(null); setDetailSelection(null); },[client]);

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
      syncSystemBarsForTheme(next);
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

  const openIncidentsCount = client ? data.incidents.filter(i=>i.state === 'OPEN').length : sim?.account.unprotected_positions.length ?? 0;

  return (
    <div className="r42-shell" data-r42-app="quant-r42" data-resolved-theme={resolvedTheme}>
      <header className="r42-topbar">
        <div className="r42-topbar-inner">
          <div className="r42-brand" onClick={() => setTab('account')} role="button" tabIndex={0}>
            <BrandMark size={isMobile ? 23 : 26} />
            <div className="r42-brand-word">
              <strong>QUANT</strong>
              <span className="r42-brand-sub" data-testid="sim-mode-badge">
                {offlineDemo ? '演示' : connected ? label(mode,'仅预览') : '已断开'}
              </span>
            </div>
          </div>

          {!isMobile && (
            <nav className="r42-nav" aria-label="主导航">
              {nav.map((item) => (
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
            {offlineDemo && <div className="r42-curr-group" role="group" aria-label="计价单位">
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

      <main className="r42-main" id="r42-main">
        <div
          key={`${client ? 'live' : 'offline'}-${tab}`}
          className={`r42-tab-stage ${tabDir === 'left' ? 'enter-from-right' : tabDir === 'right' ? 'enter-from-left' : ''}`}
        >
        {!client && !demo && <section className="r42-surface r42-diag-card r42-stack">
          <h3>服务未连接</h3>
          <button className="r42-btn primary" onClick={openSettings}>打开连接设置</button>
        </section>}
        {client && <div className="r42-stack" key={service.base + ':' + (data.account.freshness_status === 'REVOKED')}>
          <div className="r42-section-head">
            <span className="r42-muted-xs">{connected ? label(service.status) : data.account.freshness_status === 'REVOKED' ? '授权失效' : '服务未连接'}</span>
            <button className="r42-btn subtle sm" onClick={service.refresh}>刷新</button>
          </div>
          {tab === 'account' && <LiveAccountView data={data} hide={hideBalances} layout={posLayout} mobile={isMobile}/>}
          {tab === 'market' && <LiveMarketView service={service} symbol={marketSymbol} select={setMarketSymbol}
            theme={resolvedTheme} frame={frame} setFrame={setFrame} mobile={isMobile}/>}
          {tab === 'system' && <LiveSystemView service={service} onSettings={openSettings} hide={hideBalances}/>}
          {tab === 'opportunities' && <>
            <div className="r42-section-head">
              <h3>策略中心</h3>
              <div className="r42-segmented" role="group" aria-label="策略视图">
                <button aria-pressed={!showOpportunities} className={!showOpportunities ? 'active' : ''}
                  onClick={()=>{setEpisode(null);setShowOpportunities(false);}}>策略组合</button>
                <button aria-pressed={showOpportunities} className={showOpportunities ? 'active' : ''}
                  onClick={()=>setShowOpportunities(true)}>交易机会</button>
              </div>
            </div>
            {!showOpportunities && <Suspense fallback={<span role="status">正在加载策略组合…</span>}>
              <StrategyCenterView service={service}/>
            </Suspense>}
            {showOpportunities && <LiveOpportunitiesView service={service} episode={episode} select={setEpisode}
            hide={hideBalances} isMobile={isMobile} onRegisterBackHandler={registerTabBackHandler}
            onChart={sym=>{setMarketSymbol(sym); navigateTab('market');}}/>}
          </>}

        </div>}
        {demo && sim && !client && tab === 'account' && (
          <demo.AccountView
            account={sim.account}
            positions={sim.positions}
            openOrders={sim.simState.openOrders}
            orderHistory={sim.simState.orderHistory}
            fills={sim.simState.fills}
            simLogs={sim.simState.simLogs}
            theme={resolvedTheme}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            posLayout={posLayout}
            onChangePosLayout={handleChangePosLayout}
            onSelectDetail={setDetailSelection}
            onManage={setActionTarget}
            onSimulateFill={sim.handleSimulateFill}
            onResetFixtures={() => {sim.handleResetFixtures(); setActionTarget(null); setDetailSelection(null);}}
          />
        )}

        {demo && sim && !client && tab === 'market' && (
          <demo.MarketView
            symbol={marketSymbol}
            onSelectSymbol={setMarketSymbol}
            positions={sim.positions}
            theme={resolvedTheme}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            onSelectDetail={setDetailSelection}
            onManage={setActionTarget}
            onRegisterBackHandler={registerTabBackHandler}
            onOpenOpportunity={(sym) => {
              setEpisode(null); setOppFocusSymbol(sym);
              navigateTab('opportunities');
            }}
          />
        )}

        {demo && sim && !client && tab === 'opportunities' && (
          <demo.OpportunitiesView
            key={episode} initialSymbol={demo.OPPORTUNITIES.find(o=>o.episode_id===episode)?.symbol ?? oppFocusSymbol} openDetail={!!episode}
            account={sim.account}
            positions={sim.positions}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
            onRegisterBackHandler={registerTabBackHandler}
            onOpenChart={(sym) => {
              setMarketSymbol(sym);
              navigateTab('market');
            }}
          />
        )}

        {demo && sim && !client && tab === 'system' && (
          <demo.SystemView onSettings={openSettings}
            account={sim.account}
            positions={sim.positions}
            openOrders={sim.simState.openOrders}
            hide={hideBalances}
            currency={currency}
            isMobile={isMobile}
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
        <nav className="r42-bottom-nav" style={{gridTemplateColumns: `repeat(${nav.length}, 1fr)`}} aria-label="移动端主导航">
          {nav.map((item) => (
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
      {demo && sim && !client && detailSelection && (
        <demo.TradeDetailView
          selection={detailSelection}
          positions={sim.positions}
          openOrders={sim.simState.openOrders}
          orderHistory={sim.simState.orderHistory}
          theme={resolvedTheme}
          hide={hideBalances}
          currency={currency}
          isMobile={isMobile}
          onClose={() => setDetailSelection(null)}
          onManage={(t) => setActionTarget(t)}
          onSimulateFill={sim.handleSimulateFill}
          onOpenRelated={setDetailSelection}
        />
      )}

      {demo && sim && !client && actionTarget && (
        <demo.ActionSheet
          target={actionTarget}
          positions={sim.positions}
          openOrders={sim.simState.openOrders}
          hide={hideBalances}
          currency={currency}
          isMobile={isMobile}
          onClose={() => setActionTarget(null)}
          onSubmitClose={sim.handleSubmitClose}
          onSimulateFill={sim.handleSimulateFill}
          onSaveProtection={sim.handleSaveProtection}
          onAmendOrder={sim.handleAmendOrder}
          onCancelOrder={sim.handleCancelOrder}
          onDrillState={sim.handleDrillState}
        />
      )}
    </div>
  );
}
