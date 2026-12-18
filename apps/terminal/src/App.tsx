import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  episodeId,
  resolveTradeMode,
  safeSymbol,
  unavailable,
  type Connection,
  type Frame,
  type Freshness,
  type Snapshot,
  type SymbolName,
  type ThemeName,
  type TradeMode,
} from './contracts';
import { ApiClient, ApiError, validateBase, type DataClient } from './platform/apiClient';
import { createAppLifecycle } from './platform/appLifecycle';
import { FixtureClient } from './platform/fixture';
import { createPushClient } from './platform/pushClient';
import {
  createSecureStorage,
  isNativeCapacitor,
  MemorySecureStorage,
  type SecureStorage,
} from './platform/secureStorage';
import { Icon, Status } from './components/Primitives';
import { AiAttribution } from './features/ai/AiAttribution';
import { Ops } from './features/ops/Ops';
import { Panorama } from './features/panorama/Panorama';
import { Account } from './features/risk/Account';
import { Opportunities } from './features/trade/Opportunities';

type Tab = 'market' | 'opps' | 'risk' | 'ops';
type OpsSubTab = 'ai' | 'system';

const tabs: { id: Tab; label: string; en: string }[] = [
  { id: 'market', label: '市场', en: 'Market' },
  { id: 'opps', label: '机会', en: 'Signals' },
  { id: 'risk', label: '账户', en: 'Portfolio' },
  { id: 'ops', label: 'AI·系统', en: 'AI & Ops' },
];

type State = {
  health: Snapshot;
  market: Snapshot;
  bars: Snapshot;
  opps: Snapshot;
  detail: Snapshot;
  risk: Snapshot;
  execution: Snapshot;
  incidents: Snapshot;
  ops: Snapshot;
  notifications: Snapshot;
  attribution: Snapshot;
};

const empty = (s: Freshness = 'UNAVAILABLE'): State => ({
  health: unavailable(s),
  market: unavailable(s),
  bars: unavailable(s),
  opps: unavailable(s),
  detail: unavailable(s),
  risk: unavailable(s),
  execution: unavailable(s),
  incidents: unavailable(s),
  ops: unavailable(s),
  notifications: unavailable(s),
  attribution: unavailable(s),
});

const push = createPushClient();

interface Session {
  client: DataClient;
  fixture: boolean;
  storage: SecureStorage;
  id: number;
}

const createFixture = (id = 0): Session => ({
  client: new FixtureClient(),
  fixture: true,
  storage: new MemorySecureStorage(),
  id,
});

const errorSnapshot = (e: unknown) =>
  e instanceof ApiError ? e.snapshot : unavailable('UNAVAILABLE', 'CONNECTION_OR_SCHEMA_ERROR');

function stale(s: Snapshot): Snapshot {
  return s.freshness_status === 'AVAILABLE' ? { ...s, freshness_status: 'STALE' } : s;
}

function modeBannerCopy(mode: TradeMode): string {
  if (mode === 'SIMULATION') return 'TRADE_MODE: SIMULATION (PAPER SANDBOX · LIVE ORDER DISABLED)';
  if (mode === 'LIVE_PILOT') return 'TRADE_MODE: LIVE_PILOT (PHASE I SUBMIT HARD-DISABLED · READ/PREVIEW ONLY)';
  return 'TRADE_MODE: DISABLED (PREVIEW ONLY)';
}

