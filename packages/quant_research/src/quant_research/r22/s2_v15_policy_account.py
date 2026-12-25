"""Adapt policy intents to canonical EXIT tickets, path NAV and paired weekly returns."""

import numpy as np

from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    OOS_START_MS,
    X0_12H,
    X0_24H,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3Signal, run_episode_lifecycle, run_l3_account, size_v15_entry
from .s2_v15_exec_tape import build_clock_grid_4h, load_dev_tape
from .s2_v15_exit_eval import leave_best_week_out_lead

SPECS = {2: (1, X0_12H), 3: (1, X0_24H), 6: (-1, X0_12H), 7: (-1, X0_24H)}


class Replay:
    def __init__(self, asset, hours, data):
        self.tape, _ = load_dev_tape(asset)
        self.grid = build_clock_grid_4h(self.tape, shift_hours=hours)
        self.paths = {
            c.name: make_v15_path(asset, cost=c) for c in (BASE_PROXY_COST, ADVERSE_PROXY_COST)
        }
        self.d = data
        for key in ("time", "prior_close", "atr_4h"):
            np.testing.assert_array_equal(getattr(self.grid, key)[: len(data["time"])], data[key])

    def signal(self, i, action):
        side, spec = SPECS[action]
        return L3Signal(
            int(self.grid.time[i]), int(self.grid.bar_idx[i]), side, spec, self.grid.atr_4h_dec[i]
        )

    def account(self, idx, actions, cost, name):
        # No ex-post gap or label mask. EXIT handles causal admission and displacement.
        signals = [self.signal(i, a) for i, a in zip(idx, actions, strict=True) if a]
        result = run_l3_account(
            self.tape,
            signals,
            self.paths[cost],
            policy_name=name,
            start_ms=OOS_START_MS,
            engine="fast",
        )
        if result.unresolved_tail_trades:
            raise ValueError("Unresolved EXIT L3 trade")
        return {
            **result.metrics,
            "weekly_returns": result.weekly_returns,
            "mark_gap_exposed_trades": len(result.mark_gap_exposed_trades),
        }

    def verify(self):
        """Sample each side and horizon. ADVERSE reprices the exact BASE ticket."""
        d = self.d
        base = self.paths["BASE_PROXY"]
        count = 0
        worst = 0.0
        for action in SPECS:
            eligible = np.flatnonzero(
                d["valid"] & d["feasible"][:, action] & ~d["unresolved_tail"][:, action]
            )
            if not len(eligible):
                raise ValueError("No X0 parity sample")
            for i in eligible[np.linspace(0, len(eligible) - 1, 8, dtype=int)]:
                sig = self.signal(i, action)
                stop, qty, _, reject = size_v15_entry(
                    asset=self.tape.asset,
                    decision_ms=sig.decision_ms,
                    perp_close=self.grid.prior_close_dec[i],
                    mark_close=self.tape.mark_price(
                        sig.bar_idx - 1, "close", allow_perp_proxy=False
                    ),
                    atr_4h=sig.atr_4h,
                    side=sig.side,
                    nav=base.config.initial_cash,
                    path=base,
                )
                if reject is not None or stop is None or qty <= 0:
                    raise ValueError("Shared X0 ticket mismatch")
                for cost, key in (("BASE_PROXY", "base_net_r"), ("ADVERSE_PROXY", "adverse_net_r")):
                    ep = run_episode_lifecycle(
                        self.tape,
                        bar_idx=sig.bar_idx,
                        side=sig.side,
                        atr_4h=sig.atr_4h,
                        exit_spec=sig.exit_spec,
                        path=self.paths[cost],
                        ticket_override=(stop, qty),
                        strict_mark_gap_unsupported=True,
                    )
                    if (
                        ep.unresolved_tail
                        or ep.filled != d["filled"][i, action]
                        or ep.resolution_ms != d["resolution_ms"][i, action]
                    ):
                        raise ValueError("Shared X0 fill or timing mismatch")
                    err = abs(float(ep.net_r) - d[key][i, action])
                    if not err <= 1e-10:
                        raise ValueError(f"Shared X0 return mismatch {cost} {i} {action} {err}")
                    worst = max(worst, float(err))
                    count += 1
        return {"n": count, "max_abs_error_r": worst, "resolution_mismatches": 0}


def lead(a, b):
    return leave_best_week_out_lead(a["weekly_returns"], b["weekly_returns"])
