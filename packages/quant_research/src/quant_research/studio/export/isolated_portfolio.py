"""Run with `python -I -S -B`. Only pure stdlib, quant_core ABI-V4, and exported artifact enter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

_FORBIDDEN_MODULES = frozenset({"numpy", "pandas", "pyarrow", "quant_research"})


def _reject_json_float(token: str) -> Any:
    raise ValueError(f"Binary JSON float literal forbidden at ABI-V4 boundary: {token!r}")


def _dec_strict(raw: Any, label: str) -> Decimal:
    if type(raw) is not str:
        raise ValueError(f"Expected canonical decimal string for {label}, got {type(raw).__name__}")
    val = Decimal(raw)
    if not val.is_finite():
        raise ValueError(f"Non-finite decimal for {label}: {raw!r}")
    return val


def _dec_or_none(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    return _dec_strict(raw, "optional_decimal")


def _exact_int(raw: Any, label: str) -> int:
    if type(raw) is not int:
        raise ValueError(f"Expected exact int for {label}, got {type(raw).__name__}")
    return raw


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _unfreeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze(v) for v in value]
    return value


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: isolated_portfolio.py <manifest_path> <quant_core_src_path>")
    manifest_path = Path(sys.argv[1]).resolve()
    core_path = Path(sys.argv[2]).resolve()

    sys.path.insert(0, str(core_path))

    from quant_core import portfolio_v2 as p_abi
    from quant_core import strategy_v2 as s_abi

    if not Path(p_abi.__file__).resolve().is_relative_to(core_path):
        raise RuntimeError(f"unexpected quant_core location: {p_abi.__file__}")

    raw_manifest = manifest_path.read_text(encoding="utf-8")
    # Strict zero-float & zero-NaN/Infinity JSON check on candidate_manifest.json itself.
    json.loads(raw_manifest, parse_float=_reject_json_float, parse_constant=_reject_json_float)
    manifest = p_abi.CandidateManifestV2.from_json(raw_manifest)

    artifact_name = manifest.plugin_module
    if Path(artifact_name).name != artifact_name or ".." in artifact_name:
        raise RuntimeError(f"unsafe plugin_module path: {artifact_name!r}")
    artifact_path = (manifest_path.parent / artifact_name).resolve()
    if artifact_path.parent != manifest_path.parent or not artifact_path.is_file():
        raise RuntimeError(f"missing or escaping plugin artifact: {artifact_path}")
    actual_sha = _file_sha256(artifact_path)
    if actual_sha != manifest.artifact_sha256:
        raise RuntimeError(
            f"artifact_sha256 mismatch: expected={manifest.artifact_sha256} actual={actual_sha}"
        )

    spec = importlib.util.spec_from_file_location("exported_portfolio_candidate", artifact_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load plugin module from {artifact_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    plugin_cls = getattr(module, manifest.plugin_class)
    plugin = plugin_cls(manifest)
    if not isinstance(plugin, p_abi.PortfolioPluginV2):
        raise TypeError("exported plugin does not satisfy PortfolioPluginV2 protocol")
    if plugin.manifest_v2 != manifest:
        raise RuntimeError("plugin.manifest_v2 mismatch")

    state = plugin.initial_state(0)
    if state.symbol != p_abi.PORTFOLIO_STATE_SYMBOL:
        raise RuntimeError(f"expected symbol={p_abi.PORTFOLIO_STATE_SYMBOL!r}, got {state.symbol!r}")

    stdin_text = sys.stdin.read().strip()
    payload = (
        json.loads(stdin_text, parse_float=_reject_json_float, parse_constant=_reject_json_float)
        if stdin_text
        else {"frames": [], "restart_at_indices": []}
    )
    frames = payload.get("frames", [])

    # Parse immutable CrossAssetFrameV2 objects once so optional multi-run batches
    # (e.g. 4 independent cold-start capital tiers) reuse identical read-only market frames.
    parsed_frames: list[tuple[Any, Decimal | None, dict[str, Decimal] | None, dict[str, dict[str, Decimal]] | None]] = []
    for row in frames:
        cycle_ms = _exact_int(row["cycle_ms"], "cycle_ms")
        cutoff_ms = _exact_int(row.get("bar_cutoff_ms", cycle_ms), "bar_cutoff_ms")
        bars_in: dict[str, dict[str, tuple[Any, ...]]] = {}
        for sym, fmap in row["bars"].items():
            sym_frames: dict[str, tuple[Any, ...]] = {}
            for fname, seq in fmap.items():
                if fname == "1h":
                    parsed_1h = []
                    for b in seq:
                        # [open_ms, end_ms, o, h, l, c, vol, qv, tbv, tsv, rv, up_rv, dn_rv, prem, tradable, gk]
                        gk_dec = _dec_or_none(b[15]) if len(b) > 15 else None
                        src: dict[str, Any] = {"finality": "COMPLETE"}
                        if gk_dec is not None:
                            src["gk_5m"] = gk_dec
                        parsed_1h.append(
                            p_abi.HourlyFeatureBarV2(
                                open_ms=int(b[0]),
                                end_ms=int(b[1]),
                                open=Decimal(b[2]),
                                high=Decimal(b[3]),
                                low=Decimal(b[4]),
                                close=Decimal(b[5]),
                                volume=Decimal(b[6]),
                                quote_volume=Decimal(b[7]),
                                taker_buy_volume=Decimal(b[8]),
                                taker_sell_volume=_dec_or_none(b[9]),
                                rv_5m=_dec_or_none(b[10]),
                                up_rv_5m=_dec_or_none(b[11]),
                                dn_rv_5m=_dec_or_none(b[12]),
                                prem_mean=_dec_or_none(b[13]),
                                tradable=bool(b[14]),
                                source=src,
                            )
                        )
                    sym_frames["1h"] = tuple(parsed_1h)
                elif fname == "5m":
                    sym_frames["5m"] = tuple(
                        s_abi.BarV2(
                            open_ms=int(b[0]),
                            end_ms=int(b[1]),
                            open=Decimal(b[2]),
                            high=Decimal(b[3]),
                            low=Decimal(b[4]),
                            close=Decimal(b[5]),
                            volume=Decimal(b[6]),
                        )
                        for b in seq
                    )
            bars_in[sym] = sym_frames

        context: dict[str, Any] = {}
        if row.get("s2_snapshot") is not None:
            context[p_abi.EXOGENOUS_S2_CONTEXT_KEY] = row["s2_snapshot"]

        avail_mask = row.get("availability_mask") or {}
        frame = s_abi.CrossAssetFrameV2(
            generation_id=row.get("generation_id", "0" * 64),
            cycle_ms=cycle_ms,
            bar_cutoff_ms=cutoff_ms,
            symbols=tuple(manifest.symbols),
            evidence_lane="DEV",
            source_origin="isolated_portfolio_v2",
            source_publication_sha256=row.get("source_publication_sha256", "0" * 64),
            bars=bars_in,
            availability_mask=avail_mask,
            context=context,
        )

        eq_raw = row.get("equity_usdt")
        eq_dec = _dec_strict(eq_raw, "equity_usdt") if eq_raw is not None else None

        pos_raw = row.get("positions")
        if pos_raw is not None:
            if not isinstance(pos_raw, Mapping):
                raise ValueError("positions must be a mapping")
            pos_dec: dict[str, Decimal] | None = {
                str(k): _dec_strict(v, f"positions[{k}]") for k, v in pos_raw.items()
            }
        else:
            pos_dec = None

        fs_raw = row.get("filter_specs")
        if fs_raw is not None:
            if not isinstance(fs_raw, Mapping):
                raise ValueError("filter_specs must be a mapping")
            fs_dec: dict[str, dict[str, Decimal]] | None = {}
            for sym, fdict in fs_raw.items():
                if not isinstance(fdict, Mapping):
                    raise ValueError(f"filter_specs[{sym}] must be a mapping")  # noqa: TRY004
                fs_dec[str(sym)] = {
                    str(fk): _dec_strict(fv, f"filter_specs[{sym}][{fk}]")
                    for fk, fv in fdict.items()
                }
        else:
            fs_dec = None
        parsed_frames.append((frame, eq_dec, pos_dec, fs_dec))

    def _run_sequence(
        *,
        equity_override: Decimal | None,
        restart_at: set[int],
        verify_restart: bool,
    ) -> dict[str, Any]:
        run_plugin = plugin_cls(manifest)
        run_state = run_plugin.initial_state(0)
        if run_state.symbol != p_abi.PORTFOLIO_STATE_SYMBOL:
            raise RuntimeError(
                f"expected symbol={p_abi.PORTFOLIO_STATE_SYMBOL!r}, got {run_state.symbol!r}"
            )
        state_cont: Any = run_state
        restart_forked = False
        restart_diff_count = 0
        decisions_out: list[dict[str, Any]] = []
        restart_checkpoints: list[dict[str, Any]] = []

        for idx, (frame, frame_eq, pos_dec, fs_dec) in enumerate(parsed_frames):
            eff_eq = equity_override if equity_override is not None else frame_eq
            dec = run_plugin.evaluate_portfolio_v2(
                frame,
                state=run_state,
                positions=pos_dec,
                equity_usdt=eff_eq,
                filter_specs=fs_dec,
            )
            assert dec.next_state is not None
            run_state = dec.next_state

            if verify_restart:
                if restart_forked:
                    dec_cont = run_plugin.evaluate_portfolio_v2(
                        frame,
                        state=state_cont,
                        positions=pos_dec,
                        equity_usdt=eff_eq,
                        filter_specs=fs_dec,
                    )
                    assert dec_cont.next_state is not None
                    state_cont = dec_cont.next_state
                    if (
                        dec.decision_sha256 != dec_cont.decision_sha256
                        or run_state.state_sha256 != state_cont.state_sha256
                        or dec.target_weights != dec_cont.target_weights
                        or dec.catastrophe_stops != dec_cont.catastrophe_stops
                    ):
                        restart_diff_count += 1
                else:
                    state_cont = run_state

            if idx in restart_at:
                st_json = run_state.to_json()
                json.loads(
                    st_json, parse_float=_reject_json_float, parse_constant=_reject_json_float
                )
                restored = s_abi.StrategyStateV2.from_json(
                    st_json, expected_sha256=run_state.state_sha256
                )
                if restored.state_sha256 != run_state.state_sha256:
                    raise RuntimeError("StrategyStateV2 restart sha256 mismatch")
                run_state = restored
                if verify_restart:
                    restart_forked = True
                restart_checkpoints.append(
                    {
                        "index": idx,
                        "decision_ms": dec.decision_ms,
                        "state_sha256": run_state.state_sha256,
                    }
                )

            decisions_out.append(
                {
                    "decision_ms": dec.decision_ms,
                    "target_weights": {
                        s: s_abi.format_canonical_decimal(w)
                        for s, w in sorted(dec.target_weights.items())
                    },
                    "catastrophe_stops": {
                        s: s_abi.format_canonical_decimal(p)
                        for s, p in sorted(dec.catastrophe_stops.items())
                    },
                    "gross_leverage": s_abi.format_canonical_decimal(dec.gross_leverage),
                    "decision_sha256": dec.decision_sha256,
                    "state_sha256": run_state.state_sha256,
                    "diagnostics": _unfreeze(dec.diagnostics),
                }
            )
        return {
            "decisions_count": len(decisions_out),
            "restart_checkpoints": restart_checkpoints,
            "restart_diff_count": restart_diff_count,
            "decisions": decisions_out,
        }

    runs_spec = payload.get("runs")
    if runs_spec is not None:
        if not isinstance(runs_spec, list) or not runs_spec:
            raise ValueError("runs must be a non-empty list when provided")
        runs_out: dict[str, Any] = {}
        for rspec in runs_spec:
            if not isinstance(rspec, Mapping):
                raise ValueError("each runs entry must be a mapping")  # noqa: TRY004
            rid = str(rspec["run_id"])
            eq_ov = _dec_strict(rspec["equity_usdt"], f"runs[{rid}].equity_usdt") if rspec.get("equity_usdt") is not None else None
            r_at = {_exact_int(i, f"runs[{rid}].restart_at_indices") for i in rspec.get("restart_at_indices", [])}
            r_ver = bool(rspec.get("verify_restart_equivalence", False))
            runs_out[rid] = _run_sequence(
                equity_override=eq_ov,
                restart_at=r_at,
                verify_restart=r_ver,
            )
        body: dict[str, Any] = {"runs": runs_out}
    else:
        restart_at = {
            _exact_int(i, "restart_at_indices") for i in payload.get("restart_at_indices", [])
        }
        verify_restart = bool(payload.get("verify_restart_equivalence", False))
        body = _run_sequence(
            equity_override=None,
            restart_at=restart_at,
            verify_restart=verify_restart,
        )

    leaked = sorted(_FORBIDDEN_MODULES & set(sys.modules))
    if leaked:
        raise RuntimeError(f"forbidden non-stdlib/research modules imported: {leaked}")

    print(
        json.dumps(
            {
                "isolated": True,
                "strategy_id": manifest.strategy_id,
                "strategy_version": manifest.strategy_version,
                "spec_sha256": manifest.spec_sha256,
                "artifact_sha256": manifest.artifact_sha256,
                "symbols": list(manifest.symbols),
                "warmup_bars": dict(manifest.warmup_bars),
                "required_s2_series": list(manifest.required_s2_series),
                **body,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
