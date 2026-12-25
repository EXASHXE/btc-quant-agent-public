import { decimal, list, obj, safeSymbol, stamp } from "../contracts";
import { chineseText } from "./labels";
import type { Service } from "./session";
import { label } from './labels';
import { LiveVsShadowAttributionCard } from './PortfolioAttributionPanel';
import { useRef, useState } from 'react';
import { MARKET_SYMBOLS, OPPORTUNITIES, OPS_SNAPSHOT } from '../data/fixtures';
import type { DisplayCurrency, UniverseSymbol } from '../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../utils/format';
import type { R42ActionTarget } from './AccountView';
import { useHorizontalTabSwipe } from './gestures';
import { baseAsset, formatShortStamp, oppStatusText, regimeText, sideText } from './helpers';
import { IconAlert, IconAssistant, IconChevronRight, IconShield } from './Icons';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from './simEngine';

type BriefTopic = 'positions' | 'protection' | 'opportunity' | 'market' | 'performance' | 'alerts';
const SYSTEM_TABS = ['assistant', 'diagnostics'] as const;
type SystemSubTab = (typeof SYSTEM_TABS)[number];

const TOPICS: { id: BriefTopic; label: string; question: string; sub: string }[] = [
  {
    id: 'protection',
    label: '核查止损与 Fixed-R',
    question: '帮我核查当前持仓的止损保护覆盖和组合 Fixed-R 风险余量。',
    sub: '止损距离风险与未受保护缺口',
  },
  {
    id: 'positions',
    label: '复盘持仓与敞口',
    question: '汇总我当前的持仓结构、有效杠杆和浮盈亏分布。',
    sub: '仓位、杠杆与盈亏结构',
  },
  {
    id: 'opportunity',
    label: '解读 BTC 可审查机会',
    question: '解读当前 趋势策略的可审查机会、关键价位和失效边界。',
    sub: '趋势入场带与动态试算上下文',
  },
  {
    id: 'market',
    label: '多周期市场结构',
    question: '总结 5 个交易标的的多周期趋势共振与分歧情况。',
    sub: '5 合约 1D–15m 趋势对齐',
  },
  {
    id: 'performance',
    label: '收益与费用归因',
    question: '复盘近 30 日账户净收益、最大回撤与手续费/资金费成本。',
    sub: '30D 回报、回撤与成本拆解',
  },
  {
    id: 'alerts',
    label: '排查异常与陈旧数据',
    question: '检查当前是否存在未确认风险告警或陈旧行情快照。',
    sub: '保护告警与数据新鲜度',
  },
];

