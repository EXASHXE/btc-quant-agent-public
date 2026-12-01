# S5 Hermes 飞书操作指南

> v0.8.0 S5 现场记录。RC1 离线验证见 [候选版指南](STAGE3_RC1_CANDIDATE.md)。

## 本机安装

- 飞书群 `oc_76abb4b61114d408b94248bd4d9e646a` 使用 Azrael。QUANT 原生工具 `quant_query` 和 `quant_feedback` 从已配对的飞书入站事件核对群、发件人和消息。群内模型工具仅开放 QUANT 查询、人工反馈和技能查看。
- 技能在 `/root/.hermes/skills/quant/SKILL.md`。角色说明追加到 `/root/.hermes/SOUL.md`。原生记忆在 `/root/.hermes/memories/USER.md` 和 `/root/.hermes/memories/MEMORY.md`。
- 插件在 `/root/.hermes/plugins/quant-s5/`。`/root/.hermes/config.yaml` 启用插件，原生 `memory_char_limit` 和 `user_char_limit` 分别为 4000 和 2000。
- CLI 在 `/root/.quant-v080-venv/bin/quant-bridge`。行情卡统一由 QUANT bridge 的 outbox 发送。回放仅读本地历史。群内反馈以真实 Open ID 记入本地日志，每条飞书消息最多记录一次，成交状态始终为 `UNKNOWN`。

网关在启动时加载插件。场测获准后，由 Owner 在 WSL 手动执行 `systemctl restart hermes-gateway.service`，再用 `systemctl is-active hermes-gateway.service` 确认服务为 `active`。若群沿用旧会话，可先发送 `/new`。运行中的网关由 Owner 控制。

## 飞书场测

在上述飞书群选择真实的 `@Azrael` 提及，依次发送下面三条。用已配对的飞书账号发送第 3 条并核对回复中的卡片、动作及成交状态。三步均使用现存真实卡片。

1. `@Azrael 解释 BTCUSDT 卡片 2fb6e77f4a3a3ccd0acceae45ba1e044d36d5a0b43ae3d1ba898ae871c2c663a 的 Core 判定和评估时间。`
2. `@Azrael 回放复核卡片 2fb6e77f4a3a3ccd0acceae45ba1e044d36d5a0b43ae3d1ba898ae871c2c663a，报告回放结果。`
3. `@Azrael 记录 NOTE 2fb6e77f4a3a3ccd0acceae45ba1e044d36d5a0b43ae3d1ba898ae871c2c663a 已人工复核，等待下一次扫描。`

第 1 步预期返回 `NO_SETUP`、`REGIME_NOT_DIRECTIONAL`、`GENUINE` 及历史评估时间。第 2 步预期 `REPLAY_MATCH`。第 3 步预期 `NOTE` 及 `exchange_fill_status=UNKNOWN`。查看群内反馈事件时，工具不返回备注正文和发件人身份。拒绝时，以网关绑定身份、配对状态、完整卡片 ID 和原文命令为准。

如确实需要新扫描，由本机操作员在现有公开行情授权范围内前台执行 `/root/.quant-v080-venv/bin/quant scan --live --stage S3_PLAN_A`。三步场测无需新扫描。

## 回滚

本工作树的 `artifacts/s5/HERMES_ROLLBACK_MANIFEST.json` 列出原件、备份、安装路径和 SHA-256。S5 先校验当前安装和备份，再恢复之前的文件。若期间更新过配置或记忆，先核对清单再决定是否恢复或合并。

在本工作树运行检查及回滚命令。

```sh
/usr/local/lib/hermes-agent/venv/bin/python packages/quant_agent_bridge/hermes_assets/local_install.py check-rollback
/usr/local/lib/hermes-agent/venv/bin/python packages/quant_agent_bridge/hermes_assets/local_install.py rollback
```

回滚完成后，由 Owner 在获准窗口手动重启网关，使服务加载恢复后的文件。三个 QUANT SQLite 数据库独立于文件回滚。

## Stage 5 unified candidate upgrade and analysis gates

