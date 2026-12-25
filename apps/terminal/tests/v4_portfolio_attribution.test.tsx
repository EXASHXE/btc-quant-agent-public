import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { adaptApi } from '../src/adapters/apiAdapter';
import type { Snapshot } from '../src/contracts';
import {
  LiveVsShadowAttributionCard,
  PortfolioManifestCard,
} from '../src/r42/PortfolioAttributionPanel';

afterEach(() => {
  cleanup();
});

const baseEnvelope = {
  schema_version: 'INFRA20_V1' as const,
  as_of_ms: 1777335000000,
  freshness_status: 'AVAILABLE' as const,
  provenance: { stores: ['trade_execution'] },
};

describe('V4 portfolio symbol weights, stop coverage honesty & attribution panel (F8/F9)', () => {
  it('adapts symbol_weights without fabricating sleeve_weights and only shows 已保护 for CONFIRMED_PROTECTED', () => {
    const execution: Snapshot = {
      ...baseEnvelope,
      portfolio_manifest: {
        strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
        strategy_version: '1.0.0',
        symbol_weights: {
          BTCUSDT: '0.45',
          ETHUSDT: '0.35',
          SOLUSDT: '0.20',
        },
        sleeve_weights: null,
        gross_leverage: '1.42',
        max_gross_leverage: '1.85',
        catastrophe_stop_status: 'CONFIRMED_PROTECTED',
      },
    };
    const attribution: Snapshot = {
      ...baseEnvelope,
      live_vs_shadow: {
        as_of_date: '2026-12-24',
        live_source: 'EXECUTION_WORKER',
        comparison_source: 'LIVE_EXECUTION',
        live_tier_usdt: '500',
        reference_tier_usdt: '5000',
        live_equity_usdt: '504.25',
        shadow_equity_usdt: '5041.80',
        signal_parity: '100.0',
        signal_parity_pct: '100.0',
        parity_status: 'OK',
        overlap_decisions: 24,
        total_decisions: 24,
        min_notional_lot_gap: '-0.85',
        slippage_and_fee_diff: '-0.32',
        funding_and_restart_diff: '0.04',
        funding_bps: '0.8',
        restart_bps: '0',
        unattributed_bps: '0',
        unattributed_usdt: '0',
        status: 'AVAILABLE',
      },
    };

    const adapted = adaptApi({ execution, attribution });
    expect(adapted.portfolio_v2).toEqual({
      strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
      strategy_version: '1.0.0',
      symbol_weights: { BTCUSDT: '0.45', ETHUSDT: '0.35', SOLUSDT: '0.20' },
      sleeve_weights: null,
      gross_leverage: '1.42',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'CONFIRMED_PROTECTED',
    });
    expect(adapted.live_vs_shadow).toEqual({
      as_of_date: '2026-12-24',
      live_source: 'EXECUTION_WORKER',
      comparison_source: 'LIVE_EXECUTION',
      live_tier_usdt: '500',
      reference_tier_usdt: '5000',
      live_equity_usdt: '504.25',
      shadow_equity_usdt: '5041.80',
      signal_parity: '100.0',
      signal_parity_pct: '100.0',
      parity_status: 'OK',
      overlap_decisions: 24,
      total_decisions: 24,
      min_notional_lot_gap: '-0.85',
      slippage_and_fee_diff: '-0.32',
      funding_and_restart_diff: '0.04',
      funding_bps: '0.8',
      restart_bps: '0',
      unattributed_bps: '0',
      unattributed_usdt: '0',
      status: 'AVAILABLE',
    });

    render(
      <>
        <PortfolioManifestCard portfolio={adapted.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adapted.live_vs_shadow} hide={false} />
      </>
    );

    expect(screen.getByTestId('v4-symbol-btc').textContent).toContain('45.0%');
    expect(screen.getByTestId('v4-symbol-eth').textContent).toContain('35.0%');
    expect(screen.getByTestId('v4-symbol-sol').textContent).toContain('20.0%');
    expect(screen.getByTestId('v4-leverage-meter').textContent).toContain('1.42x / 1.85x');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('已保护');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).toContain('实盘 $500 vs 影子 $5,000 归因');
    expect(screen.getByTestId('v4-attr-comparison-source').textContent).toContain('实盘执行');
    expect(screen.getByTestId('v4-attr-comparison-source').textContent).toContain('2026-12-24');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('100.0% (24/24)');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('-0.85 USDT');
    expect(screen.getByTestId('v4-attr-slip-fee').textContent).toContain('-0.32 USDT');
    expect(screen.getByTestId('v4-attr-fund-restart').textContent).toContain('0.04 USDT');
    expect(screen.getByTestId('v4-attr-unattributed').textContent).toContain('0 bps');
  });

  it('renders distinct honest stop coverage labels and never shows 已保护 unless CONFIRMED_PROTECTED', () => {
    const cases: Array<[string, string]> = [
      ['CONFIRMED_PROTECTED', '已保护'],
      ['CONFIGURED_FLAT', '空仓已配置'],
      ['SIMULATED_PROTECTED', '模拟保护'],
      ['PENDING_PROTECTION', '保护待确认'],
      ['UNPROTECTED_FAULT', '未保护故障'],
      ['ARMED', '已配置未核验'],
      ['EXCHANGE_PROTECTED', '待核验覆盖'],
    ];
    for (const [status, expected] of cases) {
      cleanup();
      render(
        <PortfolioManifestCard
          portfolio={{
            strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
            strategy_version: '1.0.0',
            symbol_weights: { BTCUSDT: '0', ETHUSDT: '0', SOLUSDT: '0' },
            sleeve_weights: null,
            gross_leverage: '0',
            max_gross_leverage: '1.85',
            catastrophe_stop_status: status,
          }}
          hide={false}
        />
      );
      const rendered = screen.getByTestId('v4-catastrophe-stop-status').textContent;
      expect(rendered).toBe(expected);
      if (status !== 'CONFIRMED_PROTECTED') {
        expect(rendered).not.toBe('已保护');
      }
    }
  });

  it('renders SHADOW_500_PROXY honestly without calling it Live, handles NO_OVERLAP coverage, and displays unattributed_bps', () => {
    const attribution: Snapshot = {
      ...baseEnvelope,
      daily_portfolio_attribution: {
        status: 'AVAILABLE',
        live_source: 'SHADOW_500_PROXY',
        comparison_source: 'SHADOW_500_PROXY',
        live_tier_usdt: '500',
        primary_reference_tier_usdt: '2000',
        shadow_tiers_summary: {
          '500': { latest_equity_usdt: '505.0' },
          '2000': { latest_equity_usdt: '2010.0' },
        },
        days: [
          {
            utc_day: 20454,
            utc_date: '2026-01-01',
            strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
            comparison_source: 'SHADOW_500_PROXY',
            live_tier_usdt: '500',
            reference_tier_usdt: '2000',
            live_equity_usdt: '505.0',
            shadow_equity_usdt: '2010.0',
            signal_parity: {
              matched_cycles: 0,
              mismatched_cycles: 0,
              overlap_decisions: 0,
              total_decisions: 2,
              parity_status: 'NO_OVERLAP',
              parity_ratio: null,
              parity_pct: null,
              signal_parity_pct: null,
              return_diff_bps: '0',
              return_diff_usdt: '0',
            },
            min_notional_lot_gap: { return_diff_bps: '0', return_diff_usdt: '0' },
            slippage_and_fee_diff: { return_diff_bps: '-10', return_diff_usdt: '-0.5' },
            funding_and_restart_diff: {
              return_diff_bps: '-5',
              return_diff_usdt: '-0.25',
              funding_diff_bps: '-5',
              restart_diff_bps: '0',
            },
            funding_bps: '-5',
            restart_bps: '0',
            unattributed_bps: '65',
            unattributed_usdt: '3.25',
            conservation_passed: true,
          },
        ],
      },
    };

    const adapted = adaptApi({ attribution });
    expect(adapted.live_vs_shadow?.comparison_source).toBe('SHADOW_500_PROXY');
    expect(adapted.live_vs_shadow?.live_tier_usdt).toBe('500');
    expect(adapted.live_vs_shadow?.reference_tier_usdt).toBe('2000');
    expect(adapted.live_vs_shadow?.signal_parity_pct).toBeNull();
    expect(adapted.live_vs_shadow?.parity_status).toBe('NO_OVERLAP');
    expect(adapted.live_vs_shadow?.overlap_decisions).toBe(0);
    expect(adapted.live_vs_shadow?.total_decisions).toBe(2);
    expect(adapted.live_vs_shadow?.unattributed_bps).toBe('65');

    render(<LiveVsShadowAttributionCard attribution={adapted.live_vs_shadow} hide={false} />);

    const panel = screen.getByTestId('v4-live-shadow-panel').textContent ?? '';
    expect(panel).toContain('影子 $500 代理 vs 影子 $2,000 归因');
    expect(panel).toContain('影子 $500 代理净值');
    expect(panel).toContain('影子 $2,000 基准净值');
    expect(panel).not.toContain('实盘');
    expect(panel).not.toMatch(/SHADOW_500_PROXY|NO_OVERLAP|CONFIGURED_FLAT/);
    expect(screen.getByTestId('v4-attr-comparison-source').textContent).toContain('影子代理');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('无重叠决策 (0/2)');
    expect(screen.getByTestId('v4-attr-unattributed').textContent).toContain('65 bps');
  });

  it('gracefully handles absent optional fields and masks values when hide=true', () => {
    const adapted = adaptApi({});
    expect(adapted.portfolio_v2).toBeNull();
    expect(adapted.live_vs_shadow).toBeNull();

    const { rerender } = render(
      <>
        <PortfolioManifestCard portfolio={adapted.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adapted.live_vs_shadow} hide={false} />
      </>
    );

    expect(screen.getByTestId('v4-portfolio-panel').textContent).toContain('暂无数据');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('待核验');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).toContain('按日待同步');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).toContain('来源待同步');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).not.toContain('实盘');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('暂无数据');

    rerender(
      <>
        <PortfolioManifestCard
          portfolio={{
            strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
            strategy_version: '1.0.0',
            symbol_weights: { BTCUSDT: '0.5', ETHUSDT: '0.3', SOLUSDT: '0.2' },
            sleeve_weights: null,
            gross_leverage: '2.10',
            max_gross_leverage: '1.85',
            catastrophe_stop_status: 'UNPROTECTED_FAULT',
          }}
          hide={true}
        />
        <LiveVsShadowAttributionCard
          attribution={{
            as_of_date: '2026-12-24',
            live_source: 'EXECUTION_WORKER',
            comparison_source: 'LIVE_EXECUTION',
            live_tier_usdt: '500',
            reference_tier_usdt: '5000',
            live_equity_usdt: '500',
            shadow_equity_usdt: '5000',
            signal_parity: '100',
            signal_parity_pct: '100',
            parity_status: 'OK',
            overlap_decisions: 1,
            total_decisions: 1,
            min_notional_lot_gap: '0',
            slippage_and_fee_diff: '0',
            funding_and_restart_diff: '0',
            funding_bps: '0',
            restart_bps: '0',
            unattributed_bps: '12',
            unattributed_usdt: '0.6',
            status: 'AVAILABLE',
          }}
          hide={true}
        />
      </>
    );

    expect(screen.getByTestId('v4-symbol-btc').textContent).toContain('••••');
    expect(screen.getByTestId('v4-leverage-meter').textContent).toContain('••');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('未保护故障');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('••••');
    expect(screen.getByTestId('v4-attr-unattributed').textContent).toContain('••••');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('••••');
  });

  it('consumes live backend /v1/ops (symbol_weights, CONFIGURED_FLAT fallback) and /v1/attribution (canonical fallback with comparison_source & coverage)', () => {
    const ops: Snapshot = {
      ...baseEnvelope,
      portfolio_manifest: {
        abi_version: 'V4.0',
        strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
        strategy_version: '1.0.0',
        spec_sha256: 'a'.repeat(64),
        artifact_sha256: 'b'.repeat(64),
        observation_mode: 'SIMULATION',
        symbols: ['BTCUSDT', 'ETHUSDT', 'SOLUSDT'],
        target_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
        symbol_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
        sleeve_weights: null,
        gross_leverage: '0.56',
        target_gross_leverage: '0.72',
        max_gross_leverage: '1.85',
        max_leg_leverage: '0.95',
        catastrophe_stop_status: 'SIMULATED_PROTECTED',
        algo_sl_status: 'SIMULATED_PROTECTED',
        active_stop_count: 2,
      },
      registered_manifests: [
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
          strategy_version: '1.0.0',
          spec_sha256: 'a'.repeat(64),
          observation_mode: 'SIMULATION',
        },
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
          strategy_version: '1.0.0',
          spec_sha256: 'c'.repeat(64),
          observation_mode: 'SHADOW_OBSERVATION',
        },
      ],
    };

    const canonicalFourWay = {
      status: 'AVAILABLE',
      live_source: 'EXECUTION_WORKER',
      comparison_source: 'LIVE_EXECUTION',
      live_tier_usdt: '500',
      primary_reference_tier_usdt: '5000',
      shadow_tiers_summary: {
        '500': { latest_equity_usdt: '502.4' },
        '5000': { latest_equity_usdt: '5038.1' },
      },
      days: [
        {
          utc_day: 20454,
          utc_date: '2026-01-01',
          strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
          comparison_source: 'LIVE_EXECUTION',
          live_tier_usdt: '500',
          reference_tier_usdt: '5000',
          live_equity_usdt: '502.4',
          shadow_equity_usdt: '5038.1',
          signal_parity: {
            matched_cycles: 1,
            mismatched_cycles: 0,
            overlap_decisions: 1,
            total_decisions: 2,
            parity_status: 'PARTIAL_OVERLAP',
            parity_ratio: '1',
            parity_pct: '100',
            signal_parity_pct: '100',
            return_diff_bps: '0',
            return_diff_usdt: '0',
          },
          min_notional_lot_gap: { return_diff_bps: '-24.5', return_diff_usdt: '-1.225' },
          slippage_and_fee_diff: { return_diff_bps: '-3.6', return_diff_usdt: '-0.18' },
          funding_and_restart_diff: {
            return_diff_bps: '0.4',
            return_diff_usdt: '0.02',
            funding_diff_bps: '0.4',
            restart_diff_bps: '0',
          },
          funding_bps: '0.4',
          restart_bps: '0',
          unattributed_bps: '10',
          unattributed_usdt: '0.5',
          conservation_passed: true,
        },
      ],
    };

    const attributionFull: Snapshot = {
      ...baseEnvelope,
      components: { portfolio_four_way_attribution: canonicalFourWay },
      daily_portfolio_attribution: canonicalFourWay,
      live_vs_shadow: {
        status: 'AVAILABLE',
        as_of_date: '2026-01-01',
        live_source: 'EXECUTION_WORKER',
        comparison_source: 'LIVE_EXECUTION',
        live_tier_usdt: '500',
        reference_tier_usdt: '5000',
        live_equity_usdt: '502.4',
        shadow_equity_usdt: '5038.1',
        signal_parity: '100',
        signal_parity_pct: '100',
        parity_status: 'PARTIAL_OVERLAP',
        overlap_decisions: 1,
        total_decisions: 2,
        min_notional_lot_gap: '-1.225',
        slippage_and_fee_diff: '-0.18',
        funding_and_restart_diff: '0.02',
        funding_bps: '0.4',
        restart_bps: '0',
        unattributed_bps: '10',
        unattributed_usdt: '0.5',
      },
    };

    const adaptedFull = adaptApi({ ops, attribution: attributionFull });
    expect(adaptedFull.ops.registered_manifests).toHaveLength(2);
    expect(adaptedFull.portfolio_v2).toEqual({
      strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
      strategy_version: '1.0.0',
      symbol_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
      sleeve_weights: null,
      gross_leverage: '0.56',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'SIMULATED_PROTECTED',
    });

    const attributionCanonicalOnly: Snapshot = {
      ...baseEnvelope,
      components: { portfolio_four_way_attribution: canonicalFourWay },
      daily_portfolio_attribution: canonicalFourWay,
    };
    const opsFallbackOnly: Snapshot = {
      ...baseEnvelope,
      registered_manifests: [
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
          strategy_version: '1.0.0',
          observation_mode: 'SIMULATION',
          execution_profile: { max_gross_leverage: '1.85' },
          catastrophe_stop: { floor_pct: '0.15' },
        },
      ],
    };
    const adaptedFallback = adaptApi({ ops: opsFallbackOnly, attribution: attributionCanonicalOnly });
    expect(adaptedFallback.live_vs_shadow).toEqual(adaptedFull.live_vs_shadow);
    expect(adaptedFallback.portfolio_v2).toEqual({
      strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
      strategy_version: '1.0.0',
      symbol_weights: { BTCUSDT: '—', ETHUSDT: '—', SOLUSDT: '—' },
      sleeve_weights: null,
      gross_leverage: '—',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'CONFIGURED_FLAT',
    });

    render(
      <>
        <PortfolioManifestCard portfolio={adaptedFull.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adaptedFull.live_vs_shadow} hide={false} />
      </>
    );
    expect(screen.getByTestId('v4-portfolio-panel').textContent).toContain('防守型 3M 五袖套组合');
    expect(screen.getByTestId('v4-symbol-btc').textContent).toContain('16.0%');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('模拟保护');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('100% (1/2)');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('-1.225 USDT');
    expect(screen.getByTestId('v4-attr-unattributed').textContent).toContain('10 bps');
  });
});
