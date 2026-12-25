const labels: Record<string, string> = {
  FIXTURE_MODE: '演示数据', LIVE_SSE: '实时', RECONNECTING: '重连中', OFFLINE: '未连接',
  AVAILABLE: '正常', OK: '正常', UNAVAILABLE: '暂无数据', STALE: '数据偏旧', REVOKED: '授权失效',
  TRADE_MODE: '交易模式', DISABLED: '仅预览', SIMULATION: '模拟盘', LIVE_PILOT: '小额实盘',
  'PREVIEW ONLY': '仅预览', 'PAPER SANDBOX': '模拟盘',
  EXCHANGE_PROTECTED: '已设止损', PARTIAL_PROTECTED: '部分保护', PARTIAL_PROTECTION: '部分保护',
  UNPROTECTED: '未设止损', UNKNOWN: '状态未知', 'OFF-UNIVERSE': '观察外',
  ELIGIBLE: '可审查', WATCH: '观察中', NO_SETUP: '无机会', EXECUTABLE: '可执行',
  SHADOW: '影子观察', SHADOW_OBSERVATION: '影子观察', TAKER: '市价', MAKER: '挂单',
  POST_ONLY_TTL: '挂单限时', HYBRID: '混合执行', STOP_ONLY: '仅止损', DYNAMIC_STOP_ONLY: '动态止损',
  LOCAL_LOOPBACK: '本机直连', BEARER_TOKEN: '访问口令', PERSONAL_BEARER: '访问口令', BEARER: '访问口令', CAPACITOR_NATIVE: '原生通知',
  ARM_KILL_SWITCH: '紧急停机', DISARM_KILL_SWITCH: '解除停机', TRIGGER_RECONCILE: '立即对账',
  FLATTEN_REDUCE_ONLY: '仅减仓平仓', ATTEMPTED: '已发出', PROVIDER_ACK: '通道已收',
  DEVICE_RECEIPT: '设备已达', HUMAN_ACTION: '人工已确认', HUMAN_ACK: '人工已确认',
  B2_TREND_SETUP_V1: '趋势回踩策略', TREND_PULLBACK: '趋势回踩策略',
  LIVE_TRADING: '实盘交易', FALSE: '未启用', HOLDOUT: '保留样本', 'LOCKED (2026-05-01 UTC)': '已锁定',
  S9_CANDIDATE: '候选策略', 'DEFAULT_OFF / SHADOW_ONLY': '默认关闭 · 仅观察',
  'F2-B_EVENT': '事件策略', CLOSED: '已关闭', SYSTEM: '系统', STOP_COVERAGE_UNKNOWN: '止损覆盖待查',
  MISSING_STOP: '缺少止损保护', OBSERVATION_GAP: '观测中断', RECOVERED: '已恢复', REOPENED: '再次触发',
  TLS_OR_WIRE_FAILURE_SPIKE: '传输异常', get_market_context: '行情背景', get_opportunities: '交易机会',
  get_risk_summary: '风险摘要', get_journal_summary: '交易日志', get_scorecard: '策略评分',
  'draft_trade_plan (draft-only)': '拟订交易草案',
  'operator/decision.sqlite': '决策记录', 'operator/market_evidence.sqlite': '行情依据',
  'radar/account_context.sqlite': '账户快照', 'radar/guardian_ticks.sqlite': '保护核验',
  'workspace/workspace_state.sqlite': '工作区状态', 'terminal/terminal_app.sqlite': '终端记录',
  granted: '已允许', denied: '已拒绝', default: '尚未授权', prompt: '尚未授权', UNSUPPORTED: '设备不支持',
  ENTRY:'入场', SL:'止损', TP:'止盈', LONG: '做多', SHORT: '做空', BUY: '买入', SELL: '卖出', FILLED: '已成交', CANCELED: '已撤销',
  ACKNOWLEDGED: '已受理', REJECTED: '已拒绝', NEW: '等待成交', PARTIALLY_FILLED: '部分成交',
  CREATED: '已创建', VALIDATED: '已校验', RESERVED: '已预留', SUBMIT_UNKNOWN: '提交待确认',
  PARTIAL: '部分成交', CANCEL_PENDING: '撤单中',
  HALTED: '已停机', READY: '就绪', RECOVERY_REQUIRED: '待恢复', REDUCE_ONLY: '仅减仓',
  BOOTSTRAP: '启动初始化', RECONCILING: '对账中', ACTIVE: '运行中', DEGRADED: '已降级',
  HEALTHY: '健康', DONE: '正常', LIVE: '实时槽位', BACKFILL: '回补槽位',
  PENDING: '待处理', PROCESSED: '已处理', DELIVERED: '已投递', QUEUED_FOR_WORKER: '已入队等待执行',
  P: '主候选策略 P', ALPHA_01_ANY_HI_PLUS_04: '影子对照策略', MOMENTUM_V2_SIM: '模拟动量策略',
  SP2_DEFENSIVE_RB5_R1B_3M: '防守型 3M 五袖套组合',
  SP2_BALANCED_RB5_R1B_3M: '均衡型 3M 五袖套组合',
  ARMED: '已就绪', PROTECTED: '已保护', CATASTROPHE_ALGO_SL_V4: '灾难算法止损',
  ENTRY_INTENT: '入场意图', EXIT_INTENT: '出场意图', MODIFY_STOP_INTENT: '调整止损',
  DEFER: '暂缓观察', NO_ACTION: '无操作', NONE: '无', LIMIT: '限价', MARKET: '市价',
  FIXED_TP_SL: '固定止盈止损', X3: '动态追踪出场', X3_PROT: '保护追踪出场',
  PILOT_CATCHUP_BACKFILL: '正在分批回补历史槽位',
  PILOT_FEED_GAP: '行情槽位缺口',
  PILOT_FILTER_STALE: '合约交易规则待刷新',
  PILOT_FEED_FAILED: '行情拉取异常',
  PILOT_HOLDOUT_WARMUP_LOCKED: '保留样本预热锁定',
  PILOT_ACCOUNT_BLOCKED: '模拟账户风控受限',
  PILOT_EXCHANGE_INFO_UNAVAILABLE: '合约规则暂不可用',
  PILOT_EXCHANGE_INFO_UNVERIFIED: '合约规则未核验',
  INVALID_PILOT_MARK_TIME: '标记价格时间戳异常',
  VENUE_CLOCK_OFFSET_UNBOUNDED: '交易所时钟偏移过大',
  CLOCK_UNCERTAIN: '本地时钟置信不足',
  CLOCK_BRACKETS_DISAGREE: '时钟校验区间冲突',
  WALL_CLOCK_DISCONTINUITY: '系统时钟发生跳变',
  OPEN: '待处理', RESOLVED: '已解决', EXPIRED: '已过期', COMPLETED: '已完成',
};
export function label(value: unknown, fallback = '暂无数据') {
  return typeof value === 'string' && Object.hasOwn(labels, value) ? labels[value] : fallback;
}

// Only prose from the service needs token filtering. Structured fields use label().
export function chineseText(value: unknown) {
  if (typeof value !== 'string') return '暂无数据';
  return value.replace(/PREVIEW ONLY|PAPER SANDBOX|[A-Za-z][A-Za-z0-9_-]*/g, word =>
    /^(QUANT|AI|(?:BTC|ETH|SOL|LINK|HYPE|XRP)(?:USDT)?|USD[T]?|CNY|SL|TP[12]?|ROI|UTC|OI|bps|ms|s|K|1R|Fixed-R|ntfy|HTTPS|[HDhm])$/.test(word)
      ? word : label(word, '〔略〕'));
}