Treat the release commit, SHA256 of each of the four RC2 wheels, the installed
payload pins, and the managed asset hashes as a single identity. Version text
alone cannot establish an upgrade. Keep the RC1 and previous RC2 environments
available for rollback. Verify the old managed assets against their own pinned
manifest before preparing a swap. `local_upgrade.py` provides an explicit
synthetic `plan`, `apply` and `rollback` rehearsal under a private `/tmp` root.
The transaction snapshots the exact managed assets and only the managed portions
of SOUL and MEMORY. It checks both old and new hashes before applying or reversing
each edit, resumes a known partial state, and rejects ambiguous block matches or
unrecognized modifications. Preserve USER, config, pairing and unrelated plugin
bytes and links during actual staged rollout. Synthetic rehearsal requires a dedicated owner-private directory under
`/tmp` or `/var/tmp` and a mode-0600 `.s5-fixture` with the exact line
`QUANT_S5_UPGRADE_FIXTURE_V1`. It cannot grant production access.

For a separately authorized startup proof, generate a 256-bit private nonce
before launch. Use a private mode-0700 challenge directory and mode-0600
`challenge.json` in `/run/quant-s5-runtime-probe` with `nonce`, `issued_ms`,
`expires_ms` and `manifest_sha256`. The challenge lifetime is at most ten
minutes. The start window must fall after issuance. Set the nonsecret
`QUANT_S5_RUNTIME_PROBE=1` flag for the single controlled launch. The probe uses
a source loader that checks manifest pins before compiling, bypasses PYC for the
imported QUANT modules, and verifies the executed plugin code object. It emits
a native journal record only if every loaded bridge, core and transport module
was witnessed. A package imported before the plugin can leave proof unavailable.
`check_hermes_rc2.py --verify-startup-proof` checks the native journal unit,
PID, boot, timestamp and current process start ticks alongside the manifest.
Research is checked as an installed distribution. Missing proof yields
`RUNTIME_UNVERIFIED` with an otherwise healthy process. Use independent QA
and the separately authorized rollback procedure to decide how to proceed.

Proactive analysis is a separate queue consumer. Deterministic V2 sends
complete or report partial delivery before analysis enqueue. The radar sandbox
has no Hermes access. The static analysis unit uses its own sandbox, a one-minute
poll (nominally :30 UTC), and only the temporary/release and queue interfaces
it needs. The candidate has no verified supported one-shot, tool-free Hermes
provider interface with model identity, token accounting, a 90-second deadline
and confirmed side effect behavior. Therefore the production entrypoint
reports `PROVIDER_ADAPTER_UNVERIFIED` and has no route to call a provider or
send an AI message. The fake adapter is only for offline tests. Layer C was
not run.

Before enabling analysis with a later verified adapter, the Owner must approve
`owner-analysis-v1.json` independently with schema
`QUANT_S5_ANALYSIS_AUTHORIZATION_V1`, policy `S5_PROACTIVE_AI_30_60_UTC_V1`,
exact provider, model, destination and release SHA256, explicit UTC validity
and revocation, and separate model and delivery permissions. Limits are 30 ordinary requests
(including six reserved summary slots), up to 30 more for important opportunity
or risk events, and 60 hard total attempts per UTC day. Reserve attempts before
effect, including failures and uncertainty. Approve the 12,000 input and 2,000
output token proposals, 90-second timeout, and retry zero. Record actual usage
as returned by the supported adapter. The queue bounds its serialized input
and keeps a finite pending window. No idle provider calls occur. Normal latency
is up to one poll interval after queueing plus provider time, subject to the
source freshness deadline. Late or missing facts, budget exhaustion and
authorization failure suppress analysis independently of deterministic delivery.

### R2 closeout managed upgrade gate

After independent QA and a separate Owner authorization, use the exact
`/root/.hermes` target. Stage and verify the approved wheel environment
and both old and new managed-asset bundles first. With the gateway inactive
in a separately arranged maintenance window, prepare a read-only plan:

```sh
<verified-venv>/bin/python -I -B <staged-assets>/local_upgrade.py \
  plan --target-hermes /root/.hermes \
  --old-assets <old-assets> --old-manifest <old-manifest> --old-pin <old-sha256> \
  --new-assets <new-assets> --new-manifest <new-manifest> --new-pin <new-sha256>
```

