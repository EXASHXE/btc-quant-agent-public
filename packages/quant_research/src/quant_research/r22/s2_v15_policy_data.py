"""Sealed DEV inputs. Join by clock and price before exposing any X0 payoff."""

import json
from hashlib import file_digest, sha256

import numpy as np

from .s2_h6_data import CLOCK, END, HOUR, INVENTORY, PURGE, ROOT, january
from .s2_h6_features import NAMES
from .s2_h6_paths import MENU
from .s2_mech_contracts import (
    DEFAULT_EVIDENCE_DIR,
    M1_FEATURE_NAMES,
    M2_FEATURE_NAMES,
    M3_FEATURE_NAMES,
    MECH_CONTRACT_VERSION,
)
from .s2_mech_features import load_feature_cache
from .s2_v15_policy_parity import inputs

VERSION = "R22-V15-SHARED-X0-v1"
SHARED = ROOT.parent / "PKG-R22-V15-SHARED-X0-20261216"
OUTPUT = ROOT.parent / "PKG-R22-V15-H6R2-20261216"
GROUPS = {"M1": M1_FEATURE_NAMES, "M2": M2_FEATURE_NAMES, "M3": M3_FEATURE_NAMES}
BREAK = "m1_breakout_dist_12_atr"  # Already signed by StreamingMechFeatureEngine.
COMP = "m1_prior_comp_score"
REJECT = "m2_signed_rejection_score"
DISLOC = "m3_basis_funding_composite_z"
INTERACTIONS = ("comp_break", "break_disloc", "high_signed")
FUSION = (*GROUPS, *INTERACTIONS)
ARMS = {
    "H5": (),
    "MECH": tuple(GROUPS),
    "FUSION": FUSION,
    **{"DROP_" + k: tuple(other for other in FUSION if other != k) for k in FUSION},
}


def manifest(folder=SHARED):
    meta = json.loads((folder / "manifest.json").read_text())
    if meta.get("status") != "READY" or meta.get("contract_version") != VERSION:
        raise ValueError("X0 not ready or wrong contract")
    return meta


def load_x0(folder, name, times, closes):
    meta = manifest(folder)
    record = meta["files"][name]
    expected = record["sha256"] if isinstance(record, dict) else record
    with (folder / name).open("rb") as fh:
        if file_digest(fh, "sha256").hexdigest() != expected:
            raise ValueError("X0 SHA-256 mismatch")
        fh.seek(0)
        with np.load(fh, allow_pickle=False) as archive:
            t = archive["time"]
            if (
                t.ndim != 1
                or not len(t)
                or t[-1] >= END
                or t[0] < january(2022)
                or not (np.diff(t) == CLOCK).all()
            ):
                raise ValueError("Invalid DEV grid")
            # A publisher may retain flagged terminal clocks beyond the H6 grid.
            n = np.searchsorted(t, END - PURGE)
            if n != len(times) or not np.array_equal(t[:n], times):
                raise ValueError("X0 timestamp mismatch")
            if not np.array_equal(archive["prior_close"][:n], closes[:n]):
                raise ValueError("X0 prior_close mismatch")
            if archive["actions"].tolist() != MENU:
                raise ValueError("X0 action mismatch")
            data = {}
            for dtype, keys in [
                ("int64", "time resolution_ms"),
                ("int32", "blocked_slots"),
                ("float64", "prior_close atr_4h base_net_r adverse_net_r base_gross_r"),
                ("bool", "valid mark_gap_flag feasible filled stopped unresolved_tail"),
            ]:
                for key in keys.split():
                    a = archive[key]
                    vector = key in ("time", "prior_close", "atr_4h", "valid", "mark_gap_flag")
                    if a.dtype != dtype or a.shape != ((len(t),) if vector else (len(t), 9)):
                        raise ValueError(f"Bad X0 schema: {key}")
                    data[key] = a[:n]
    ok = data["valid"] & ~data["unresolved_tail"].any(1)
    for key in ("base_net_r", "adverse_net_r"):
        r = data[key][ok]
        if not np.isfinite(r).all() or np.any(r[:, 0]) or np.any(r[~data["filled"][ok]]):
            raise ValueError("Invalid X0 return or nonfill")
    if np.any(data["blocked_slots"][ok] < 0):
        raise ValueError("Negative slot count")
    data["contract_ms"] = max(PURGE, int(meta.get("longest_contractual_resolution_ms", PURGE)))
    return data


def released(asset, hours):
    tape, feat = inputs(asset, hours * HOUR)
    t = feat["time"]
    if not np.array_equal(tape["time"][feat["i"]], t) or t[-1] >= END:
        raise ValueError("H6 clock mismatch")
    close = tape["close"][feat["i"] - 1]
    rows, meta = load_feature_cache(DEFAULT_EVIDENCE_DIR / "cache" / f"features_{asset}_4h.json.gz")
    if (
        meta["contract_version"] != MECH_CONTRACT_VERSION
        or meta["asset"] != asset
        or meta["cutoff_ms"] != END
        or meta["manifest_sha256"] != sha256(INVENTORY.read_bytes()).hexdigest()
    ):
        raise ValueError("MECH provenance mismatch")
    # Like H6 H5-A, take only the last completed UTC 4H bar on the shifted clock.
    clocks = np.array([r.decision_ms for r in rows])
    idx = np.searchsorted(clocks, t, side="right") - 1
    if np.any(idx < 0) or not np.array_equal(clocks[idx], t - hours * HOUR):
        raise ValueError("MECH clock mismatch")
    aligned = [rows[i] for i in idx]
    reference = tape["close"][np.searchsorted(tape["time"], clocks[idx]) - 1]
    if any(
        r.asset != asset
        or r.feature_available_ms is None
        or r.feature_available_ms > ts
        or float(r.perp_close) != price
        for r, ts, price in zip(aligned, t, reference, strict=True)
    ):
        raise ValueError("Unreleased MECH row or prior close mismatch")
    f = dict(zip(NAMES, feat["x"].T, strict=True))
    for names in GROUPS.values():
        for key in names:
            f[key] = np.array(
                [None if r.missing_flags[key] else r.features[key] for r in aligned], float
            )
    return t, close, f


def design(f, train, groups):
    threshold = float(np.nanmedian(f["sigma"][train]))
    columns = {k: f[k] for k in NAMES}
    for group in groups:
        for k in GROUPS.get(group, ()):
            columns[k] = f[k]
    if "high_signed" in groups:
        high = np.where(np.isfinite(f["sigma"]), 1.0 * (f["sigma"] > threshold), np.nan)
        columns["high"] = high
        for k in (BREAK, REJECT, DISLOC):
            if k in columns:
                columns["high_" + k] = high * f[k]
    if BREAK in columns and "comp_break" in groups:
        columns["comp_break"] = f[COMP] * f[BREAK]
    if BREAK in columns and DISLOC in columns and "break_disloc" in groups:
        columns["break_disloc"] = f[BREAK] * f[DISLOC]
    x = np.column_stack(list(columns.values()))
    return np.column_stack((x, ~np.isfinite(x))), threshold, list(columns)


def populations(f):
    gv = (np.abs(f["m1_breakout_dir_12"]) == 1) & (f["m1_prior_comp_active"] == 1)
    m3 = np.abs(f[DISLOC]) >= 1.5
    return {
        "GV_only": gv & ~m3,
        "M3_only": m3 & ~gv,
        "intersection": gv & m3,
        "complement": ~(gv | m3),
        "union": gv | m3,
    }
