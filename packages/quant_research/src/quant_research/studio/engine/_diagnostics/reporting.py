"""Fee/netting comparison and jobs payload summarization helpers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .validation import (
    _MATCHED_NETTING_CONTEXT_FIELDS,
    _MATCHED_NETTING_REQUIRED_FIELDS,
    _require_exact_bool,
    _require_exact_int,
    _require_finite_float,
)


def _compare_matched_context_field(
    field: str,
    pf_val: Any,
    un_val: Any,
) -> None:
    if field in ("capital", "cost_bps", "fee_bps", "fund_mult"):
        v1 = _require_finite_float(pf_val, f"portfolio_metrics.{field}", minimum=0.0)
        v2 = _require_finite_float(un_val, f"matched_unnetted_metrics.{field}", minimum=0.0)
        if v1 != v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "capped":
        v1 = _require_exact_bool(pf_val, f"portfolio_metrics.{field}")
        v2 = _require_exact_bool(un_val, f"matched_unnetted_metrics.{field}")
        if v1 is not v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "lag_minutes":
        v1 = _require_exact_int(pf_val, f"portfolio_metrics.{field}", minimum=0)
        v2 = _require_exact_int(un_val, f"matched_unnetted_metrics.{field}", minimum=0)
        if v1 != v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "symbols":
        if isinstance(pf_val, (str, bytes)) or isinstance(un_val, (str, bytes)) or not isinstance(
            pf_val, Sequence
        ) or not isinstance(un_val, Sequence):
            raise ValueError(
                f"matched_unnetted_metrics {field} must be sequences: portfolio={pf_val!r} unnetted={un_val!r}"
            )
        if tuple(pf_val) != tuple(un_val):
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif type(pf_val) is not type(un_val) or pf_val != un_val:
        raise ValueError(
            f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
        )


def compare_fees_and_netting(
    portfolio_metrics: Mapping[str, Any],
    standalone_sleeves: Sequence[Mapping[str, Any]],
    *,
    matched_unnetted_metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate standalone-sum fee comparisons from matched-size unnetted netting savings."""
    pf_fills = _require_exact_int(portfolio_metrics["n_fills"], "portfolio_metrics.n_fills", minimum=0)
    pf_fees = _require_finite_float(
        portfolio_metrics["fees_usdt"], "portfolio_metrics.fees_usdt", minimum=0.0
    )
    sum_fills = sum(
        _require_exact_int(s["n_fills"], f"standalone_sleeves[{idx}].n_fills", minimum=0)
        for idx, s in enumerate(standalone_sleeves)
    )
    sum_fees = sum(
        _require_finite_float(s["fees_usdt"], f"standalone_sleeves[{idx}].fees_usdt", minimum=0.0)
        for idx, s in enumerate(standalone_sleeves)
    )
    standalone = {
        "comparison_type": "standalone_sum_unmatched",
        "note": "Includes sizing, allocation, and latching effects; not pure netting savings.",
        "n_sleeves": len(standalone_sleeves),
        "standalone_sum_fills": sum_fills,
        "standalone_sum_fees_usdt": round(sum_fees, 2),
        "portfolio_fills": pf_fills,
        "portfolio_fees_usdt": round(pf_fees, 2),
        "fill_reduction_pct": round((1.0 - pf_fills / sum_fills) * 100.0, 2) if sum_fills > 0 else None,
        "fee_reduction_pct": round((1.0 - pf_fees / sum_fees) * 100.0, 2) if sum_fees > 0.0 else None,
    }
    matched: dict[str, Any] | None = None
    if matched_unnetted_metrics is not None:
        un_fills = _require_exact_int(
            matched_unnetted_metrics["n_fills"], "matched_unnetted_metrics.n_fills", minimum=0
        )
        un_fees = _require_finite_float(
            matched_unnetted_metrics["fees_usdt"], "matched_unnetted_metrics.fees_usdt", minimum=0.0
        )
        for req_field in _MATCHED_NETTING_REQUIRED_FIELDS:
            if (
                req_field not in portfolio_metrics
                or req_field not in matched_unnetted_metrics
                or portfolio_metrics[req_field] is None
                or matched_unnetted_metrics[req_field] is None
            ):
                raise ValueError(
                    f"matched_unnetted_metrics requires non-null {req_field!r} on both sides"
                )
        for field in _MATCHED_NETTING_CONTEXT_FIELDS:
            in_pf = field in portfolio_metrics and portfolio_metrics[field] is not None
            in_un = field in matched_unnetted_metrics and matched_unnetted_metrics[field] is not None
            if in_pf != in_un:
                raise ValueError(
                    f"matched_unnetted_metrics {field} binding missing on one side"
                )
            if in_pf:
                _compare_matched_context_field(
                    field, portfolio_metrics[field], matched_unnetted_metrics[field]
                )
        matched = {
            "comparison_type": "matched_size_unnetted",
            "unnetted_fills": un_fills,
            "unnetted_fees_usdt": round(un_fees, 2),
            "portfolio_fills": pf_fills,
            "portfolio_fees_usdt": round(pf_fees, 2),
            "fill_savings": un_fills - pf_fills,
            "fill_savings_pct": round((1.0 - pf_fills / un_fills) * 100.0, 2) if un_fills > 0 else None,
            "fee_savings_usdt": round(un_fees - pf_fees, 2),
            "fee_savings_pct": round((1.0 - pf_fees / un_fees) * 100.0, 2) if un_fees > 0.0 else None,
        }
    return {
        "standalone_sum_comparison": standalone,
        "matched_unnetted_netting": matched,
        "pure_netting_available": matched is not None,
    }