The plan reports the transaction SHA and previous and new managed identity
SHA256s. The separate root-owned mode-0600 approval is
`/etc/quant-s6-radar/owner-hermes-upgrade.json`. It binds schema
`QUANT_S5_HERMES_UPGRADE_ONE_SHOT_V1`, a new 64-hex `approval_id`, exact
`action` and `target`, `release_manifest_sha256`,
`expected_previous_managed_sha256`, `transaction_sha256`, UTC validity of
at most 15 minutes, and `revoked: false`. Use the same command with the
explicit `apply` action, the planned `--manifest-pin <transaction-sha256>`
and `--approval /etc/quant-s6-radar/owner-hermes-upgrade.json`.

Each mutation verifies the inactive unit and stable monotonic quiet window,
the installed package bytes and existing `quant_lib` link targets. Keep the
transaction directory and one-shot ledger if the process is interrupted.
A separately authorized recovery can resume the same transaction while the
installed files match recognized old or new identities. To roll back,
independently stage the old verified environment, approve a fresh one-shot
`rollback` bound to the old release, the transaction SHA and the new managed
identity being reverted, then invoke the same command with `rollback`.
The managed assets use atomic replacement. USER, configuration, pairing,
unrelated assets, and the user-authored portions of SOUL and MEMORY stay
outside the backup payload. The tool has no restart or wheel-swap behavior.

For the separately authorized startup proof, a bounded
`QUANT_S5_RUNTIME_PROBE_UNVERIFIED` diagnostic identifies an arming or proof
failure without disclosing challenge material. The closeout exercises the
full plugin compiled-code equality and pinned loader on Operator Python
3.12 and Hermes Python 3.14.9 in scratch fixtures. These checks leave actual
Hermes runtime evidence at `RUNTIME_UNVERIFIED`.

### Wave D1 active analysis boundary

The installed source review confirms the native Runs contract. It does not
supply a proactive principal. The declared conversation key, intercepted
runtime key and physical session tip have distinct roles. Native admission
can start executing before returning the run ID to QUANT. Request body, prompt,
header and claimed chat identity cannot bridge that race. The paired Feishu
human path, including explicit human feedback, retains its existing ingress
proof.

No verified native guard covers every provider attempt or prevents
automatic recall, extraction and review. Production analysis therefore
reports `PROACTIVE_PRINCIPAL_BINDING_UNVERIFIED`,
`PROACTIVE_MEMORY_ISOLATION_UNVERIFIED` and
`UPSTREAM_HARD_BUDGET_UNENFORCEABLE`. This build cannot be enabled by a
credential, approval file or service start. Actual provider, cache, billing
and runtime verification remain unrun.

Card B uses bounded interpretation labels alongside independently sourced
observations. It cannot assert prices, balances or eligibility from model
output. It retains exact source, event, context and payload digests. Session
continuity, prefix reuse and provider-billed caching require different
evidence. Native normalized counters can mask missing raw usage, and status
observations cannot establish full physical attempt lineage. Unknown values
stay null in the receipt.

A later staged approval should pin `QUANT_S5_ANALYSIS_AUTHORIZATION_V2`,
exact release and Feishu config SHA256s, provider, model, destination,
validity, both model and delivery flags, and the documented physical and
subordinate limits. The existing analysis unit path for the approval still
uses the `owner-analysis-v1.json` filename. Old schema bytes do not authorize
the v2 contract. Install no credential or unit until the independent gates
and a separate Owner operation authorize it. The staged unit names only the
scoped Runs and analysis Feishu credentials. It keeps the Operator state,
Hermes home and workspace inaccessible. A later egress design needs
separately verified loopback transport and bounded Feishu egress. Filename
or TLS host validation is not a hostname firewall.

## CLIENT-01 飞书单客户端双卡 UX 与已核验只读交互说明

### 双卡分离与移动端首屏结构

