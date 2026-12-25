import { MARKET_SYMBOLS, OPPORTUNITIES } from '../../data/fixtures';
import type { DisplayCurrency, UniverseSymbol } from '../../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../../utils/format';
import type { R42ActionTarget } from '../AccountView';
import { baseAsset, formatShortStamp, oppStatusText, regimeText, sideText } from '../helpers';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from '../simEngine';

export type BriefTopic = 'positions' | 'protection' | 'opportunity' | 'market' | 'performance' | 'alerts';
export const SYSTEM_TABS = ['assistant', 'diagnostics'] as const;
export type SystemSubTab = (typeof SYSTEM_TABS)[number];

export const TOPICS: { id: BriefTopic; label: string; question: string; sub: string }[] = [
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

export interface BriefReply {
  title: string;
  summary: string;
  metrics: { label: string; value: string; tone?: string }[];
  bullets: string[];
  actions: { label: string; primary: boolean; onClick: () => void }[];
}

export function buildBriefReply(
  topic: BriefTopic,
  {
    account,
    positions,
    openOrders,
    hide,
    currency,
    onJumpAccount,
    onJumpMarket,
    onJumpOpportunity,
    onManage,
    onOpenDiagnostics,
  }: {
    account: DerivedAccount;
    positions: DerivedPosition[];
    openOrders: SimOrderRecord[];
    hide: boolean;
    currency: DisplayCurrency;
    onJumpAccount: () => void;
    onJumpMarket: (sym: UniverseSymbol) => void;
    onJumpOpportunity: (sym: UniverseSymbol) => void;
    onManage: (target: R42ActionTarget) => void;
    onOpenDiagnostics: () => void;
  }
): BriefReply {
  const btcOpp = OPPORTUNITIES.find((o) => o.market_status === 'ELIGIBLE') ?? OPPORTUNITIES[0];
  const staleMarkets = MARKET_SYMBOLS.filter((m) => m.freshness_status === 'STALE');
  const openIncidents = account.active_incidents.filter((i) => i.state === 'OPEN');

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
    actions: [{ label: '打开系统诊断与运行状态', primary: false, onClick: onOpenDiagnostics }],
  };
}
