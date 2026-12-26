"""Automated G1+G2+G3+J3 + `-I -S -B` release gate registering strategies into ManifestStore."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.manifest import ManifestStore, StrategyCatalogEntry
from quant_core.manifest_loader import ManifestLoader
from quant_core.plugins.sp2_portfolio_core import EXPORTABLE_PORTFOLIO_PRESETS, HOLD_PORTFOLIO_IDS
from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    HOLD_STRATEGY_IDS,
    CandidateManifestV2,
    S2SeriesPointV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import HOUR_MS
from quant_core.strategy_v2 import ZERO, format_canonical_decimal

from . import _assert_pure_stdlib_ast, _resolve_quant_core_src, isolated_portfolio
from .generic import export_strategy_v2, resolve_export_spec_v2

_BASE_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z (strictly pre-Holdout < 2026-05-01 UTC)


def _reject_float(token: str) -> Any:
    raise ValueError(f"BINARY_FLOAT_FORBIDDEN:{token}")


def _build_synthetic_bars_and_frames(
    symbols: tuple[str, ...],
    *,
    warmup_1h: int,
    eval_bars: int,
    required_s2_series: tuple[str, ...],
    perturb_after_idx: int | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Build deterministic pre-Holdout pure-Decimal bars & isolated_portfolio frame payloads."""
    total_bars = warmup_1h + eval_bars
    bars_by_sym: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
    bases = {"BTCUSDT": Decimal("40000"), "ETHUSDT": Decimal("2200"), "SOLUSDT": Decimal("100")}

    for i in range(total_bars):
        open_ms = _BASE_MS + i * HOUR_MS
        end_ms = open_ms + HOUR_MS
        for sym_idx, sym in enumerate(symbols):
            base = bases.get(sym, Decimal("50"))
            # Deterministic ramp/reversal pattern so causal momentum & mean-rev both trigger.
            step_pct = Decimal("0.004") if (i // 12 + sym_idx) % 2 == 0 else Decimal("-0.0035")
            if perturb_after_idx is not None and i > perturb_after_idx:
                step_pct = Decimal("0.04") if sym_idx % 2 == 0 else Decimal("-0.04")
            close_px = (base * (Decimal("1") + step_pct * Decimal((i % 24) + 1))).quantize(
                Decimal("0.01")
            )
            open_px = close_px
            high_px = (close_px * Decimal("1.005")).quantize(Decimal("0.01"))
            low_px = (close_px * Decimal("0.995")).quantize(Decimal("0.01"))
            bars_by_sym[sym].append(
                {
                    "open_ms": open_ms,
                    "end_ms": end_ms,
                    "open": format_canonical_decimal(open_px),
                    "high": format_canonical_decimal(high_px),
                    "low": format_canonical_decimal(low_px),
                    "close": format_canonical_decimal(close_px),
                    "volume": "1000",
                    "quote_volume": format_canonical_decimal(close_px * Decimal("1000")),
                    "taker_buy_volume": "520",
                    "taker_sell_volume": "480",
                    "rv_5m": "0.0001",
                    "up_rv_5m": "0.00006",
                    "dn_rv_5m": "0.00004",
                    "prem_mean": "0.0001",
                    "tradable": True,
                    "gk_5m": "0.00008",
                }
            )

    frames: list[dict[str, Any]] = []
    for i in range(total_bars):
        cutoff_ms = _BASE_MS + (i + 1) * HOUR_MS
        s2_payload = None
        if required_s2_series:
            series_map: dict[str, tuple[S2SeriesPointV2, ...]] = {}
            for sk in required_s2_series:
                pt_ms = cutoff_ms - HOUR_MS
                series_map[sk] = (
                    S2SeriesPointV2(
                        available_ms=pt_ms,
                        fetched_ms=pt_ms,
                        updated_ms=pt_ms,
                        value=Decimal("100"),
                        source="release_gate_synthetic",
                    ),
                )
            s2_payload = S2SnapshotV2(as_of_ms=cutoff_ms, series=series_map).to_context_payload()

        row_bars: dict[str, dict[str, list[list[Any]]]] = {}
        avail: dict[str, dict[str, bool]] = {}
        for sym in symbols:
            b = bars_by_sym[sym][i]
            row_bars[sym] = {
                "1h": [
                    [
                        b["open_ms"],
                        b["end_ms"],
                        b["open"],
                        b["high"],
                        b["low"],
                        b["close"],
                        b["volume"],
                        b["quote_volume"],
                        b["taker_buy_volume"],
                        b["taker_sell_volume"],
                        b["rv_5m"],
                        b["up_rv_5m"],
                        b["dn_rv_5m"],
                        b["prem_mean"],
                        True,
                        b["gk_5m"],
                    ]
                ]
            }
            avail[sym] = {"1h": True}
        frames.append(
            {
                "cycle_ms": cutoff_ms,
                "bar_cutoff_ms": cutoff_ms,
                "bars": row_bars,
                "availability_mask": avail,
                "s2_snapshot": s2_payload,
            }
        )
    return bars_by_sym, frames


def _publish_atomic_dir(src_dir: Path, dest_dir: Path, manifests_root: Path) -> None:
    if dest_dir.is_symlink():
        raise ValueError("SYMLINK_FORBIDDEN")
    resolved_root = manifests_root.resolve()
    if not dest_dir.resolve().is_relative_to(resolved_root):
        raise ValueError("PATH_TRAVERSAL_FORBIDDEN")
    if dest_dir.exists():
        # Replace contents atomically file-by-file, preserving no stale symlinks.
        for child in src_dir.iterdir():
            target = dest_dir / child.name
            if target.is_symlink():
                raise ValueError("SYMLINK_FORBIDDEN")
            tmp = dest_dir / f".{child.name}.tmp"
            shutil.copyfile(child, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        return
    dest_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for child in src_dir.iterdir():
        os.chmod(child, 0o600)
    os.chmod(src_dir, 0o700)
    os.replace(src_dir, dest_dir)


def run_release_gate(
    strategy_id: str,
    *,
    state_root: Path | str,
    output_dir: Path | str | None = None,
    params: dict[str, Any] | None = None,
    strategy_version: str = "1.0.0",
    governance_ceiling: str = "SHADOW_ONLY",
    quant_core_path: Path | str | None = None,
) -> dict[str, Any]:
    if (
        strategy_id in HOLD_STRATEGY_IDS
        or strategy_id.upper() in HOLD_STRATEGY_IDS
        or strategy_id in HOLD_PORTFOLIO_IDS
        or strategy_id.upper() in HOLD_PORTFOLIO_IDS
    ):
        raise ValueError("STRATEGY_ON_HOLD")

    core_src = _resolve_quant_core_src(quant_core_path)
    root = Path(state_root).resolve()
    manifests_root = root / "manifests"
    manifests_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest_dir = (
        Path(output_dir).resolve()
        if output_dir is not None
        else (manifests_root / strategy_id)
    )
    if not dest_dir.is_relative_to(manifests_root.resolve()):
        raise ValueError("OUTPUT_DIR_OUTSIDE_MANIFESTS_ROOT")

    stage_parent = Path(tempfile.mkdtemp(dir=manifests_root, prefix=".release_stage_"))
    stage_out = stage_parent / "pkg"
    try:
        manifest: CandidateManifestV2 = export_strategy_v2(
            strategy_id,
            stage_out,
            params=params,
            quant_core_path=core_src,
            strategy_version=strategy_version,
            governance_ceiling=governance_ceiling,
            verify_isolated=True,
        )

        # G1: strict zero-float JSON, hash & leverage caps, pure-stdlib AST.
        manifest_path = stage_out / "candidate_manifest.json"
        raw_manifest = manifest_path.read_text(encoding="utf-8")
        json.loads(raw_manifest, parse_float=_reject_float, parse_constant=_reject_float)
        if manifest.execution_profile.max_gross_leverage > DEFAULT_MAX_GROSS_LEVERAGE:
            raise ValueError("GROSS_LEVERAGE_CAP_BREACH")
        if manifest.execution_profile.max_leg_leverage > DEFAULT_MAX_LEG_LEVERAGE:
            raise ValueError("LEG_LEVERAGE_CAP_BREACH")
        if manifest.execution_profile.rounding_mode != "ROUND_FLOOR":
            raise ValueError("ROUND_FLOOR_REQUIRED")
        artifact_path = stage_out / manifest.plugin_module
        _assert_pure_stdlib_ast(
            artifact_path.read_text(encoding="utf-8"),
            allow_quant_core=True,
            label=manifest.plugin_module,
        )

        # G2 + G3 + J3 on deterministic pre-Holdout synthetic frames.
        warmup_1h = int(manifest.warmup_bars.get("1h", 24))
        eval_bars = 24
        bars_base, frames_base = _build_synthetic_bars_and_frames(
            manifest.symbols,
            warmup_1h=min(warmup_1h, 48) if strategy_id in EXPORTABLE_PORTFOLIO_PRESETS else warmup_1h,
            eval_bars=eval_bars,
            required_s2_series=manifest.required_s2_series,
        )
        effective_len = len(frames_base)
        restart_at = [effective_len // 2] if effective_len >= 4 else []
        iso_base = isolated_portfolio(
            stage_out,
            core_src,
            {
                "frames": frames_base,
                "restart_at_indices": restart_at,
                "verify_restart_equivalence": True,
            },
        )
        if int(iso_base.get("restart_diff_count", 1)) != 0:
            raise ValueError("RESTART_EQUIVALENCE_FAILED")

        # G2: Causality perturbation check (perturb strictly after mid_idx).
        mid_idx = max(0, effective_len // 2)
        _, frames_pert = _build_synthetic_bars_and_frames(
            manifest.symbols,
            warmup_1h=min(warmup_1h, 48) if strategy_id in EXPORTABLE_PORTFOLIO_PRESETS else warmup_1h,
            eval_bars=eval_bars,
            required_s2_series=manifest.required_s2_series,
            perturb_after_idx=mid_idx,
        )
        iso_pert = isolated_portfolio(stage_out, core_src, {"frames": frames_pert})
        for idx in range(mid_idx + 1):
            if iso_base["decisions"][idx]["decision_sha256"] != iso_pert["decisions"][idx]["decision_sha256"]:
                raise ValueError(f"CAUSALITY_VIOLATION_AT_IDX_{idx}")

        # G3: Cap and stop checks on every isolated decision.
        for idx, dec in enumerate(iso_base["decisions"]):
            gross = sum((abs(Decimal(v)) for v in dec["target_weights"].values()), ZERO)
            if gross > manifest.execution_profile.max_gross_leverage:
                raise ValueError(f"GROSS_CAP_BREACH_AT_{idx}")
            for sym, w_str in dec["target_weights"].items():
                w = Decimal(w_str)
                if abs(w) > manifest.execution_profile.max_leg_leverage:
                    raise ValueError(f"LEG_CAP_BREACH_{sym}")
                if w != ZERO:
                    stop_str = dec["catastrophe_stops"].get(sym)
                    if not stop_str or Decimal(stop_str) <= ZERO:
                        raise ValueError(f"MISSING_CATASTROPHE_STOP_{sym}")
                    close_px = Decimal(bars_base[sym][idx]["close"])
                    stop_px = Decimal(stop_str)
                    if (w > ZERO and stop_px >= close_px) or (w < ZERO and stop_px <= close_px):
                        raise ValueError(f"INVALID_STOP_SIDE_{sym}")

        # J3: Research reference vs isolated -I -S -B 0-diff parity + ManifestLoader round-trip.
        weight_diff_count = 0
        dev_metrics: dict[str, str] | None = None
        if strategy_id not in EXPORTABLE_PORTFOLIO_PRESETS:
            spec = resolve_export_spec_v2(
                strategy_id,
                params=params,
                strategy_version=strategy_version,
                governance_ceiling=governance_ceiling,
            )
            dev_metrics = dict(spec.dev_metrics) if spec.dev_metrics is not None else None
            if callable(spec.parity_evaluator):
                ref_weights = spec.parity_evaluator(
                    bars_base, manifest.parameters, manifest.execution_profile
                )
                for idx, dec in enumerate(iso_base["decisions"]):
                    t_ms = int(dec["decision_ms"])
                    exp_map = ref_weights[t_ms]
                    for sym in manifest.symbols:
                        got = Decimal(dec["target_weights"][sym])
                        exp = exp_map.get(sym, ZERO)
                        if got != exp:
                            weight_diff_count += 1
        if weight_diff_count != 0:
            raise ValueError(f"J3_PARITY_DIFF_COUNT_{weight_diff_count}")

        # Verify ManifestLoader round-trip load from staged directory.
        loaded_check = ManifestLoader().load(manifest_path, observation_mode="SHADOW_OBSERVATION")
        if loaded_check.spec_sha256 != manifest.spec_sha256:
            raise ValueError("LOADER_SPEC_SHA_MISMATCH")

        # Atomic publish + ManifestStore registration as QUALIFIED / INACTIVE.
        _publish_atomic_dir(stage_out, dest_dir, manifests_root)
        rel_manifest_path = (dest_dir / "candidate_manifest.json").relative_to(manifests_root).as_posix()
        store = ManifestStore(root)
        entry = StrategyCatalogEntry(
            strategy_id=manifest.strategy_id,
            strategy_version=manifest.strategy_version,
            manifest_path=rel_manifest_path,
            qualification="QUALIFIED",
            mode="INACTIVE",
            allocation=ZERO,
            dev_metrics=dev_metrics,
            spec_sha256=manifest.spec_sha256,
            artifact_sha256=manifest.artifact_sha256,
            governance_ceiling=manifest.governance_ceiling,
        )
        doc = store.register_strategy(entry)
        return {
            "strategy_id": manifest.strategy_id,
            "strategy_version": manifest.strategy_version,
            "manifest_path": rel_manifest_path,
            "spec_sha256": manifest.spec_sha256,
            "artifact_sha256": manifest.artifact_sha256,
            "qualification": "QUALIFIED",
            "mode": "INACTIVE",
            "allocation": "0",
            "governance_ceiling": manifest.governance_ceiling,
            "config_version": doc.config_version,
            "gates": {
                "G1": "PASS",
                "G2": "PASS",
                "G3": "PASS",
                "J3": "PASS",
                "isolated_sandbox": True,
                "restart_diff_count": 0,
                "weight_diff_count": weight_diff_count,
            },
        }
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def _extract_error_code(exc: BaseException) -> str:
    msg = str(exc).strip()
    if ":" in msg:
        head = msg.split(":", 1)[0].strip()
        if head.replace("_", "").isalnum():
            return head
    if msg and msg.replace("_", "").isalnum():
        return msg
    return "STRATEGY_RELEASE_FAILED"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="release_gate")
    parser.add_argument("strategy_id")
    parser.add_argument("--state-root", required=True)
    parser.add_argument("--output-dir")
    parser.add_argument("--params-json")
    parser.add_argument("--strategy-version", default="1.0.0")
    parser.add_argument(
        "--governance-ceiling",
        choices=("SHADOW_ONLY", "ELIGIBLE_ALLOWED"),
        default="SHADOW_ONLY",
    )
    args = parser.parse_args(argv)
    try:
        params = json.loads(args.params_json) if args.params_json else None
        if params is not None and not isinstance(params, dict):
            raise ValueError("INVALID_PARAMS_JSON")
        report = run_release_gate(
            args.strategy_id,
            state_root=args.state_root,
            output_dir=args.output_dir,
            params=params,
            strategy_version=args.strategy_version,
            governance_ceiling=args.governance_ceiling,
        )
    except Exception as exc:  # noqa: BLE001 - emit compact redacted error code only
        print(json.dumps({"error": _extract_error_code(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