export function TerminalSession({
  session,
  onSettings,
  settings,
}: {
  session: Session;
  onSettings: () => void;
  settings?: React.ReactNode;
}) {
  const { client, fixture, storage } = session;
  const initial = useMemo(() => push.episodeFromUrl(location.href), []);
  const [tab, setTab] = useState<Tab>(initial ? 'opps' : 'market');
  const [opsSubTab, setOpsSubTab] = useState<OpsSubTab>('ai');
  const [theme, setTheme] = useState<ThemeName>('ouroboros');
  const [symbol, setSymbol] = useState<SymbolName>('BTCUSDT');
  const [frame, setFrame] = useState<Frame>('1h');
  const [episode, setEpisode] = useState<string | null>(initial);
  const [hide, setHide] = useState(false);
  const [data, setData] = useState<State>(() => empty());
  const [connection, setConnection] = useState<Connection>('OFFLINE');
  const [blocked, setBlocked] = useState(false);

  const selection = useRef({ symbol, frame, episode });
  selection.current = { symbol, frame, episode };
  const abort = useRef<AbortController | null>(null);
  const dead = useRef(false);
  const revoked = useRef(false);
  const serial = useRef(0);
  const latest = useRef<Promise<void> | null>(null);
  const streamAbort = useRef<AbortController | null>(null);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  const clearAuth = useCallback(
    (s: Freshness) => {
      revoked.current = true;
      abort.current?.abort();
      streamAbort.current?.abort();
      void storage.clear();
      setBlocked(true);
      setConnection('OFFLINE');
      setData(empty(s === 'REVOKED' ? 'REVOKED' : 'UNAVAILABLE'));
    },
    [storage]
  );

  const refresh = useCallback(async () => {
    if (dead.current || revoked.current) return;
    abort.current?.abort();
    const ctrl = new AbortController();
    abort.current = ctrl;
    const n = ++serial.current;
    const current = selection.current;
    const paths: Record<keyof State, string | null> = {
      health: '/v1/health',
      market: '/v1/market',
      bars: '/v1/bars?symbol=' + encodeURIComponent(current.symbol) + '&frame=' + current.frame + '&limit=160',
      opps: '/v1/opportunities',
      detail: current.episode ? '/v1/opportunities/' + encodeURIComponent(current.episode) : null,
      risk: '/v1/risk',
      execution: '/v1/execution',
      incidents: '/v1/incidents',
      ops: '/v1/ops',
      notifications: '/v1/notifications',
      attribution: '/v1/attribution',
    };
    const run = async () => {
      const entries = await Promise.all(
        Object.entries(paths).map(async ([k, path]) => {
          try {
            return [k, path ? await client.get(path, ctrl.signal) : unavailable()] as const;
          } catch (e) {
            if (!ctrl.signal.aborted && e instanceof ApiError && e.status === 401 && e.snapshot.freshness_status === 'REVOKED') {
              clearAuth('REVOKED');
            }
            return [k, errorSnapshot(e)] as const;
          }
        })
      );
      if (!ctrl.signal.aborted && !dead.current && !revoked.current && n === serial.current) {
        // Scope-matched mode banner replaces the Phase I-1 trade_mode !== 'DISABLED' auth kick;
        // live order submission remains hard-disabled in Phase I.
        const next = Object.fromEntries(entries) as State;
        setData(next);
      } else if (!dead.current && !revoked.current && n !== serial.current) {
        await latest.current;
      }
    };
    const work = run();
    latest.current = work;
    await work;
  }, [client, clearAuth]);

  useEffect(() => {
    dead.current = false;
    revoked.current = false;
    void refresh();
    const c = new AbortController();
    streamAbort.current = c;
    const onStatus = (s: Connection) => {
      if (c.signal.aborted) return;
      setConnection(s);
      if (s === 'OFFLINE') {
        setData((old) => Object.fromEntries(Object.entries(old).map(([k, v]) => [k, stale(v)])) as State);
      }
    };
    if (client instanceof ApiClient) {
      void client
        .stream(
          {
            status: onStatus,
            snapshot: refresh,
            changed: refresh,
            auth: (s) => {
              if (!c.signal.aborted) clearAuth(s);
            },
          },
          c.signal
        )
        .catch(() => {
          if (!c.signal.aborted) onStatus('OFFLINE');
        });
    }
    const lifecycle = createAppLifecycle();
    const off = lifecycle.onResume(() => {
      void refresh();
    });
    const offNativePush = push.subscribeDeviceReceipts
      ? push.subscribeDeviceReceipts((receipt) => {
          if (client.ackReceipt) {
            void client.ackReceipt(receipt).then(() => refresh());
          }
        })
      : () => {};
    const interval = setInterval(() => {
      if (document.visibilityState === 'visible') void refresh();
    }, 30000);
    return () => {
      dead.current = true;
      c.abort();
      abort.current?.abort();
      clearInterval(interval);
      off();
      offNativePush();
    };
  }, [client, refresh, clearAuth]);

  useEffect(() => {
    void refresh();
  }, [symbol, frame, episode, refresh]);

  useEffect(
    () =>
      push.subscribeLinks((id) => {
        setEpisode(id);
        setTab('opps');
      }),
    []
  );

  const openEpisode = (id: string) => {
    if (episodeId(id)) {
      setEpisode(id);
      setTab('opps');
    }
  };
  const bars =
    data.bars.symbol === symbol && data.bars.frame === frame
      ? data.bars
      : unavailable(data.bars.freshness_status === 'REVOKED' ? 'REVOKED' : 'UNAVAILABLE');
  const pick = (s: SymbolName) => {
    if (safeSymbol(s)) setSymbol(s);
  };
  const relevant = tab === 'market' ? data.market : tab === 'opps' ? data.opps : tab === 'risk' ? data.risk : data.ops;
  const tradeMode = resolveTradeMode(data.health.trade_mode);
  const toggleTheme = () => setTheme((prev) => (prev === 'ouroboros' ? 'ancient-light' : 'ouroboros'));

  return (
    <div className="terminal">
      <aside className="sidebar">
        <div className="brand">
          <div className="brandmark">
            Q<span>.</span>
          </div>
          <div>
            <b>QUANT</b>
            <small>TERMINAL / R4.2</small>
          </div>
        </div>
        <div className="sidebar-label">WORKSPACE</div>
        {tabs.map((t) => (
          <button
            key={t.id}
            className={'nav-item ' + (tab === t.id ? 'active' : '')}
            onClick={() => setTab(t.id)}
            aria-current={tab === t.id ? 'page' : undefined}
          >
            <Icon name={t.id} />
            <span>
              {t.label}
              <small>{t.en}</small>
            </span>
          </button>
        ))}
        <div className="sidebar-bottom">
          <button className="nav-item" onClick={toggleTheme} aria-label="切换主题">
            <Icon name="theme" />
            <span>{theme === 'ouroboros' ? '暗玉 Ouroboros' : '晨光 Daybreak'}</span>
          </button>
          <button className="nav-item" onClick={onSettings}>
            <Icon name="settings" />
            连接设置
          </button>
          <small>LOCAL DECISION SUPPORT</small>
        </div>
      </aside>
      <main className="main">
        <header className="topbar">
          <div className="mobile-brand">
            <div className="brandmark">
              Q<span>.</span>
            </div>
            <b>QUANT</b>
          </div>
          <div className="desktop-title">WORKSPACE / {tabs.find((t) => t.id === tab)?.en}</div>
          <div className="top-status">
            <span className={'status ' + (connection === 'LIVE_SSE' ? 'available' : 'stale')}>
              {fixture ? 'FIXTURE_MODE' : connection}
            </span>
            <Status value={relevant.freshness_status} />
            <button
              className="theme-toggle"
              aria-label="切换 R4.2 主题"
              data-testid="theme-switcher"
              onClick={toggleTheme}
            >
              {theme === 'ouroboros' ? '暗玉' : '晨光'}
            </button>
            <button
              className="icon-btn"
              aria-label={hide ? '显示金额' : '隐藏金额'}
              onClick={() => setHide(!hide)}
            >
              <Icon name="eye" />
            </button>
            <button className="icon-btn" aria-label="连接设置" onClick={onSettings}>
              <Icon name="settings" />
            </button>
          </div>
        </header>
        <div className={'modebar mode-' + tradeMode.toLowerCase()} data-testid="trade-mode-banner">
          <span>{modeBannerCopy(tradeMode)}</span>
          {fixture ? <span>示例数据 · 非实时</span> : <span>{blocked ? '授权失效 · 请重新连接' : connection}</span>}
        </div>
        {settings}
        <div className="content">
          {tab === 'market' ? (
            <Panorama
              market={data.market}
              bars={bars}
              opps={data.opps}
              risk={data.risk}
              symbol={symbol}
              frame={frame}
              onSymbol={pick}
              onFrame={setFrame}
              onEpisode={openEpisode}
              onAccount={() => setTab('risk')}
              hide={hide}
              theme={theme}
            />
          ) : tab === 'opps' ? (
            <Opportunities
              client={client}
              data={data.opps}
              detail={data.detail}
              risk={data.risk}
              episode={episode}
              onEpisode={openEpisode}
              fixture={fixture}
              tradeMode={tradeMode}
              onRefresh={refresh}
            />
          ) : tab === 'risk' ? (
            <Account
              risk={data.risk}
              execution={data.execution}
              incidents={data.incidents}
              fixture={fixture}
              hide={hide}
              tradeMode={tradeMode}
              client={client}
              onRefresh={refresh}
            />
          ) : (
            <>
              <div className="segments" role="tablist" aria-label="AI 与系统子视图">
                <button
                  role="tab"
                  aria-selected={opsSubTab === 'ai'}
                  className={opsSubTab === 'ai' ? 'active' : ''}
                  onClick={() => setOpsSubTab('ai')}
                >
                  AI 顾问与归因
                </button>
                <button
                  role="tab"
                  aria-selected={opsSubTab === 'system'}
                  className={opsSubTab === 'system' ? 'active' : ''}
                  onClick={() => setOpsSubTab('system')}
                >
                  系统运行与推送回执
                </button>
              </div>
              {opsSubTab === 'ai' ? (
                <AiAttribution
                  client={client}
                  attribution={data.attribution}
                  episode={episode}
                  fixture={fixture}
                  onRefresh={refresh}
                />
              ) : (
                <Ops
                  health={data.health}
                  ops={data.ops}
                  incidents={data.incidents}
                  pushPermission={push.permissionStatus()}
                  notifications={data.notifications}
                  client={client}
                  onRefresh={refresh}
                />
              )}
            </>
          )}
        </div>
        <footer>
          QUANT 2.0 · R4.2 {theme === 'ouroboros' ? 'OUROBOROS' : 'DAYBREAK'} · {fixture ? 'FIXTURE' : 'LIVE API'} ·{' '}
          {tradeMode}
        </footer>
      </main>
      <nav className="bottom-nav" aria-label="移动导航">
        {tabs.map((t) => (
          <button
            key={t.id}
            className={tab === t.id ? 'active' : ''}
            onClick={() => setTab(t.id)}
            aria-current={tab === t.id ? 'page' : undefined}
          >
            <Icon name={t.id} />
            <span>{t.label}</span>
          </button>
        ))}
      </nav>
    </div>
  );
}

