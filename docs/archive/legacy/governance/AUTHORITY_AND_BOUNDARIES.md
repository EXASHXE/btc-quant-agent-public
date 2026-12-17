> ARCHIVED HISTORICAL DOCUMENT — Consolidated into docs/governance/OPERATING_CONTRACT.md on 2026-12-17. Not current instructions.

# QUANT — Authority and Boundaries

**Status:** Lean permission and safety contract. QUANT is a personal, local, noncommercial project. Governance enforces **four hard boundaries** and **defaults to allowing local offline R&D** under Owner conversation direction.

## 1. Tier 1 — Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout & Promotion:** Temporal Holdout `>= 2026-05-01 UTC` stays locked and unread. Machine-readable `configs/research_registry.json` (`RESEARCH_REGISTRY.md`) governs runtime eligibility; narrative reports or offline tests never promote a strategy.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `S9=DEFAULT_OFF`, frozen B2 and frozen V6.11 UI. No live orders, production service/timer mutations, release cutovers, or live external provider activations without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or commit API keys, secrets, HMAC signatures, tokens, raw UID/email, or private identifiers. Redact at boundaries and logs.
4. **External Publication:** Never `git push` to GitHub or publish externally without explicit Owner instruction and a quick secret/path check.

## 2. Tier 2 — Default-allow local offline R&D

Once the Owner gives a direction or task in chat, **no separate grant JSON, PREP-vs-DEV paperwork, or intermediate sign-off gate is required** for local offline work:

- Code edits, refactors, branch integration, local candidate commits, unit/regression tests, benchmarks, and synthetic validation in isolated worktrees.
- Local exposed DEV (`[2021-12-01, 2026-05-01) UTC`) data inspection, feature extraction, model fitting, backtesting, and diagnostics.
- Bounded in-scope debugging, retries, and workspace recovery.

Keep four lightweight integrity habits in all offline work:
- **Scientific honesty:** Record negative results; keep legacy accounting (`M_global=34`, `M_2.0=1`, R2.1 ledger) and closed identities (`F5_B_96H`, H33/H34, R21 F1) intact; do not silently retune on the same reveal to manufacture a pass.
- **Workspace safety:** Preserve unrelated dirty, staged, untracked, and immutable files; use one writer per path.
- **Host stability:** Serialize heavy runs under the host-configured exclusive `flock` lock.
- **Evidence clarity:** Never present synthetic/offline passes as live runtime proof or positive Alpha.

## 3. API & architecture boundaries

| Layer | Scope | Rule |
|---|---|---|
| Layer 1 — Public Market | Public Binance USD-M market data | Bounded to approved public routes; no private credentials |
| Layer 2 — Private User Data | Read-only positions, fills, PnL, orders, funding | Default-locked; explicit Owner instruction required |
| Layer 3 — Trade | Order placement, cancel, stop/TP execution | `DISABLED`; offline `SIMULATION` testing only until explicit live arming |

**INFRA-2.0 structural invariants (Gate G0):**
- `packages/{quant_runtime,quant_transport,quant_core}` stay pure stdlib (no third-party or `quant_research` imports); web/UI/SDK dependencies live in `apps/`.
- `quant-api` binds strictly to `127.0.0.1` behind an authenticated private HTTPS proxy with scoped Bearer tokens and explicit CORS allowlist.
- OS push notifications carry opaque references/severity only (no balances, raw PnL, secrets, or host paths).
- AI tools remain read-only / draft-only (`WATCH`/`NO_SETUP` are never upgraded to `EXECUTABLE` by a model).
- Public docs exclude credentials, private account data, private T3 thread URLs, and host-specific absolute paths.