- **Card A（`feishu_card.render_card` · 确定性观测卡）**：仅由冻结 Core 卡片与可选的 S6 `S6_CONTEXT_QUERY_V1` 侧车快照生成。按移动端扫视顺序呈现：
  1. **演练横幅（仅 `SYNTHETIC_QA_ONLY`）**：`演练 SYNTHETIC` 与 `NOT_A_REAL_TRADE_SIGNAL · 非实盘交易信号`。
  2. **速览 · 扫描时观测**：聚合标的状态（颜色加明确中文与英文状态枚举，非纯色表达）、方向、`账户：UNAVAILABLE · TRADE DISABLED`、买一/卖一/标记价/资金费率及 `Core 原因`。
  3. **行情侧计划（仅 `WATCH` / `EXECUTABLE` 且存在 `plan`）**：紧凑展示方向、入场区间、硬止损、单位风险（若有）、`TP1`–`TP3` 价格与净 R、4H/1D 障碍及首障碍净 R（精确保留 `Decimal` 原值，不重算、不升级）。
  4. **多周期结构（五层明确层级）**：依次展示 `1D 背景`、`4H 状态`、`1H 形态`、`15m 触发`（含确认时间或待确认原因与距确认线距离）与 `5m 可执行性`（`WATCH` / `NO_SETUP` / `INVALID` / `NOT_EVALUATED` / `SOURCE_BLOCKED` 绝不升级为可执行）。
  5. **行情雷达 V2 · 扫描时观察（可选 `--radar-v2`）**：原样保留 K 线代理与时间约束披露；侧车缺失或失败时单行显式报告 `CONTEXT_ABSENT` / `UNVERIFIED_BINDING` / `CONTEXT_INVALID` / `SOURCE_UNAVAILABLE`，绝不阻塞或改写 Card A。
  6. **时间与新鲜度 + 页脚**：展示评估时间、行情数据截至时间、候选截止时间（若有，UTC+8）、观测年龄与 `当前新鲜度／可执行性：UNKNOWN`，页脚附完整 64 位 `card_id`、事件 ID（若有）、证据等级、策略与 `零自动下单` 提示。
- **Card B（`analysis_card.render_analysis` · 独立辅助解读卡）**：独立于 Card A 发送与渲染，不阻塞也不改变 Card A。通过分隔线显式隔离「**确定性事实（不可变 Card A 观测）**」（触发事件、精确 `card_id` 绑定、状态、行情截至时间、阻断项、缺失特征、缺失标的）与「**辅助解读（受控枚举 · 不改变 Card A）**」（仅允许 `VOCABULARY` 白名单枚举标签，禁止自由文本、价格编造或用量外推），并在页脚保留完整 `analysis_id`、生成与过期上限（UTC+8）、`当前新鲜度：UNKNOWN（过期后仅作审计 STALE_AUDIT_ONLY）` 与 `账户：UNAVAILABLE · TRADE DISABLED`。

### 已核验只读飞书交互示例（使用合成占位 ID，非实盘信号）

群内 `@Azrael` 对话受 `plugins/quant-s5/__init__.py` 严格白名单约束（仅 `quant_query`、`quant_market_context`、`quant_account_overlay`、`quant_manual_journal`、`quant_feedback`、`skill_view`、`skills_list`）。以下示例均对应源码已核验参数：

- **查当前最新卡片 / 单币种最新状态**：
  - 群内示例：`@Azrael 查最新 BTCUSDT 卡片`
  - 底层只读工具：`quant_query({"kind": "latest", "symbol": "BTCUSDT"})`（省略 `symbol` 则返回全部三币种最新卡）
- **按完整 64 位卡片 ID 查详情与回放复核**：
  - 群内示例：`@Azrael 复核卡片 0000000000000000000000000000000000000000000000000000000000000001 的详情并做回放校验`
  - 底层只读工具：`quant_query({"kind": "card", "card_id": "<64位card_id>"})`、`quant_query({"kind": "replay", "card_id": "<64位card_id>"})`（或 `"symbol": "BTCUSDT"`；仅 `REPLAY_MATCH` 视为一致）
- **查同剧集（Episode）轨迹与分页历史**：
  - 群内示例：`@Azrael 查看剧集 ep-btc-watch-long-01 最近 10 条演变`
  - 底层只读工具：`quant_query({"kind": "episode", "episode_id": "<episode_id>", "limit": 10, "before_ms": 1735689720001})`（`limit` 范围 `1..50`；`before_ms` 可选）
- **查近期事件流与日志健康**：
  - 群内示例：`@Azrael 查最近 20 条事件和账本健康状态`
  - 底层只读工具：`quant_query({"kind": "events", "limit": 20})`、`quant_query({"kind": "health"})`