export function SystemView({
  account,
  positions,
  openOrders,
  hide,
  currency,
  isMobile = false,
  onSettings,
  onJumpAccount,
  onJumpMarket,
  onJumpOpportunity,
  onManage,
}: {
  account: DerivedAccount;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile?: boolean;
  onSettings: () => void;
  onJumpAccount: () => void;
  onJumpMarket: (sym: UniverseSymbol) => void;
  onJumpOpportunity: (sym: UniverseSymbol) => void;
  onManage: (target: R42ActionTarget) => void;
}) {
  const [subTab, setSubTab] = useState<SystemSubTab>('assistant');
  const [subTabDir, setSubTabDir] = useState<'left' | 'right' | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const subTabStageRef = useRef<HTMLDivElement>(null);
  const changeSubTab = (next: SystemSubTab, dir?: 'left' | 'right') => {
    setSubTab((prev) => {
      if (prev === next) return prev;
      setSubTabDir(dir ?? (SYSTEM_TABS.indexOf(next) > SYSTEM_TABS.indexOf(prev) ? 'left' : 'right'));
      return next;
    });
  };
  useHorizontalTabSwipe({
    enabled: isMobile,
    tabs: SYSTEM_TABS,
    activeTab: subTab,
    onChangeTab: (next, dir) => {
      setSubTabDir(dir);
      setSubTab(next);
    },
    containerRef: rootRef,
    stageRef: subTabStageRef,
  });
  const [threadTopics, setThreadTopics] = useState<BriefTopic[]>(['protection']);

  const btcOpp = OPPORTUNITIES.find((o) => o.market_status === 'ELIGIBLE') ?? OPPORTUNITIES[0];
  const staleMarkets = MARKET_SYMBOLS.filter((m) => m.freshness_status === 'STALE');
  const openIncidents = account.active_incidents.filter((i) => i.state === 'OPEN');

  const askTopic = (id: BriefTopic) => {
    setThreadTopics((prev) => {
      const without = prev.filter((t) => t !== id);
      return [...without, id].slice(-3); // Keep last 3 contextual turns cleanly readable
    });
  };

  const buildReply = (topic: BriefTopic) => {
    if (topic === 'protection') {
      const unp = account.unprotected_positions;
      const remLabel =
        account.fixed_r.remaining_budget_usdt === null
          ? '受限（缺止损阻断）'
          : `${formatMoney(account.fixed_r.remaining_budget_usdt, { hide, currency })} ${currency}`;
      return {
        title: '止损覆盖与 Fixed-R 止损距离风险核查',
        summary:
          unp.length === 0
            ? `全部 ${positions.length} 笔在途持仓均已配置有效条件止损单，按标记价至止损价（含 10bps 费滑点）核算的组合止损风险为 ${formatMoney(
                account.fixed_r.known_stop_risk_usdt,
                { hide, currency }
              )} ${currency}（占 6% 上限的 ${account.fixed_r.utilization_pct}%），剩余风险余量 ${remLabel}。`
            : `在途 ${positions.length} 笔持仓中，${account.protected_count} 笔已受止损保护（已量化止损距离风险 ${formatMoney(
                account.fixed_r.known_stop_risk_usdt,
                { hide, currency }
              )} ${currency}）；但 ${unp.map((p) => baseAsset(p.symbol)).join('、')} 缺少有效止损，系统已按风控合约暂停核算组合净余量。`,
        metrics: [
          { label: '已保护持仓', value: `${account.protected_count} / ${positions.length}` },
          {
            label: '已量化止损风险',
            value: `${formatMoney(account.fixed_r.known_stop_risk_usdt, { hide, currency })} ${currency}`,
          },
          {
            label: '组合净余量 (6%上限)',
            value: remLabel,
            tone: account.fixed_r.remaining_budget_usdt === null ? 'warn' : 'positive',
          },
          {
            label: '未闭环告警',
            value: `${openIncidents.length} 项`,
            tone: openIncidents.length > 0 ? 'warn' : 'positive',
          },
        ],
        bullets: positions.map(
          (p) =>
            `${baseAsset(p.symbol)}：${
              p.stop_risk_usdt
                ? `止损 ${formatPrice(p.sl_price, hide)} · 1R 风险 ${formatMoney(p.stop_risk_usdt, { hide, currency })} ${currency}`
                : '未设有效止损（风险无上限）'
            }${p.tp_targets.length > 0 ? ` · ${p.tp_targets.length} 档止盈` : ''}`
        ),
        actions: [
          ...(unp[0]
            ? [
                {
                  label: `立即为 ${baseAsset(unp[0].symbol)} 补设止损`,
                  primary: true,
                  onClick: () => onManage({ action: 'SET_TP_SL', positionId: unp[0].position_id }),
                },
              ]
            : []),
          { label: '前往账户持仓台账', primary: unp.length === 0, onClick: onJumpAccount },
        ],
      };
    }

    if (topic === 'positions') {
      const longCount = positions.filter((p) => p.side === 'LONG').length;
      const shortCount = positions.filter((p) => p.side === 'SHORT').length;
      const bestPos = [...positions].sort(
        (a, b) => Number(b.unrealized_pnl_usdt) - Number(a.unrealized_pnl_usdt)
      )[0];
      return {
        title: '当前持仓结构与风险敞口复盘',
        summary: `当前共持有 ${positions.length} 笔永续持仓（${longCount} 多 / ${shortCount} 空），总名义敞口 ${formatMoney(
          account.gross_exposure_usdt,
          { hide, currency }
        )} ${currency}，有效杠杆 ${hide ? '••' : `${account.effective_leverage}x`}，保证金占用率 ${
          account.margin_ratio_pct
        }%。`,
        metrics: [
          {
            label: '账户总权益',
            value: `${formatMoney(account.total_equity_usdt, { hide, currency })} ${currency}`,
          },
          {
            label: '在途浮盈亏',
            value: `${formatMoney(account.total_unrealized_pnl_usdt, { hide, currency, signed: true })} ${currency}`,
            tone: signedTone(account.total_unrealized_pnl_usdt),
          },
          { label: '有效杠杆', value: hide ? '••' : `${account.effective_leverage}x` },
          {
            label: '领涨持仓',
            value: bestPos
              ? `${baseAsset(bestPos.symbol)} ${formatMoney(bestPos.unrealized_pnl_usdt, { hide, currency, signed: true })}`
              : '暂无',
            tone: bestPos ? signedTone(bestPos.unrealized_pnl_usdt) : undefined,
          },
        ],
        bullets: positions.map(
          (p) =>
            `${baseAsset(p.symbol)} ${sideText(p.side)} ${p.leverage}x · 数量 ${hide ? '••••' : p.qty} · 浮盈 ${formatMoney(
              p.unrealized_pnl_usdt,
              { hide, currency, signed: true }
            )} ${currency}`
        ),
        actions: [{ label: '查看账户与持仓模块', primary: true, onClick: onJumpAccount }],
      };
    }

    if (topic === 'opportunity') {
      return {
        title: `趋势策略机会解读 · ${baseAsset(btcOpp.symbol)}`,
        summary: `当前仅 ${baseAsset(btcOpp.symbol)} 处于「可审查」状态：1D/4H/1H 三周期多头对齐，价格回踩至 ${formatPrice(
          btcOpp.entry_low,
          hide
        )}–${formatPrice(btcOpp.entry_high, hide)} 入场带内，净盈亏比 ${btcOpp.net_rr}。SOL 处于观察期，ETH 周期冲突无机会。`,
        metrics: [
          { label: '权威状态', value: oppStatusText(btcOpp.market_status), tone: 'positive' },
          { label: '入场参考带', value: `${formatPrice(btcOpp.entry_low, hide)}–${formatPrice(btcOpp.entry_high, hide)}` },
          { label: '失效止损', value: formatPrice(btcOpp.hard_stop, hide), tone: 'negative' },
          { label: '净盈亏比', value: btcOpp.net_rr, tone: 'positive' },
        ],
        bullets: OPPORTUNITIES.map((o) => `${baseAsset(o.symbol)} [${oppStatusText(o.market_status)}]：${o.invalidation_note}`),
        actions: [
          {
            label: `打开 ${baseAsset(btcOpp.symbol)} 机会审查`,
            primary: true,
            onClick: () => onJumpOpportunity(btcOpp.symbol),
          },
          { label: '查看 BTC K 线策略带', primary: false, onClick: () => onJumpMarket('BTCUSDT') },
        ],
      };
    }

    if (topic === 'market') {
      const alignedLong = MARKET_SYMBOLS.filter(
        (m) => m.regimes['1d'] === 'TREND_UP' && m.regimes['4h'] === 'TREND_UP' && m.regimes['1h'] === 'TREND_UP'
      );
      return {
        title: '5 合约多周期趋势结构总览',
        summary: `${alignedLong.map((m) => baseAsset(m.symbol)).join('、')} 保持 1D/4H/1H 顺势多头共振；ETH 1D 震荡与 4H 偏空冲突；观察池 LINK 快照延迟 3 分钟，已标记陈旧提示。`,
        metrics: [
          { label: '多头共振标的', value: `${alignedLong.length} / 5` },
          { label: '核心标的', value: 'BTC · ETH · SOL' },
          { label: '观察池', value: 'HYPE · LINK' },
          {
            label: '行情异常',
            value: staleMarkets.length > 0 ? `${staleMarkets.map((m) => baseAsset(m.symbol)).join('、')} 陈旧` : '正常',
            tone: staleMarkets.length > 0 ? 'warn' : 'positive',
          },
        ],
        bullets: MARKET_SYMBOLS.map(
          (m) =>
            `${baseAsset(m.symbol)}（${formatPrice(m.mark_price, hide)}）：1D ${regimeText(
              m.regimes['1d']
            )} · 4H ${regimeText(m.regimes['4h'])} · 1H ${regimeText(m.regimes['1h'])} · 15m ${regimeText(
              m.regimes['15m']
            )}`
        ),
        actions: [{ label: '前往行情工作台', primary: true, onClick: () => onJumpMarket('BTCUSDT') }],
      };
    }

    if (topic === 'performance') {
      return {
        title: '近 30 日绩效与成本归因',
        summary: `近 30 日净收益 ${formatMoney(account.period_net_pnl_usdt['30D'], {
          hide,
          currency,
          signed: true,
        })} ${currency}，最大回撤 ${account.period_max_drawdown_pct['30D']}%；期间交易手续费 ${formatMoney(
          account.period_fees_usdt['30D'],
          { hide, currency }
        )}，资金费净额 ${formatMoney(account.period_funding_usdt['30D'], { hide, currency, signed: true })}。`,
        metrics: [
          {
            label: '今日已实现',
            value: `${formatMoney(account.today_realized_pnl_usdt, { hide, currency, signed: true })} ${currency}`,
            tone: signedTone(account.today_realized_pnl_usdt),
          },
          {
            label: '30D 净收益',
            value: `${formatMoney(account.period_net_pnl_usdt['30D'], { hide, currency, signed: true })} ${currency}`,
            tone: signedTone(account.period_net_pnl_usdt['30D']),
          },
          { label: '30D 最大回撤', value: `${account.period_max_drawdown_pct['30D']}%`, tone: 'negative' },
          {
            label: '30D 费用 / 资金费',
            value: `${formatMoney(account.period_fees_usdt['30D'], { hide, currency })} / ${formatMoney(
              account.period_funding_usdt['30D'],
              { hide, currency, signed: true }
            )}`,
          },
        ],
        bullets: [
          `钱包已结算结余：${formatMoney(account.wallet_balance_usdt, { hide, currency })} ${currency}`,
          '净值曲线已将周期内示例入金 (+2,000 USDT) 与累计交易收益分列核算。',
        ],
        actions: [{ label: '查看账户绩效图表', primary: true, onClick: onJumpAccount }],
      };
    }

    return {
      title: '风险告警与数据健康排查',
      summary: `当前检出 ${openIncidents.length} 项待处理持仓保护告警、${account.fixed_r.pending_unprotected_orders.length} 笔未附止损开仓挂单与 ${staleMarkets.length} 项陈旧行情快照；底层采集服务心跳正常。`,
      metrics: [
        { label: '保护缺口告警', value: `${openIncidents.length} 项`, tone: openIncidents.length > 0 ? 'warn' : 'positive' },
        {
          label: '未附止损挂单',
          value: `${account.fixed_r.pending_unprotected_orders.length} 笔`,
          tone: account.fixed_r.pending_unprotected_orders.length > 0 ? 'warn' : 'positive',
        },
        { label: '陈旧行情', value: `${staleMarkets.length} 项`, tone: staleMarkets.length > 0 ? 'warn' : 'positive' },
        { label: '活跃委托总数', value: `${openOrders.length} 笔` },
      ],
      bullets: [
        ...openIncidents.map((inc) => `[保护缺口] ${inc.summary}`),
        ...account.fixed_r.pending_unprotected_orders.map(
          (o) => `[挂单提醒] ${baseAsset(o.symbol)} 限价开仓单 (${o.qty} @ ${o.price}) 未关联保护性止损`
        ),
        ...staleMarkets.map((m) => `[行情陈旧] ${baseAsset(m.symbol)} 快照停留于 ${formatShortStamp(m.as_of_ms)} UTC`),
      ],
      actions: [
        { label: '打开系统诊断与运行状态', primary: false, onClick: () => changeSubTab('diagnostics') },
      ],
    };
  };

  const latestTopic = threadTopics[threadTopics.length - 1];

  return (
    <div ref={rootRef} className="r42-stack" data-testid="system-view-root">
      <div className="r42-sys-bar">
        <div className="r42-underline-tabs" role="tablist" aria-label="AI与系统视图切换">
          <button
            type="button"
            role="tab"
            aria-selected={subTab === 'assistant'}
            className={`r42-utab ${subTab === 'assistant' ? 'active' : ''}`}
            onClick={() => changeSubTab('assistant')}
            data-testid="sys-tab-assistant"
          >
            AI 投研与决策支持
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={subTab === 'diagnostics'}
            className={`r42-utab ${subTab === 'diagnostics' ? 'active' : ''}`}
            onClick={() => changeSubTab('diagnostics')}
            data-testid="sys-tab-diagnostics"
          >
            系统诊断与运行状态
            {openIncidents.length > 0 && <span className="r42-count r42-num">{openIncidents.length}</span>}
          </button>
        </div>

        <button className="r42-btn subtle sm" onClick={onSettings}>设置</button>
        <div className="r42-sys-status-pill" data-testid="ai-offline-status">
          <span className="r42-dot warn" />
          <span>AI 未连接 · 演示数据</span>
        </div>
      </div>

      <div
        key={subTab}
        ref={subTabStageRef}
        className={`r42-tab-stage ${subTabDir === 'left' ? 'enter-from-right' : subTabDir === 'right' ? 'enter-from-left' : ''}`}
      >
      {subTab === 'assistant' ? (
        <section className="r42-ai-layout" aria-label="AI 投研与决策支持工作台">
          {/* Prompt Rail (Vertical List on Desktop, Scrollable Pill Strip on Mobile) */}
          <div className="r42-ai-prompts" role="tablist" aria-label="快捷投研提问">
            <div className="r42-ai-prompts-head">
              <div className="r42-sym-line">
                <IconAssistant size={17} />
                <strong>快捷决策提问</strong>
              </div>
              <p className="r42-row-sub">实时读取本地账户、持仓止损与行情快照，不伪造 AI 推理</p>
            </div>

            {TOPICS.map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={latestTopic === t.id}
                className={`r42-prompt-btn ${latestTopic === t.id ? 'active' : ''}`}
                onClick={() => askTopic(t.id)}
                data-testid={`ai-topic-${t.id}`}
              >
                <div>
                  <strong>{t.label}</strong>
                  <span>{t.sub}</span>
                </div>
                <IconChevronRight size={14} />
              </button>
            ))}
          </div>

          {/* Conversational Decision-Support Thread Canvas */}
          <div className="r42-surface r42-ai-canvas" data-testid="ai-briefing-canvas">
            <div className="r42-ai-thread">
              {threadTopics.map((tid) => {
                const topicMeta = TOPICS.find((x) => x.id === tid)!;
                const reply = buildReply(tid);
                return (
                  <div className="r42-ai-turn" key={tid}>
                    {/* User Question Bubble */}
                    <div className="r42-user-bubble">
                      <span>{topicMeta.question}</span>
                    </div>

                    {/* Deterministic Assistant Reply Card */}
                    <div className="r42-assistant-bubble">
                      <div className="r42-assistant-head">
                        <div className="r42-sym-line">
                          <IconAssistant size={15} className="r42-accent-icon" />
                          <strong>{reply.title}</strong>
                        </div>
                        <span className="r42-sub-tag" data-testid="ai-card-source-badge">规则摘要</span>
                      </div>

                      <p className="r42-ai-summary">{reply.summary}</p>

                      <div className="r42-ai-metrics r42-num">
                        {reply.metrics.map((m) => (
                          <div key={m.label} className="r42-ai-metric">
                            <span>{m.label}</span>
                            <strong
                              className={
                                m.tone === 'warn'
                                  ? 'r42-warn-text'
                                  : m.tone === 'positive'
                                  ? 'positive'
                                  : m.tone === 'negative'
                                  ? 'negative'
                                  : ''
                              }
                            >
                              {m.value}
                            </strong>
                          </div>
                        ))}
                      </div>

                      <details className="r42-disclosure" open={tid === latestTopic}>
                        <summary>展开明细依据 ({reply.bullets.length})</summary>
                        <ul className="r42-ai-bullets-list">
                          {reply.bullets.map((line) => (
                            <li key={line}>{line}</li>
                          ))}
                        </ul>
                      </details>

                      <div className="r42-ai-actions">
                        {reply.actions.map((act) => (
                          <button
                            key={act.label}
                            type="button"
                            className={`r42-btn ${act.primary ? 'primary' : 'subtle'} sm`}
                            onClick={act.onClick}
                          >
                            {act.label}
                          </button>
                        ))}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>

            {/* Honest Offline Composer Boundary */}
            <div className="r42-ai-composer" aria-label="在线对话输入边界说明">
              <input
                type="text"
                disabled
                value=""
                placeholder="选择快捷问题查看演示摘要"
                aria-label="在线 AI 对话输入框（离线已禁用）"
              />
              <button type="button" className="r42-btn subtle sm" disabled>
                离线不可用
              </button>
            </div>
          </div>
        </section>
      ) : (
        <section className="r42-diag-grid" aria-label="系统诊断与运行状态" data-testid="system-diagnostics-panel">
          <div className="r42-surface r42-diag-card span-2">
            <div className="r42-section-head">
              <h3>保护与风控事件</h3>
              <span className={`r42-pill ${openIncidents.length > 0 ? 'warn' : 'long'}`}>
                {openIncidents.length > 0 ? `${openIncidents.length} 项待确认` : '全部已闭环'}
              </span>
            </div>
            <div className="r42-inc-list">
              {account.active_incidents.map((inc) => (
                <div key={inc.id} className={`r42-inc-row ${inc.state.toLowerCase()}`}>
                  <div className="r42-guard-row">
                    {inc.state === 'OPEN' ? <IconAlert size={15} /> : <IconShield size={15} />}
                    <div>
                      <div className="r42-sym-line">
                        <strong>{inc.symbol === 'SYSTEM' ? '系统' : baseAsset(inc.symbol)}</strong>
                        <span className={`r42-pill ${inc.state === 'OPEN' ? 'warn' : 'muted'} xs`}>
                          {inc.state === 'OPEN' ? '待处理' : '已恢复'}
                        </span>
                        <span className="r42-muted-xs r42-mono">{label(inc.alert_type)}</span>
                      </div>
                      <p className="r42-row-sub" style={{ marginTop: 3 }}>
                        {inc.summary}
                      </p>
                    </div>
                  </div>
                  <span className="r42-muted-xs r42-num">{formatShortStamp(inc.last_seen_ms)}</span>
                </div>
              ))}
            </div>
          </div>

          <div className="r42-surface r42-diag-card">
            <div className="r42-section-head">
              <h3>运行边界与安全闸门</h3>
              <span className="r42-sub-tag">只读锁定</span>
            </div>
            <div className="r42-ledger-kv compact r42-mono">
              {OPS_SNAPSHOT.gates.map((g) => (
                <div key={g.key}>
                  <span>{label(g.key)}</span>
                  <strong>{label(g.value)}</strong>
                </div>
              ))}
            </div>
          </div>

          <div className="r42-surface r42-diag-card">
            <div className="r42-section-head">
              <h3>采集守护与链路心跳</h3>
              <span className="r42-pill long xs">正常</span>
            </div>
            <div className="r42-ledger-kv compact r42-num">
              <div>
                <span>行情扫描</span>
                <strong>
                  {label(OPS_SNAPSHOT.radar.tick_state)} · {OPS_SNAPSHOT.radar.cycles} 周期
                </strong>
              </div>
              <div>
                <span>保护核验</span>
                <strong>
                  {openIncidents.length > 0 ? `${openIncidents.length} 项待处理` : '已保护'} ·{' '}
                  {OPS_SNAPSHOT.guardian.cycles} 周期
                </strong>
              </div>
              <div>
                <span>网络传输抖动 (近一小时)</span>
                <strong>
                  {OPS_SNAPSHOT.transport.failures} / {OPS_SNAPSHOT.transport.runs} (
                  {(Number(OPS_SNAPSHOT.transport.wire_failure_rate) * 100).toFixed(1)}%)
                </strong>
              </div>
              <div>
                <span>AI 服务</span>
                <strong className="r42-warn-text">暂未连接</strong>
              </div>
            </div>
          </div>

          <div className="r42-surface-quiet r42-diag-card">
            <div className="r42-section-head">
              <h3>已注册只读投研工具 ({OPS_SNAPSHOT.ai_option_c.tools_registered.length})</h3>
            </div>
            <div className="r42-tag-cloud r42-mono">
              {OPS_SNAPSHOT.ai_option_c.tools_registered.map((tool) => (
                <span key={tool} className="r42-sub-tag">
                  {label(tool)}
                </span>
              ))}
            </div>
            <p className="r42-muted-xs" style={{ marginTop: 10 }}>
              {OPS_SNAPSHOT.ai_option_c.reason}
            </p>
          </div>

          <div className="r42-surface-quiet r42-diag-card">
            <div className="r42-section-head">
              <h3>本地持久化存储 ({OPS_SNAPSHOT.databases.length})</h3>
            </div>
            <div className="r42-ledger-kv compact r42-mono">
              {OPS_SNAPSHOT.databases.map((db) => (
                <div key={db.name}>
                  <span>{label(db.name)}</span>
                  <strong>
                    {db.mode.startsWith('RO') ? '只读' : '可读写'} · {db.size_kb} 千字节
                  </strong>
                </div>
              ))}
            </div>
          </div>
        </section>
      )}
      </div>
    </div>
  );
}

export function LiveSystemView({service,onSettings,hide}:{service:Service;onSettings:()=>void;hide:boolean}) {
  const {client,data} = service;
  const [prompt,setPrompt] = useState('');
  const [answer,setAnswer] = useState('');
  const [pending,setPending] = useState(false);
  const [receipts,setReceipts] = useState<Record<string,string>>({});
  async function send() {
    if (!client || pending || !prompt.trim()) return;
    setPending(true);
    setAnswer('');
    let output = '';
    try {
      const result = await client.runAi({prompt:prompt.trim(),stream:true},event=>{
        if (event.event === 'token' && typeof event.data.delta === 'string') output += event.data.delta;
      });
      setAnswer(chineseText(result.advisory_text || output || '暂无回复'));
    } catch { setAnswer('暂时无法获取回复'); }
    finally { setPending(false); }
  }
  async function acknowledge(key:string,revision:number) {
    if (!client) return;
    const update = (status:string) => setReceipts(old=>({...old,[key]:status}));
    update('发送中');
    try {
      await client.ackReceipt({dedupe_key:key,revision,state:'HUMAN_ACTION',evidence_id:'human-'+crypto.randomUUID()});
      update('人工已确认');
      service.refresh();
    } catch { update('未能确认，请稍后重试'); }
  }
  const pb = data.ops.pilot_burnin;
  const isFresh = service.connected && data.account.freshness_status === 'AVAILABLE';
  const sourceLabel = isFresh ? '本地数据' : '数据延迟';
  const summaryBadge = isFresh ? '快照摘要' : '规则摘要';
  return <>
    <div className="r42-sys-bar">
      <h3>AI 投研与决策支持</h3>
      <div className="r42-sym-line">
        <div className="r42-sys-status-pill" data-testid="live-ai-status-pill">
          <span className={`r42-dot ${isFresh ? 'accent' : 'warn'}`} />
          <span>{sourceLabel} · {summaryBadge}</span>
        </div>
        <button className="r42-btn subtle sm" onClick={onSettings}>设置</button>
      </div>
    </div>
    <section className="r42-surface r42-diag-card">
      <form className="r42-stack" onSubmit={e=>{e.preventDefault();void send();}}>
        <textarea aria-label="提问" className="r42-input" placeholder="输入想了解的行情或风险问题" value={prompt}
          onChange={e=>setPrompt(e.target.value)} disabled={pending}/>
        <button className="r42-btn primary" disabled={pending || !prompt.trim()}>{pending?'分析中…':'发送'}</button>
      </form>
      {answer && <div className="r42-assistant-bubble">{hide?'内容已隐藏':answer}</div>}
    </section>
    <section className="r42-surface r42-diag-card"><h3>系统运行状态</h3>
      <div className="r42-ledger-kv">
        {Object.entries({'运行状态':data.health.liveness,'交易模式':service.mode,'认证方式':data.health.auth_mode,
          '行情扫描':data.ops.radar.status,'保护核验':data.ops.guardian.status,
          ...(data.ops.execution_worker.status !== 'UNAVAILABLE' ? {'执行进程':data.ops.execution_worker.status} : {})}).map(([k,v])=>
          <div key={k}><span>{k}</span><strong>{label(v)}</strong></div>)}
      </div>
      {pb && <div data-testid="live-pilot-burnin">
        <h3>试运行观测遥测</h3>
        <div className="r42-ledger-kv r42-num">
          <div><span>试运行状态</span><strong>{label(pb.status)}</strong></div>
          <div><span>最近完成槽位</span><strong>{pb.last_slot_ms !== undefined ? stamp(pb.last_slot_ms) : '暂无数据'}</strong></div>
          <div><span>交易所最新槽位</span><strong>{pb.latest_venue_slot_ms !== undefined ? stamp(pb.latest_venue_slot_ms) : '暂无数据'}</strong></div>
          <div><span>游标滞后槽位</span><strong>{pb.cursor_lag_slots !== undefined ? pb.cursor_lag_slots + ' 槽' : '暂无数据'}</strong></div>
          <div><span>时钟偏移 / 区间宽度</span><strong>{pb.venue_clock_offset_ms !== undefined ? pb.venue_clock_offset_ms + ' ms' : '暂无数据'} / {pb.venue_bracket_width_ms !== undefined ? pb.venue_bracket_width_ms + ' ms' : '暂无数据'}</strong></div>
          <div><span>连续错误次数</span><strong>{pb.consecutive_errors !== undefined ? pb.consecutive_errors + ' 次' : '暂无数据'}</strong></div>
          <div><span>降级原因</span><strong>{pb.degraded_reason ? label(pb.degraded_reason, '运行降级') : '无'}</strong></div>
          <div><span>最近槽位模式</span><strong>{pb.last_slot_mode ? label(pb.last_slot_mode) : '暂无数据'}</strong></div>
          <div><span>实时 / 回补槽位</span><strong>{pb.live_slot_count ?? 0} / {pb.backfill_slot_count ?? 0}</strong></div>
          <div><span>待发通知队列</span><strong>{pb.pending_notifications ?? 0} 条</strong></div>
        </div>
      </div>}
      <h3>风控事件</h3>{!data.incidents.length && <p>暂无数据</p>}
      {data.incidents.map((i,n)=><p key={n}>{safeSymbol(i.symbol)?i.symbol:'系统'} · {label(i.state)} · {label(i.alert_type,'风险提醒')}</p>)}
      <h3>通知记录</h3>{!data.notifications.length && <p>暂无数据</p>}
      {data.notifications.map((n,i)=>{
        const key = typeof n.dedupe_key==='string'?n.dedupe_key:'';
        const state = n.latest_state ?? n.state ?? n.delivery_state ?? list(n.receipts).at(-1)?.state;
        return <p key={i}>{label(state)}　{receipts[key]}
          {key && typeof n.revision==='number' && state!=='HUMAN_ACTION' && <button className="r42-btn subtle sm"
            disabled={['发送中','人工已确认'].includes(receipts[key])} onClick={()=>acknowledge(key,Number(n.revision))}>人工确认</button>}</p>;
      })}
    </section>
    <section className="r42-surface r42-diag-card"><h3>收益归因</h3>
      <div className="r42-ledger-kv">{Object.entries({prospective_baseline:'基准表现',shadow_v2_variant:'影子观察',
        execution_lift:'执行差异',manual_journal_tweaks:'人工调整',ai_advice:'AI 建议',exchange_history:'交易历史'}).map(([key,name])=>{
        const row = obj(data.attribution[key]);
        const isAvailable = row.status === 'AVAILABLE' || row.freshness_status === 'AVAILABLE';
        const value = isAvailable ? decimal(row.net_pnl_usdt ?? row.total_execution_lift_usdt) : '—';
        const count = typeof row.count === 'number' ? row.count
          : typeof row.sample_count === 'number' ? row.sample_count
          : typeof row.trade_count === 'number' ? row.trade_count : undefined;
        const summary = count !== undefined && isAvailable
          ? count + ' 条记录' : label(row.status ?? row.freshness_status);
        return <div key={key}><span>{name}</span><strong>{hide?'••••':value==='—'?summary:value}</strong></div>;
      })}</div>
    </section>
    <LiveVsShadowAttributionCard attribution={data.live_vs_shadow} hide={hide} />
  </>;
}