def summarize_jobs_payload(
    jobs: Sequence[Mapping[str, Any]],
    *,
    exposure_limit: float | None = None,
) -> dict[str, Any]:
    """Compute counts, guard causes, peak exposure, first breach, and max breach directly from jobs."""
    lim = (
        _require_finite_float(exposure_limit, "exposure_limit", minimum=0.0)
        if exposure_limit is not None
        else None
    )
    valid_jobs = 0
    invalid_jobs = 0
    error_jobs = 0
    total_rejections = 0
    total_violations = 0
    total_breach_bars = 0
    guard_triggers: Counter[str] = Counter()
    missing_marks_only_jobs: list[str] = []

    peak_exposure: dict[str, Any] | None = None
    first_breach: dict[str, Any] | None = None
    max_breach: dict[str, Any] | None = None

    for job in jobs:
        jid = str(job.get("job_id", ""))
        if job.get("error"):
            error_jobs += 1
            continue
        m = job.get("metrics") or {}
        if m.get("valid"):
            valid_jobs += 1
        else:
            invalid_jobs += 1
        total_rejections += _require_exact_int(m.get("n_rejections", 0), f"{jid}.n_rejections", minimum=0)
        total_violations += _require_exact_int(m.get("n_violations", 0), f"{jid}.n_violations", minimum=0)
        total_breach_bars += _require_exact_int(m.get("n_breach_bars", 0), f"{jid}.n_breach_bars", minimum=0)

        v_codes = job.get("violation_codes")
        if isinstance(v_codes, Mapping):
            for code, count in v_codes.items():
                guard_triggers[str(code)] += _require_exact_int(count, f"{jid}.violation_codes[{code}]", minimum=0)
            nonzero = {str(k) for k, v in v_codes.items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)
        elif isinstance(m.get("violation_codes"), Mapping):
            for code, count in m["violation_codes"].items():
                guard_triggers[str(code)] += _require_exact_int(count, f"{jid}.violation_codes[{code}]", minimum=0)
            nonzero = {str(k) for k, v in m["violation_codes"].items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)

        exp_val = m.get("peak_exposure")
        exp_ts = m.get("peak_exposure_ms")
        fv_exp: float | None = None
        if exp_val is not None:
            fv_exp = _require_finite_float(exp_val, f"{jid}.peak_exposure", minimum=0.0)
            if peak_exposure is None or fv_exp > peak_exposure["value"]:
                peak_exposure = {"value": fv_exp, "job_id": jid, "timestamp_ms": exp_ts}

        fb = m.get("first_breach")
        if isinstance(fb, Mapping) and fb.get("timestamp_ms") is not None and fb.get("value") is not None:
            cand_first = {
                "value": _require_finite_float(fb["value"], f"{jid}.first_breach.value", minimum=0.0),
                "job_id": jid,
                "timestamp_ms": _require_exact_int(fb["timestamp_ms"], f"{jid}.first_breach.timestamp_ms"),
            }
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first
        elif lim is not None and fv_exp is not None and fv_exp > lim and exp_ts is not None:
            cand_first = {
                "value": fv_exp,
                "job_id": jid,
                "timestamp_ms": _require_exact_int(exp_ts, f"{jid}.peak_exposure_ms"),
            }
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first

        if lim is not None and fv_exp is not None and fv_exp > lim:
            cand_max = {"value": fv_exp, "job_id": jid, "timestamp_ms": exp_ts}
            if max_breach is None or cand_max["value"] > max_breach["value"]:
                max_breach = cand_max
        mb = m.get("max_breach")
        if isinstance(mb, Mapping) and mb.get("value") is not None:
            cand_max = {
                "value": _require_finite_float(mb["value"], f"{jid}.max_breach.value", minimum=0.0),
                "job_id": jid,
                "timestamp_ms": mb.get("timestamp_ms"),
            }
            if max_breach is None or cand_max["value"] > max_breach["value"]:
                max_breach = cand_max

    return {
        "total_jobs": len(jobs),
        "valid_jobs": valid_jobs,
        "invalid_jobs": invalid_jobs,
        "error_jobs": error_jobs,
        "total_rejections": total_rejections,
        "total_violations": total_violations,
        "total_breach_bars": total_breach_bars,
        "peak_exposure": peak_exposure,
        "first_breach": first_breach,
        "max_breach": max_breach,
        "guard_triggers": dict(sorted(guard_triggers.items())),
        "missing_marks_only_jobs": sorted(missing_marks_only_jobs),
    }