export function App() {
  const [session, setSession] = useState<Session>(() => createFixture());
  const [open, setOpen] = useState(false);
  const [base, setBase] = useState(import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8765');
  const [token, setToken] = useState('');
  const [error, setError] = useState('');
  const count = useRef(0);

  // On Capacitor native Android, restore persisted API_BASE_URL + token on launch/post-reboot.
  useEffect(() => {
    if (!isNativeCapacitor()) return;
    let active = true;
    const storage = createSecureStorage();
    void (async () => {
      try {
        const savedBase = await storage.getApiBaseUrl();
        if (!active || !savedBase) return;
        const url = validateBase(savedBase);
        const client = new ApiClient(url, storage);
        setBase(url);
        setSession({ client, storage, fixture: false, id: ++count.current });
      } catch {
        // Ignore corrupt saved URL and fall back cleanly to FIXTURE_MODE until user reconnects.
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const fixture = () => {
    void session.storage.clear();
    setToken('');
    setSession(createFixture(++count.current));
    setOpen(false);
    setError('');
  };

  const connect = async () => {
    try {
      const url = validateBase(base);
      const storage = createSecureStorage();
      await storage.setApiBaseUrl(url);
      await storage.setToken(token);
      const client = new ApiClient(url, storage);
      if (session.storage !== storage && !isNativeCapacitor()) {
        await session.storage.clear();
      }
      setSession({ client, storage, fixture: false, id: ++count.current });
      setToken('');
      setOpen(false);
      setError('');
    } catch (e) {
      setError(e instanceof Error ? e.message : 'CONFIG_INVALID');
    }
  };

  const disconnect = () => {
    void session.storage.clear();
    const storage = createSecureStorage();
    void storage.clear();
    const client: DataClient = {
      get: async () => unavailable('UNAVAILABLE', 'DISCONNECTED'),
      preview: async () => unavailable('UNAVAILABLE', 'DISCONNECTED'),
    };
    setSession({ client, storage, fixture: false, id: ++count.current });
    setToken('');
    setOpen(false);
  };

  return (
    <TerminalSession
      key={session.id}
      session={session}
      onSettings={() => setOpen(!open)}
      settings={
        open ? (
          <section className="settings panel" aria-label="连接设置">
            <div className="split">
              <h2>连接设置</h2>
              <button
                className="secondary"
                onClick={() => {
                  setOpen(false);
                  setToken('');
                }}
              >
                关闭
              </button>
            </div>
            <p className="note">
              本机 loopback (127.0.0.1 / localhost) 可留空 Token 免密直连；远程私有 HTTPS 或已配置个人口令时请填写 Bearer Token。
            </p>
            <label>
              API_BASE_URL
              <input value={base} onChange={(e) => setBase(e.target.value)} autoComplete="off" />
            </label>
            <label>
              Bearer Token（本机 loopback 可选）
              <input
                type="password"
                autoComplete="off"
                placeholder="留空即 LOCAL_LOOPBACK 直连"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                spellCheck={false}
              />
            </label>
            {error && (
              <p className="alert" role="alert">
                {error}
              </p>
            )}
            <div className="split">
              <button className="primary" onClick={() => void connect()}>
                连接 API
              </button>
              <button className="secondary" onClick={fixture}>
                FIXTURE_MODE
              </button>
              <button className="secondary" onClick={disconnect}>
                断开
              </button>
            </div>
          </section>
        ) : undefined
      }
    />
  );
}