- **查 Radar V2 上下文与三币种总览**：
  - 群内示例：`@Azrael 查 ETHUSDT 的雷达 V2 上下文`
  - 底层只读工具：`quant_query({"kind": "market_context", "symbol": "ETHUSDT"})`（`symbol` 与 `card_id` 二选一）或 `quant_market_context({})`（三币种有界总览）
- **查 Card B 历史解读（仅完整 `card_id`，且对合成卡返回空或绑定错误）**：
  - 群内示例：`@Azrael 查卡片 <64位card_id> 的最近 3 条历史解读`
  - 底层只读工具：`quant_query({"kind": "analysis", "card_id": "<64位card_id>", "limit": 3})`（`limit` 范围 `1..10`；结果自带 `freshness`：`FRESH` / `STALE_AUDIT_ONLY` / `CLOCK_UNVERIFIED`）
- **查只读手动交易日记（`OWNER_MANUAL_REPORTED`，非因果归因）**：
  - 群内示例：`@Azrael 查关联卡片 <64位card_id> 的手动交易日记`
  - 底层只读工具：`quant_manual_journal({"kind": "by_card", "card_id": "<64位card_id>"})`、`quant_manual_journal({"kind": "recent", "symbol": "BTCUSDT", "evidence_filter": "ALL", "limit": 10})`、`quant_manual_journal({"kind": "trade_detail", "trade_id": "<trade_id>", "include_note": false})`、`quant_manual_journal({"kind": "summary", "evidence_filter": "ALL"})`
- **查只读账户适配（仅本地已授权或演练快照存在时；当前实盘 Layer 2 未授权）**：
  - 群内示例：`@Azrael 核对当前快照组合敞口与止损保护`
  - 底层只读工具：`quant_account_overlay({"mode": "portfolio_summary", "include_open_orders": true})`、`quant_account_overlay({"mode": "card_overlay", "card_id": "<64位card_id>"})`
- **显式人工反馈（唯一群内追加写入，需在当前消息给出完整 64 位 `card_id`）**：
  - 群内示例：`@Azrael 记录 NOTE <64位card_id> 已核对多周期结构，保持观察`
  - 底层工具：`quant_feedback`（仅支持 `WATCH` / `SKIP` / `INTENDED_ACTION` / `NOTE`，`exchange_fill_status` 恒为 `UNKNOWN`）

### 已核验本机只读 CLI 示例

- 卡片与状态查询：`quant-bridge query --state <state_dir> --kind <latest|card|episode|events|health|replay|market_context> [--symbol BTCUSDT] [--card-id <64位card_id>] [--episode-id <id>] [--limit 50] [--before-ms <ms>]`
- 离线渲染预览：`quant-bridge render --state <state_dir> --card-id <64位card_id> [--radar-v2]`
- 手动日记查询：`quant-bridge journal-query --state <state_dir> --kind <recent|trade_detail|by_card|summary> [--symbol BTCUSDT] [--trade-id <id>] [--card-id <64位card_id>] [--evidence-filter ALL] [--limit 10]`

### 当前明确缺失能力与边界披露

- **无飞书卡片交互按钮或回调端点**：Card A 与 Card B 均不含 `button` / `action` 交互组件，所有追问、回放与反馈均通过群内文本 `@Azrael` 完成。
- **无按币种任意历史区间卡片列表查询**：`quant_query` 仅提供 `latest`（单币最新）、`card`（精确 `card_id`）、`episode`（精确 `episode_id`）与 `events`（最近事件），不支持按时间段分页扫描历史卡片。
- **CLI 不含 `analysis` 与 `render-analysis`**：`quant-bridge query --kind` 未注册 `analysis`，无 `render-analysis` CLI 子命令；Card B 历史查询通过飞书 `quant_query({"kind": "analysis", ...})` 或 Python `AgentFacade.query("analysis", ...)` 访问。
- **无实时扫描触发或自动后台轮询**：飞书消息与渲染均不触发行情拉取或状态刷新；`当前新鲜度` 始终标为 `UNKNOWN`，如需刷新须由本机操作员在前台显式执行已授权扫描。
- **账户与交易永久边界**：实盘 Layer 2 尚未启用、Layer 3 `TRADE` 永久禁用、无实盘成交回执核验（`UNKNOWN`），主动分析生产派发维持 `PRODUCTION_DISPATCH_DISABLED`。
