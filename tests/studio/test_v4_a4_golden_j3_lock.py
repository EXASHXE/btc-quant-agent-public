"""Golden Regression Lock (S-CLEAN-4) for DEF-3M and BAL-3M ABI-V4 portfolios.

Strictly DEV (< 2026-04-01 UTC) read-only regression lock covering:
1. Fresh standalone pure-stdlib CandidateManifestV2 + candidate.py export, AST hygiene,
   data-pin verification, and fail-closed HOLD guard on SP2_ALPHA_SC4_R1B_3M & SP2_ALPHA_SC4.
2. Isolated `python -I -S -B` J3 parity (exact 0-diff vs Research) across 4 DEV windows
   (FULL_SLICE, EARLY, MID, RECENT) x all 4 capital tiers ($500 / $1,000 / $2,000 / $5,000),
   with mid-run StrategyStateV2.to_json()/from_json() crash/restart 0-diff equivalence.
3. Deterministic S2 stale (>120h) and missing-S2 degradation parity (exact 0-diff vs Research)
   on a DEV window where live S2 risk-off is 100% active.
4. Full 4.25-year DEV (2022-01-01..2026-04-01 UTC) exact 5m perp + 5m mark Catastrophe-SL
   zero-trigger audit and isolated liquidation headroom verification across all 4 tiers.
5. Golden SHA-256 digest & metric invariant lock (full 4.25yr canonical weight trajectories,
   32-cell isolated decision streams, worst 5m excursion headroom, and exact full 4.25yr
   l3_simulator.py replay metrics).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import math
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
QUANT_CORE_SRC = REPO_ROOT / "packages/quant_core/src"
if importlib.util.find_spec("quant_core") is None and str(QUANT_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(QUANT_CORE_SRC))

from quant_research.step4.lanes.common.l3_simulator import BINANCE_USDM_FILTERS
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HARD_WALL_MS, HOUR_MS
from quant_research.studio.data.market import PANEL_V2_MANIFEST, PANEL_V2_SHA, reference_panel
from quant_research.studio.engine.diagnostics import utc_close_daily_returns
from quant_research.studio.engine.replay import prepare, replay
from quant_research.studio.export import (
    _assert_pure_stdlib_ast,
    export_portfolio_v2,
    isolated_portfolio,
)
from quant_research.studio.export.verify_portfolio_v2_parity import (
    build_isolated_frames_from_panel,
    load_s2_tables_for_export,
)
from quant_research.studio.sdk.plugins.spack2_portfolio import (
    compute_spack2_portfolio_weights,
    get_finalist_portfolio_params,
)
from quant_research.studio.sdk.reference import reference

from quant_core.plugins import (
    DEFAULT_CATASTROPHE_STOP_V4,
    HOLD_PORTFOLIO_IDS,
    build_preset_parameters,
)
from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    HARD_MAX_GROSS_LEVERAGE,
    REQUIRED_S2_SERIES_WAVE0,
    CandidateManifestV2,
)
from quant_core.strategy_contracts import StrategyContractError

# ---------------------------------------------------------------------------
# Golden Constants (Strictly DEV < 2026-04-01 UTC; Never Touches Holdout)
# ---------------------------------------------------------------------------

FINALISTS: tuple[str, ...] = ("SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M")
CAPITAL_TIERS: tuple[int, ...] = (500, 1000, 2000, 5000)
FULL_DEV_START_MS: int = 1_640_995_200_000  # 2022-01-01T00:00:00Z
DEV_WARMUP_BAR0_MS: int = 1_638_320_400_000  # 2021-12-01T01:00:00Z

# 4 DEV windows strictly < ACTIVE_DEV_END_MS (2026-04-01T00:00:00Z):
#   (start_ms, end_ms, warmup_bars)
GOLDEN_WINDOWS: dict[str, tuple[int, int, int]] = {
    # Bar 0 of full DEV -> eval 2022-02-19T01Z..2022-02-21T00Z (49/49 active across all 4 tiers)
    "FULL_SLICE": (DEV_WARMUP_BAR0_MS, DEV_WARMUP_BAR0_MS + (1920 + 48) * HOUR_MS, 1920),
    # Bear / post-FTX -> eval 2022-12-29T00Z..2022-12-31T00Z (covers SOL +31.06% spike + 100% S2 risk-off)
    "EARLY": (1_667_088_000_000, 1_667_088_000_000 + (1440 + 48) * HOUR_MS, 1440),
    # Post-ETF mid-DEV -> eval 2024-05-14T00Z..2024-05-16T00Z (high exposure + S2 risk-off->on transition)
    "MID": (1_710_460_800_000, 1_710_460_800_000 + (1440 + 48) * HOUR_MS, 1440),
    # Late DEV boundary -> eval 2026-03-30T00Z..2026-04-01T00Z (ends 2026-03-31T23Z < 2026-04-01 + 100% S2 risk-off)
    "RECENT": (ACTIVE_DEV_END_MS - (1440 + 48) * HOUR_MS, ACTIVE_DEV_END_MS, 1440),
}

GOLDEN_EXPORT_SHAS: dict[str, dict[str, str]] = {
    "SP2_DEFENSIVE_RB5_R1B_3M": {
        "spec_sha256": "51fe13db1b2b0d424f5dcc68d7b90a38fd989ccc0b014a66fd36bb1902de1048",
        "artifact_sha256": "3d02235bcf347ff061772071d6b84c99c05e00ccdf94dc376e8ef2afd917b547",
    },
    "SP2_BALANCED_RB5_R1B_3M": {
        "spec_sha256": "180d7560b354e5d61ccc6ed4f0ee14a93cd6a7feab5c8ae933b0a688705fa1ba",
        "artifact_sha256": "cc94592acaa8d3f94d227252b57b8644119408a15b94804fc377792be758be7a",
    },
}

# Full 4.25-year DEV (2022-01-01..2026-04-01 UTC) canonical target-weight trajectory digests & bounds.
GOLDEN_FULL_4Y_WEIGHTS: dict[tuple[str, int], dict[str, Any]] = {
    ("SP2_DEFENSIVE_RB5_R1B_3M", 500): {
        "sha256": "1752c9488bf4244254e2a517e68313d3aa753efc834d0bdb4619e8854098f04d",
        "active_bars": 30741,
        "max_gross": Decimal("1.059455"),
        "max_leg": Decimal("0.526309"),
        "active_checks": 51825,
    },
    ("SP2_DEFENSIVE_RB5_R1B_3M", 1000): {
        "sha256": "792dba5f517687003137ab54acaaf082040acd9e17974fc509399d7a9b821a0a",
        "active_bars": 32907,
        "max_gross": Decimal("1.116397"),
        "max_leg": Decimal("0.526309"),
        "active_checks": 67868,
    },
    ("SP2_DEFENSIVE_RB5_R1B_3M", 2000): {
        "sha256": "3e2360abdc3079acbf9854ebce64222444b30cf01b29266eaa0f842b5e026d37",
        "active_bars": 33842,
        "max_gross": Decimal("1.167706"),
        "max_leg": Decimal("0.527102"),
        "active_checks": 80340,
    },
    ("SP2_DEFENSIVE_RB5_R1B_3M", 5000): {
        "sha256": "8fb56204ed546c79f676d87fcb4639f70c17a81858c4085f8ede7c911fceeb23",
        "active_bars": 34549,
        "max_gross": Decimal("1.177967"),
        "max_leg": Decimal("0.52726"),
        "active_checks": 85305,
    },
    ("SP2_BALANCED_RB5_R1B_3M", 500): {
        "sha256": "3c2a8d44d4fc376b35671338622b589002125433af17ec66f050d81404d1700d",
        "active_bars": 32675,
        "max_gross": Decimal("1.540271"),
        "max_leg": Decimal("0.719712"),
        "active_checks": 66393,
    },
    ("SP2_BALANCED_RB5_R1B_3M", 1000): {
        "sha256": "04ee83953fc7c04214a2733db01bb53e1223c8b7dfdc0a2124f6f3510399dbb4",
        "active_bars": 33983,
        "max_gross": Decimal("1.477911"),
        "max_leg": Decimal("0.719712"),
        "active_checks": 80425,
    },
    ("SP2_BALANCED_RB5_R1B_3M", 2000): {
        "sha256": "c5765d873b4094e02c9ffc70f6659b837099f135f556a62817d0eb42ee43f3c4",
        "active_bars": 34412,
        "max_gross": Decimal("1.546661"),
        "max_leg": Decimal("0.719712"),
        "active_checks": 84486,
    },
    ("SP2_BALANCED_RB5_R1B_3M", 5000): {
        "sha256": "020c4e05865b7c886a847e5f3943c9f5feb161dfbfacd3bae4119f2affbd390b",
        "active_bars": 34639,
        "max_gross": Decimal("1.566984"),
        "max_leg": Decimal("0.720029"),
        "active_checks": 86201,
    },
}

# 32-cell isolated `python -I -S -B` canonical decision-stream SHA-256 locks:
# (window_name, strategy_id, capital_tier) -> SHA-256 of canonical (decision_ms, target_weights, catastrophe_stops)
GOLDEN_ISOLATED_DECISION_SHAS: dict[tuple[str, str, int], str] = {
    ("FULL_SLICE", "SP2_DEFENSIVE_RB5_R1B_3M", 500): "fac7fdec95c460917bb9cd669ae1b928994e41ce028983574ca5e0b013da1822",
    ("FULL_SLICE", "SP2_DEFENSIVE_RB5_R1B_3M", 1000): "75c966faac61f6df7fefe544e4583c8ca387c109a571ed679efcd1fb844753cf",
    ("FULL_SLICE", "SP2_DEFENSIVE_RB5_R1B_3M", 2000): "8a4da4afa522d6aa3da09e81816da025f72968912bdc8e0c3496cdbf27347b6f",
    ("FULL_SLICE", "SP2_DEFENSIVE_RB5_R1B_3M", 5000): "66de63b602f36585187c9397957870b520d87800b9e56601504616b6c0972f10",
    ("FULL_SLICE", "SP2_BALANCED_RB5_R1B_3M", 500): "967e4df6379b15e2075260e13346d5711e970532d0e1898e0c9b3ecdc9b2bb98",
    ("FULL_SLICE", "SP2_BALANCED_RB5_R1B_3M", 1000): "a690e414fe0b9fdcf02e115fd43fa2c458fd8f4a0af9f4b65c1527e6a891df4c",
    ("FULL_SLICE", "SP2_BALANCED_RB5_R1B_3M", 2000): "3291bcb3a69938f8d87d0f8ab13705d89dcb0914ab2cb3ea598ac09927e3f3cf",
    ("FULL_SLICE", "SP2_BALANCED_RB5_R1B_3M", 5000): "7efc2e20b0029dbefc8d40f07829b7521fe9cb9c709973cdad7b03dc969c1dc8",
    ("EARLY", "SP2_DEFENSIVE_RB5_R1B_3M", 500): "02b91232471a94338998aeb65d5b97c17c9040619bfde7ea57adcb821f61559f",
    ("EARLY", "SP2_DEFENSIVE_RB5_R1B_3M", 1000): "d11c1c0a3b78322cbefc77ea9ff30f1e445ba73a6f4f4274bc0842ad81de4c62",
    ("EARLY", "SP2_DEFENSIVE_RB5_R1B_3M", 2000): "d11c1c0a3b78322cbefc77ea9ff30f1e445ba73a6f4f4274bc0842ad81de4c62",
    ("EARLY", "SP2_DEFENSIVE_RB5_R1B_3M", 5000): "c89636d4f25247a18ed493f5fb4e04f73b2cdb4fb586a96bd02ea412973f5b86",
    ("EARLY", "SP2_BALANCED_RB5_R1B_3M", 500): "2599eb2f40ba8964accb2f617b8e8cf1d3f91ae761915456f77bc24fbe3f4608",
    ("EARLY", "SP2_BALANCED_RB5_R1B_3M", 1000): "edf4d506003e64eafe6b81f109332573b89f647305cbf46628ba687d107a39fc",
    ("EARLY", "SP2_BALANCED_RB5_R1B_3M", 2000): "852ec6c15d499edbdec0daeb46be87a8f55e38abc0e551e5acc9a0e9d2f190f4",
    ("EARLY", "SP2_BALANCED_RB5_R1B_3M", 5000): "18aeaefe9ebdd39afa64baf88794f4b95d7ed2066bddf6d4ef08c72f0f038a95",
    ("MID", "SP2_DEFENSIVE_RB5_R1B_3M", 500): "af50f2b40f146374c1384c86ecf31c39f25989639887a1a21b4c2a4b2e153691",
    ("MID", "SP2_DEFENSIVE_RB5_R1B_3M", 1000): "7e359b9b5ffc4a60e5b4ae116e90bd5ce9f01c2484881fcfed00a5718c52d9c4",
    ("MID", "SP2_DEFENSIVE_RB5_R1B_3M", 2000): "b2ab669fc26b51a542e6855145533c16f836b994d0b85a2ada584f1845788151",
    ("MID", "SP2_DEFENSIVE_RB5_R1B_3M", 5000): "ecc49d3c70c89c07efa6f84c834ef44c1354aa50dd59455c1d27381bb991d8b7",
    ("MID", "SP2_BALANCED_RB5_R1B_3M", 500): "3db0db425623c6859c77909352590d1ec17a769647f23caab16091beee836f26",
    ("MID", "SP2_BALANCED_RB5_R1B_3M", 1000): "073cf211551b31c0c40e4a1eb346513900b40acdb645d442905fd18f94a17de9",
    ("MID", "SP2_BALANCED_RB5_R1B_3M", 2000): "83103025995a7ca01a877fe4e6fc4434c34ac9c0112bfccc56ed0cb058ca0d6d",
    ("MID", "SP2_BALANCED_RB5_R1B_3M", 5000): "70c88feefee480d94760fbb8bf0f093067444b5e8b490a0597a9df8cafcc7f7a",
    ("RECENT", "SP2_DEFENSIVE_RB5_R1B_3M", 500): "dbfb029c6a5bc1da3e3bb565738a55fa17e567bc14dabb698bb95a11bfec2365",
    ("RECENT", "SP2_DEFENSIVE_RB5_R1B_3M", 1000): "3dc59f87e378dc98ddaf047cb8188eaf076ca2dfa0d30ae5b0db655916b63282",
    ("RECENT", "SP2_DEFENSIVE_RB5_R1B_3M", 2000): "6e5ef8700a8443d0bb538ba89f507e36337e1a60e3c03c668324bc34f795ff6d",
    ("RECENT", "SP2_DEFENSIVE_RB5_R1B_3M", 5000): "393138252d6d7d7d6736f911a08e7ceee8be10b722c6b0a5ebd08513468cc670",
    ("RECENT", "SP2_BALANCED_RB5_R1B_3M", 500): "9dfffdef3a7c98bea4188f3477101343a2edd6e41d5f4bbf8b0a78a9f34721eb",
    ("RECENT", "SP2_BALANCED_RB5_R1B_3M", 1000): "06d13950ff913d89671cd0a33013d5d49cde5432dc10994dd81206f56afe04fa",
    ("RECENT", "SP2_BALANCED_RB5_R1B_3M", 2000): "f7522d5cda4dc62273beda3d3778ff9324cf1efc2d28063dc78edb4283b3f0a2",
    ("RECENT", "SP2_BALANCED_RB5_R1B_3M", 5000): "5a69e99f819eb0bae8e908168dfa6ac4a201eb02b3a9da0eb4c743ef0022e108",
}

GOLDEN_S2_DEGRADED_SHAS: dict[str, str] = {
    "SP2_DEFENSIVE_RB5_R1B_3M": "fad33a25fd332e2a8dc09fd534335a7461d33079b7fbfcb69ed20191cd7594b3",
    "SP2_BALANCED_RB5_R1B_3M": "1abc38ee6e857c0d290eb3ba2f539bde679d2819a6c680a278952335bf40cf05",
}

# Exact full 4.25-year l3_simulator.py ($5,000, 10bp, 1xF) golden invariants.
GOLDEN_L3_METRICS_5K: dict[str, dict[str, Any]] = {
    "SP2_DEFENSIVE_RB5_R1B_3M": {
        "sharpe": 1.987,
        "net_pct": 151.56,
        "peak_dd_pct": 5.87,
        "n_fills": 2917,
        "n_episodes": 793,
    },
    "SP2_BALANCED_RB5_R1B_3M": {
        "sharpe": 1.8587,
        "net_pct": 224.5,
        "peak_dd_pct": 9.2,
        "n_fills": 2943,
        "n_episodes": 746,
    },
}

_FORBIDDEN_IO_MODULES = frozenset(
    {"os", "pathlib", "time", "datetime", "socket", "http", "urllib", "subprocess", "shutil", "tempfile"}
)


def _reject_json_float_or_const(token: str) -> Any:
    raise ValueError(f"Binary float or non-standard JSON constant forbidden: {token!r}")


def _resolve_dev_paths() -> tuple[Path, Path, Path] | None:
    ref_p = Path(os.environ.get("REF", "/root/workspace/quant/data/active/studio_ref_panel_v2"))
    exog_p = Path(
        os.environ.get("QUANT_EXOGENOUS_ROOT", "/root/workspace/quant/data/active/exogenous_s2_v1")
    )
    mf_p = Path(
        os.environ.get(
            "QUANT_DEV_MANIFEST",
            "/root/workspace/quant/evidence/PKG-STUDIO-DATA-INTEGRITY-R1B-20261224/dev_file_manifest_r1b_repaired.json",
        )
    )
    if ref_p.is_dir() and exog_p.is_dir() and mf_p.is_file():
        return ref_p, exog_p, mf_p
    return None


def _hash_canonical_weight_matrix(
    decision_ms: np.ndarray,
    symbols: tuple[str, ...],
    w_mat: np.ndarray,
    *,
    eval_start_ms: int,
) -> tuple[str, int, Decimal, Decimal]:
    h = hashlib.sha256()
    nz = 0
    max_g = Decimal("0")
    max_l = Decimal("0")
    for i, t in enumerate(decision_ms):
        if int(t) < eval_start_ms:
            continue
        parts = [str(int(t))]
        gross = Decimal("0")
        active = False
        for j, sym in enumerate(symbols):
            wf = float(w_mat[i, j])
            wd = Decimal(repr(wf)) if wf != 0.0 else Decimal("0")
            if wd != Decimal("0"):
                active = True
            aw = abs(wd)
            gross += aw
            max_l = max(max_l, aw)
            rendered = format(wd, "f")
            if "." in rendered:
                rendered = rendered.rstrip("0").rstrip(".")
            parts.append(f"{sym}={rendered}")
        if active:
            nz += 1
        max_g = max(max_g, gross)
        h.update(("|".join(parts) + "\n").encode("utf-8"))
    return h.hexdigest(), nz, max_g, max_l


def _hash_isolated_decisions(decisions: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for d in decisions:
        rec = {
            "decision_ms": d["decision_ms"],
            "target_weights": d["target_weights"],
            "catastrophe_stops": d["catastrophe_stops"],
        }
        h.update((json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
    return h.hexdigest()


def _isolated_liq_distance(leverage: float, mmr: float, side: int) -> float:
    """Exact isolated-margin liquidation distance as fraction of entry/reference price."""
    denom = (1.0 + mmr) if side == -1 else (1.0 - mmr)
    return (1.0 / leverage - mmr) / denom


def _aggregate_5m_extrema_to_1h(
    df_map: dict[str, pd.DataFrame],
    *,
    offset_ms: int,
) -> dict[str, tuple[pd.Series, pd.Series]]:
    out: dict[str, tuple[pd.Series, pd.Series]] = {}
    for sym, df in df_map.items():
        oms = df["open_ms"].to_numpy(dtype=np.int64)
        bucket = ((oms - offset_ms) // HOUR_MS) * HOUR_MS
        grp = pd.DataFrame(
            {
                "b": bucket,
                "h": df["high"].to_numpy(dtype=np.float64),
                "l": df["low"].to_numpy(dtype=np.float64),
            }
        ).groupby("b", sort=False)
        out[sym] = (grp["h"].max(), grp["l"].min())
    return out


# ---------------------------------------------------------------------------
# Module-Scoped Shared Read-Only DEV Fixtures (Fast, Real Data, Zero Mocks)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def dev_ctx(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    paths = _resolve_dev_paths()
    if paths is None:
        pytest.skip("requires local read-only DEV studio_ref_panel_v2 and exogenous_s2_v1")
    ref_p, exog_p, mf_p = paths

    # Strictly guard DEV < 2026-04-01 UTC (< HARD_WALL_MS 2026-05-01 UTC).
    assert ACTIVE_DEV_END_MS == 1_775_001_600_000
    assert ACTIVE_DEV_END_MS < HARD_WALL_MS
    for wname, (ws, we, _warm) in GOLDEN_WINDOWS.items():
        assert ws < we <= ACTIVE_DEV_END_MS, f"window {wname} crosses DEV boundary"

    prev_env = {
        k: os.environ.get(k) for k in ("QUANT_DEV_MANIFEST", "QUANT_EXOGENOUS_ROOT", "REF")
    }
    os.environ["QUANT_DEV_MANIFEST"] = str(mf_p)
    os.environ["QUANT_EXOGENOUS_ROOT"] = str(exog_p)
    os.environ["REF"] = str(ref_p)
    try:
        panel_full = reference_panel(
            ref_p, MAJORS_3, (FULL_DEV_START_MS, ACTIVE_DEV_END_MS), False, extended=True, swarm=True
        )
        assert int(panel_full["decision_ms"].max()) < ACTIVE_DEV_END_MS
        s2_tables = load_s2_tables_for_export(exogenous_root=exog_p)
        for sname, sdf in s2_tables.items():
            assert int(sdf["available_ms"].max()) < ACTIVE_DEV_END_MS, f"S2 {sname} crossed DEV wall"

        # Fresh standalone pure-stdlib exports for BOTH DEF-3M and BAL-3M.
        export_root = tmp_path_factory.mktemp("s_clean_4_exports")
        exports: dict[str, tuple[Path, CandidateManifestV2]] = {}
        for sid in FINALISTS:
            out_dir = export_root / sid
            manifest = export_portfolio_v2(
                sid, out_dir, quant_core_path=QUANT_CORE_SRC, exogenous_root=exog_p
            )
            exports[sid] = (out_dir, manifest)

        # Shared full 4.25-year Research weights across all 2 x 4 = 8 (strategy, tier) cells.
        full_weights: dict[tuple[str, int], tuple[Any, np.ndarray]] = {}
        for sid in FINALISTS:
            for cap in CAPITAL_TIERS:
                r_params = get_finalist_portfolio_params(sid, capital_usdt=float(cap))
                r_params["exogenous_root"] = str(exog_p)
                c, w_res, _, _ = compute_spack2_portfolio_weights(
                    "SPACK2-PORTFOLIO", panel_full, r_params, capital_usdt=float(cap)
                )
                full_weights[(sid, cap)] = (c, w_res)

        # Shared full 4.25-year 5m perp + 5m mark tape (reused for BOTH 5m SL audit & L3 replay).
        tape_full = prepare(MAJORS_3, (FULL_DEV_START_MS, ACTIVE_DEV_END_MS), cache=None)
        for sym in MAJORS_3:
            assert int(tape_full["raw_5m_perp_by_symbol"][sym]["open_ms"].max()) < ACTIVE_DEV_END_MS
            assert int(tape_full["raw_5m_mark_by_symbol"][sym]["open_ms"].max()) < ACTIVE_DEV_END_MS

        yield {
            "ref_p": ref_p,
            "exog_p": exog_p,
            "mf_p": mf_p,
            "panel_full": panel_full,
            "s2_tables": s2_tables,
            "exports": exports,
            "full_weights": full_weights,
            "tape_full": tape_full,
        }
    finally:
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# 1. Fresh Standalone Export, Pure-Stdlib Hygiene & HOLD Gate
# ---------------------------------------------------------------------------


def test_s_clean_4_fresh_export_hygiene_and_hold_gate(
    dev_ctx: dict[str, Any], tmp_path: Path
) -> None:
    """Verify fresh pure-stdlib standalone exports for DEF-3M & BAL-3M and Alpha HOLD gates."""
    for sid in FINALISTS:
        out_dir, manifest = dev_ctx["exports"][sid]
        cand_path = out_dir / "candidate.py"
        manifest_path = out_dir / "candidate_manifest.json"
        assert cand_path.is_file() and manifest_path.is_file()

        # Zero binary floats / non-standard JSON constants in emitted manifest.
        raw_manifest = manifest_path.read_text(encoding="utf-8")
        json.loads(
            raw_manifest,
            parse_float=_reject_json_float_or_const,
            parse_constant=_reject_json_float_or_const,
        )
        assert CandidateManifestV2.from_json(raw_manifest) == manifest

        # Lock deterministic spec_sha256 & artifact_sha256 + canonical contract pins.
        assert manifest.spec_sha256 == GOLDEN_EXPORT_SHAS[sid]["spec_sha256"]
        assert manifest.artifact_sha256 == GOLDEN_EXPORT_SHAS[sid]["artifact_sha256"]
        assert manifest.symbols == MAJORS_3
        assert manifest.warmup_bars == {"1h": 1440, "5m": 12}
        assert manifest.required_s2_series == REQUIRED_S2_SERIES_WAVE0
        assert manifest.execution_profile.max_gross_leverage == DEFAULT_MAX_GROSS_LEVERAGE
        assert manifest.execution_profile.max_leg_leverage == DEFAULT_MAX_LEG_LEVERAGE
        assert manifest.execution_profile.rounding_mode == "ROUND_FLOOR"
        assert manifest.catastrophe_stop == DEFAULT_CATASTROPHE_STOP_V4
        assert manifest.data_pins["panel_v2_sha256"] == PANEL_V2_SHA
        assert manifest.data_pins["dev_manifest_sha256"] == PANEL_V2_MANIFEST
        assert "exogenous_s2_manifest_sha256" in manifest.data_pins

        # Pure-stdlib + zero-IO + zero-dynamic-import AST hygiene on exported candidate.py.
        src = cand_path.read_text(encoding="utf-8")
        _assert_pure_stdlib_ast(src, allow_quant_core=True, label=str(cand_path))
        tree = ast.parse(src, filename=str(cand_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in _FORBIDDEN_IO_MODULES
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] not in _FORBIDDEN_IO_MODULES

    # Both Alpha IDs MUST fail closed on HOLD across all 3 entrypoints.
    assert {"SP2_ALPHA_SC4_R1B_3M", "SP2_ALPHA_SC4"} <= HOLD_PORTFOLIO_IDS
    for hold_id in ("SP2_ALPHA_SC4_R1B_3M", "SP2_ALPHA_SC4"):
        with pytest.raises(ValueError, match="HOLD"):
            export_portfolio_v2(hold_id, tmp_path / f"blocked_{hold_id}", quant_core_path=QUANT_CORE_SRC)
        with pytest.raises(StrategyContractError, match="STRATEGY_ON_HOLD"):
            build_preset_parameters(hold_id)
        with pytest.raises(ValueError, match="HOLD"):
            get_finalist_portfolio_params(hold_id)


# ---------------------------------------------------------------------------
# 2. Isolated `python -I -S -B` Multi-Window x 4-Tier J3 Parity + Restart Lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("window_name", ["FULL_SLICE", "EARLY", "MID", "RECENT"])
@pytest.mark.parametrize("strategy_id", FINALISTS)
def test_s_clean_4_isolated_multi_window_4tier_j3_parity_and_restart(
    dev_ctx: dict[str, Any],
    window_name: str,
    strategy_id: str,
) -> None:
    """Prove exact 0-diff J3 parity + crash/restart equivalence across 4 windows x 4 capital tiers."""
    panel_full = dev_ctx["panel_full"]
    s2_tables = dev_ctx["s2_tables"]
    out_dir, _ = dev_ctx["exports"][strategy_id]
    ws, we, warm = GOLDEN_WINDOWS[window_name]

    sub = panel_full.loc[(panel_full["decision_ms"] >= ws) & (panel_full["decision_ms"] < we)].reset_index(
        drop=True
    )
    assert int(sub["decision_ms"].max()) < ACTIVE_DEV_END_MS

    # Build immutable pure-Decimal ABI-V4 frames once per (window, strategy); run all 4 tiers
    # as completely independent cold-start executions inside one `python -I -S -B` process.
    _, base_frames = build_isolated_frames_from_panel(
        sub, s2_tables, warmup_bars=warm, equity_usdt=None
    )
    runs_payload = [
        {
            "run_id": str(cap),
            "equity_usdt": str(cap),
            "restart_at_indices": [12, 32],
            "verify_restart_equivalence": True,
        }
        for cap in CAPITAL_TIERS
    ]
    report = isolated_portfolio(
        out_dir,
        QUANT_CORE_SRC,
        {"frames": base_frames, "runs": runs_payload},
        timeout=180,
    )
    assert report["isolated"] is True

    for cap in CAPITAL_TIERS:
        run_rep = report["runs"][str(cap)]
        decisions = run_rep["decisions"]
        assert len(decisions) == 49
        assert len(run_rep["restart_checkpoints"]) == 2
        assert run_rep["restart_diff_count"] == 0, f"{window_name} {strategy_id} ${cap}: restart drift"

        # Reference Research weights: FULL_SLICE checks directly against the full 4.25yr trajectory!
        if window_name == "FULL_SLICE":
            c_ref, w_ref = dev_ctx["full_weights"][(strategy_id, cap)]
        else:
            r_params = get_finalist_portfolio_params(strategy_id, capital_usdt=float(cap))
            r_params["exogenous_root"] = str(dev_ctx["exog_p"])
            c_ref, w_ref, _, _ = compute_spack2_portfolio_weights(
                "SPACK2-PORTFOLIO", sub, r_params, capital_usdt=float(cap)
            )
        ms_to_idx = {int(t): i for i, t in enumerate(c_ref.decision_ms)}

        nz_bars = 0
        for dec in decisions:
            t_ms = int(dec["decision_ms"])
            assert t_ms < ACTIVE_DEV_END_MS
            r_idx = ms_to_idx[t_ms]
            gross = Decimal("0")
            active = False
            for sym in MAJORS_3:
                j = c_ref.sym_to_idx[sym]
                rw_f = float(w_ref[r_idx, j])
                rw = Decimal(repr(rw_f)) if rw_f != 0.0 else Decimal("0")
                pw = Decimal(dec["target_weights"][sym])
                assert pw == rw, f"0-diff breach {window_name} {strategy_id} ${cap} {t_ms} {sym}: {pw} != {rw}"
                assert abs(pw) <= DEFAULT_MAX_LEG_LEVERAGE
                gross += abs(pw)
                if pw != Decimal("0"):
                    active = True
            assert gross <= DEFAULT_MAX_GROSS_LEVERAGE
            if active:
                nz_bars += 1
        assert nz_bars == 49, f"expected active positions across {window_name} {strategy_id} ${cap}"

        # Lock deterministic golden decision-stream SHA-256 digest (weights + stops + timestamps).
        actual_sha = _hash_isolated_decisions(decisions)
        assert actual_sha == GOLDEN_ISOLATED_DECISION_SHAS[(window_name, strategy_id, cap)]


# ---------------------------------------------------------------------------
# 3. S2 Stale (>120h) and Missing-S2 Deterministic Degradation Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strategy_id", FINALISTS)
def test_s_clean_4_s2_stale_and_missing_degradation_parity(
    dev_ctx: dict[str, Any],
    strategy_id: str,
) -> None:
    """Verify exact 0-diff vs Research when S2 is missing or stale (>120h) during active risk-off."""
    panel_full = dev_ctx["panel_full"]
    s2_tables = dev_ctx["s2_tables"]
    out_dir, _ = dev_ctx["exports"][strategy_id]
    ws, we, warm = GOLDEN_WINDOWS["EARLY"]  # 100% live S2 risk-off active during eval
    sub = panel_full.loc[(panel_full["decision_ms"] >= ws) & (panel_full["decision_ms"] < we)].reset_index(
        drop=True
    )

    empty_s2 = {
        k: pd.DataFrame(
            {
                "event_ms": pd.Series([], dtype="int64"),
                "available_ms": pd.Series([], dtype="int64"),
                "value": pd.Series([], dtype="float64"),
            }
        )
        for k in REQUIRED_S2_SERIES_WAVE0
    }
    stale_cutoff_ms = ws - 150 * HOUR_MS  # strictly > 120h stale before every bar in window
    stale_s2 = {
        k: df.loc[df["available_ms"] <= stale_cutoff_ms].reset_index(drop=True)
        for k, df in s2_tables.items()
    }

    live_early_sha = GOLDEN_ISOLATED_DECISION_SHAS[("EARLY", strategy_id, 5000)]
    degraded_shas: dict[str, str] = {}

    for mode, research_s2, iso_s2 in (
        ("missing", empty_s2, None),
        ("stale_gt_120h", stale_s2, stale_s2),
    ):
        r_params = get_finalist_portfolio_params(strategy_id, capital_usdt=5000.0)
        r_params["exogenous_data"] = research_s2
        c_d, w_d, _, _ = compute_spack2_portfolio_weights(
            "SPACK2-PORTFOLIO", sub, r_params, capital_usdt=5000.0
        )
        ms_to_idx = {int(t): i for i, t in enumerate(c_d.decision_ms)}

        _, frames = build_isolated_frames_from_panel(
            sub, iso_s2, warmup_bars=warm, equity_usdt=Decimal("5000")
        )
        rep = isolated_portfolio(
            out_dir,
            QUANT_CORE_SRC,
            {
                "frames": frames,
                "restart_at_indices": [16, 36],
                "verify_restart_equivalence": True,
            },
        )
        assert rep["isolated"] is True
        assert rep["restart_diff_count"] == 0
        assert len(rep["restart_checkpoints"]) == 2

        for dec in rep["decisions"]:
            assert dec["diagnostics"]["s2_degraded"] is True
            assert dec["diagnostics"]["s2_riskoff"] is False
            assert Decimal(dec["gross_leverage"]) <= DEFAULT_MAX_GROSS_LEVERAGE
            r_idx = ms_to_idx[int(dec["decision_ms"])]
            for sym in MAJORS_3:
                j = c_d.sym_to_idx[sym]
                rw_f = float(w_d[r_idx, j])
                rw = Decimal(repr(rw_f)) if rw_f != 0.0 else Decimal("0")
                assert Decimal(dec["target_weights"][sym]) == rw, f"{mode} {strategy_id} {sym} drift"

        dsha = _hash_isolated_decisions(rep["decisions"])
        assert dsha == GOLDEN_S2_DEGRADED_SHAS[strategy_id]
        assert dsha != live_early_sha, "degraded S2 must diverge from active live S2 risk-off"
        degraded_shas[mode] = dsha

    assert degraded_shas["missing"] == degraded_shas["stale_gt_120h"]


# ---------------------------------------------------------------------------
# 4. Full 4.25-Year DEV Exact 5m Perp/Mark Catastrophe-SL & Liquidation Audit
# ---------------------------------------------------------------------------


def test_s_clean_4_full_4y_5m_catastrophe_sl_zero_triggers_and_liquidation_headroom(
    dev_ctx: dict[str, Any],
) -> None:
    """Audit CatastropheStopSpecV2 against exact 5m perp & mark highs/lows across full 4.25yr DEV."""
    tape_full = dev_ctx["tape_full"]
    perp_5m = tape_full["raw_5m_perp_by_symbol"]
    mark_5m = tape_full["raw_5m_mark_by_symbol"]

    # Check BOTH holding intervals:
    # - offset=0:   [t_ms, t_ms + 1h) immediate live execution interval
    # - offset=5m:  [t_ms + 5m, t_ms + 65m) exact L3 5m-latency fill-to-fill interval
    extrema_maps = {
        "perp_1h": _aggregate_5m_extrema_to_1h(perp_5m, offset_ms=0),
        "mark_1h": _aggregate_5m_extrema_to_1h(mark_5m, offset_ms=0),
        "perp_l3_5m_shift": _aggregate_5m_extrema_to_1h(perp_5m, offset_ms=300_000),
        "mark_l3_5m_shift": _aggregate_5m_extrema_to_1h(mark_5m, offset_ms=300_000),
    }

    # Precompute 168h rolling mean of 24h TR once (identical causal OHLC across strategies/tiers).
    c0, _ = dev_ctx["full_weights"][(FINALISTS[0], 5000)]
    t_len, n_sym = c0.close.shape
    ms_arr = c0.decision_ms
    eval_idxs = np.flatnonzero(ms_arr >= FULL_DEV_START_MS)

    atr_mat = np.full((t_len, n_sym), np.nan, dtype="float64")
    for j in range(n_sym):
        hi_s = pd.Series(c0.high[:, j])
        lo_s = pd.Series(c0.low[:, j])
        cl_s = pd.Series(c0.close[:, j])
        hi24 = hi_s.rolling(24, min_periods=12).max()
        lo24 = lo_s.rolling(24, min_periods=12).min()
        c24 = cl_s.shift(24)
        tr24 = np.maximum(hi24 - lo24, np.maximum((hi24 - c24).abs(), (lo24 - c24).abs()))
        atr168 = tr24.rolling(168, min_periods=24).mean()
        atr_mat[:, j] = np.where(np.isfinite(atr168), atr168, tr24)

    aligned_ext: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for lbl, amap in extrema_maps.items():
        hi_m = np.full((t_len, n_sym), np.nan, dtype="float64")
        lo_m = np.full((t_len, n_sym), np.nan, dtype="float64")
        for j, sym in enumerate(c0.symbols):
            hs, ls = amap[sym]
            hi_m[:, j] = hs.reindex(ms_arr).to_numpy(dtype="float64")
            lo_m[:, j] = ls.reindex(ms_arr).to_numpy(dtype="float64")
        aligned_ext[lbl] = (hi_m, lo_m)

    # Also verify theoretical worst-case leverage caps (1.85x default cap & 2.0x hard ceiling).
    for cap_lev in (DEFAULT_MAX_GROSS_LEVERAGE, HARD_MAX_GROSS_LEVERAGE):
        for sym in MAJORS_3:
            mmr_bin = float(BINANCE_USDM_FILTERS[sym].maint_margin_rate)
            for side in (1, -1):
                stop_px = DEFAULT_CATASTROPHE_STOP_V4.compute_stop_price(
                    side=side,
                    reference_px=Decimal("1000"),
                    atr_24h=Decimal("200"),  # pushes stop to max_distance_pct=0.35
                    leverage=cap_lev,
                )
                stop_dist = abs(1000.0 - float(stop_px)) / 1000.0
                assert stop_dist < _isolated_liq_distance(float(cap_lev), mmr_bin, side)
                assert stop_dist < _isolated_liq_distance(float(cap_lev), 0.05, side)

    global_worst_excursion = 0.0
    global_min_stop_headroom = 1e9

    for sid in FINALISTS:
        for cap in CAPITAL_TIERS:
            c, w_res = dev_ctx["full_weights"][(sid, cap)]
            # Zero-tolerance float64 & Decimal leverage bounds over full 4.25yr DEV span.
            assert float(np.max(np.sum(np.abs(w_res), axis=1))) <= float(DEFAULT_MAX_GROSS_LEVERAGE)
            assert float(np.max(np.abs(w_res))) <= float(DEFAULT_MAX_LEG_LEVERAGE)

            triggers = 0
            active_checks = 0
            worst_exc = 0.0
            min_stop_headroom = 1e9
            min_liq_gap_binance = 1e9
            min_liq_gap_5pct = 1e9
            max_stop_dist = 0.0

            for t in eval_idxs:
                row = w_res[t]
                gross = float(np.sum(np.abs(row)))
                if gross <= 0.0:
                    continue
                lev_f = max(1.0, gross)
                lev_d = Decimal(repr(gross)) if gross > 1.0 else Decimal("1")
                for j, sym in enumerate(c.symbols):
                    w = float(row[j])
                    if w == 0.0:
                        continue
                    px = float(c.close[t, j])
                    if not math.isfinite(px) or px <= 0.0:
                        continue
                    atr_v = float(atr_mat[t, j])
                    side = 1 if w > 0.0 else -1
                    stop_px = DEFAULT_CATASTROPHE_STOP_V4.compute_stop_price(
                        side=side,
                        reference_px=Decimal(repr(px)),
                        atr_24h=Decimal(repr(atr_v)) if (math.isfinite(atr_v) and atr_v > 0.0) else None,
                        leverage=lev_d,
                    )
                    stop_dist = abs(px - float(stop_px)) / px
                    max_stop_dist = max(max_stop_dist, stop_dist)

                    # Emergency stop MUST sit strictly inside isolated liquidation distance
                    # under both Binance USD-M MMR and conservative 5% scenario MMR.
                    mmr_bin = float(BINANCE_USDM_FILTERS[sym].maint_margin_rate)
                    liq_bin = _isolated_liq_distance(lev_f, mmr_bin, side)
                    liq_5pct = _isolated_liq_distance(lev_f, 0.05, side)
                    assert stop_dist < liq_bin, f"{sid} ${cap} {sym} stop >= Binance liq"
                    assert stop_dist < liq_5pct, f"{sid} ${cap} {sym} stop >= 5%-MMR liq"
                    min_liq_gap_binance = min(min_liq_gap_binance, liq_bin - stop_dist)
                    min_liq_gap_5pct = min(min_liq_gap_5pct, liq_5pct - stop_dist)

                    active_checks += 1
                    for hi_m, lo_m in aligned_ext.values():
                        if side == 1:
                            lo = float(lo_m[t, j])
                            if math.isfinite(lo):
                                exc = max(0.0, (px - lo) / px)
                                worst_exc = max(worst_exc, exc)
                                min_stop_headroom = min(min_stop_headroom, stop_dist - exc)
                                if Decimal(repr(lo)) <= stop_px:
                                    triggers += 1
                        else:
                            hi = float(hi_m[t, j])
                            if math.isfinite(hi):
                                exc = max(0.0, (hi - px) / px)
                                worst_exc = max(worst_exc, exc)
                                min_stop_headroom = min(min_stop_headroom, stop_dist - exc)
                                if Decimal(repr(hi)) >= stop_px:
                                    triggers += 1

            expected_checks = GOLDEN_FULL_4Y_WEIGHTS[(sid, cap)]["active_checks"]
            assert active_checks == expected_checks
            assert triggers == 0, f"{sid} ${cap} triggered catastrophe-SL {triggers} times on 5m DEV"
            assert max_stop_dist <= 0.35 + 1e-9
            assert min_stop_headroom >= 0.039
            if sid == "SP2_DEFENSIVE_RB5_R1B_3M":
                assert min_liq_gap_binance >= 0.52
                assert min_liq_gap_5pct >= 0.45
            else:
                assert min_liq_gap_binance >= 0.30
                assert min_liq_gap_5pct >= 0.24
            global_worst_excursion = max(global_worst_excursion, worst_exc)
            global_min_stop_headroom = min(global_min_stop_headroom, min_stop_headroom)

    # Lock exact worst observed 5m adverse excursion across the 4.25yr DEV archive (SOL 2022-12-29 +31.06%).
    assert 0.3100 <= global_worst_excursion <= 0.3110
    assert 0.0390 <= global_min_stop_headroom <= 0.0400


# ---------------------------------------------------------------------------
# 5. Golden Digest & Full 4.25-Year L3 Metric Invariant Lock
# ---------------------------------------------------------------------------


def test_s_clean_4_golden_full_4y_weight_digests_and_l3_metrics(dev_ctx: dict[str, Any]) -> None:
    """Lock full 4.25-year canonical weight SHA-256 digests, tier invariants, and L3 metrics."""
    # 1. Full 4.25-year canonical target-weight SHA-256 & exposure invariants across all 8 cells.
    for sid in FINALISTS:
        tier_shas: set[str] = set()
        for cap in CAPITAL_TIERS:
            c, w_res = dev_ctx["full_weights"][(sid, cap)]
            sha, active_bars, max_g, max_l = _hash_canonical_weight_matrix(
                c.decision_ms, c.symbols, w_res, eval_start_ms=FULL_DEV_START_MS
            )
            exp = GOLDEN_FULL_4Y_WEIGHTS[(sid, cap)]
            assert sha == exp["sha256"], f"weight trajectory drift for {sid} ${cap}: {sha}"
            assert active_bars == exp["active_bars"]
            assert max_g == exp["max_gross"]
            assert max_l == exp["max_leg"]
            assert max_g <= DEFAULT_MAX_GROSS_LEVERAGE
            assert max_l <= DEFAULT_MAX_LEG_LEVERAGE
            tier_shas.add(sha)
        # All 4 tiers produce distinct realistic lot/min-notional quantized trajectories.
        assert len(tier_shas) == 4

    # 2. Full 4.25-year exact l3_simulator.py replay ($5,000, 10bp, 1xF) golden metric lock.
    panel_full = dev_ctx["panel_full"]
    tape_full = dev_ctx["tape_full"]
    w_full = (FULL_DEV_START_MS, ACTIVE_DEV_END_MS)

    for sid in FINALISTS:
        r_params = get_finalist_portfolio_params(sid, capital_usdt=5000.0)
        r_params["exogenous_root"] = str(dev_ctx["exog_p"])
        pol = reference("SPACK2-PORTFOLIO", panel_full, w_full, 5000.0, r_params, symbols=MAJORS_3)
        results, _bridge, stats = replay(
            tape_full, pol, f"golden_l3_{sid}", 5000.0, arms="X", cost=10.0, funding=1.0
        )
        rx = results["X"]
        assert rx.replay_valid is True
        assert rx.positions_end.empty
        assert rx.violations.empty
        assert rx.rejections.empty
        assert rx.reconciliation.get("reconciled") is True

        hm = rx.hourly_mtm.copy()
        hm["bar_pct"] = hm["bar_pnl_usdt"].astype(float) / 5000.0
        daily, _ = utc_close_daily_returns(hm, ts_col="close_ms", bar_pct_col="bar_pct")
        arr = daily.to_numpy(dtype=float)
        sharpe = round(float(arr.mean() / arr.std(ddof=1) * math.sqrt(365.0)), 4)
        net_pct = round(float(rx.summary["net_pnl_usdt"]) / 5000.0 * 100.0, 2)
        peak_dd_pct = round(float(stats["X"]["max_peak_dd_pct"]) * 100.0, 2)

        exp_l3 = GOLDEN_L3_METRICS_5K[sid]
        assert len(rx.fills) == exp_l3["n_fills"]
        assert len(rx.episodes) == exp_l3["n_episodes"]
        assert abs(sharpe - exp_l3["sharpe"]) <= 1e-4
        assert abs(net_pct - exp_l3["net_pct"]) <= 0.01
        assert abs(peak_dd_pct - exp_l3["peak_dd_pct"]) <= 0.01
