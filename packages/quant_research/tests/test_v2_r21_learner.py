"""Tiny deterministic prefix and overlap fixtures."""

from dataclasses import FrozenInstanceError
from itertools import pairwise

import numpy as np
import pytest
from quant_research._common import DAY, ResearchError
from quant_research.v2.r21_learner import (
    FitStatus,
    fit_fold,
    fit_weighted_ridge_model,
    inverse_concurrency_weights,
    mature_training_mask,
    quarterly_refit_schedule,
)

NAMES = ("x", "constant")


def test_population_standardization_and_unpenalized_intercept():
    x = [[0, 0.1], [2, 0.1]]
    m = fit_weighted_ridge_model(x, [1, 5], NAMES, [1, 3])
    assert m.means == (1.5, 0.1)
    assert m.variances == (0.75, 0)
    assert m.kept_columns == (0,)
    assert m.alpha == 2 and m.intercept == 4
    assert m.coefficients == pytest.approx((2 * np.sqrt(0.75) / 2,))
    assert m.effective_rows == pytest.approx(1.6) and m.eff_dof == 1.5
    before = m.model_hash
    assert m.predict([[0, 1e100], [2, -1e100]], NAMES) == pytest.approx([2.5, 4.5])
    assert m.model_hash == before == fit_weighted_ridge_model(x, [1, 5], NAMES, [10, 30]).model_hash
    with pytest.raises(FrozenInstanceError):
        m.intercept = -1
    with pytest.raises(ResearchError):
        m.predict(x, NAMES[::-1])
    with pytest.raises(ResearchError):
        m.predict([[np.nan, 1]], NAMES)


def test_constant_only_and_zero_weight():
    m = fit_weighted_ridge_model([[0.1], [0.1], [100]], [1, 5, -100], ["x"], [1, 1, 0])
    assert m.kept_columns == () and m.coefficients == ()
    assert m.predict([[99]], ["x"]).item() == 3
    assert m.eff_dof == 1 and m.effective_rows == 2


@pytest.mark.parametrize(
    "w", [[], [0, 0], [1, -1], [np.nan, 1], [1, np.inf], [1e308, 1e308], [[1], [2]]]
)
def test_invalid_weights(w):
    with pytest.raises(ResearchError):
        fit_weighted_ridge_model([[1], [2]], [2, 4], ["x"], w)


@pytest.mark.parametrize(
    "x,y,names",
    [
        ([], [], ["x"]),
        ([[1]], [np.inf], ["x"]),
        ([[1, np.nan]], [2], NAMES),
        ([[1, 2]], [3], ["x", "x"]),
    ],
)
def test_invalid_rows(x, y, names):
    with pytest.raises(ResearchError):
        fit_weighted_ridge_model(x, y, names)


def test_overlap_sweep_exact_half_open_and_disjoint():
    starts, ends = [2, 0, 10, 1, 7], [7, 4, 12, 4, 8]
    mass = [
        sum(1 / sum(a <= t < b for a, b in zip(starts, ends)) for t in range(s, e)) / (e - s)
        for s, e in zip(starts, ends)
    ]
    assert inverse_concurrency_weights(starts, ends) == pytest.approx(mass / np.mean(mass))
    assert inverse_concurrency_weights([], []).size == 0
    for invalid in ([0], [1], [], [3.2]):
        with pytest.raises(ResearchError):
            inverse_concurrency_weights([1], invalid)


def test_utc_expanding_schedule_and_strict_full_horizon():
    q = quarterly_refit_schedule()
    assert len(q) == 14 and q[0] == (1672531200000, 1680307200000)
    assert q[-1] == (1777593600000 - 30 * DAY, 1777593600000)
    assert all(a[1] == b[0] for a, b in pairwise(q))
    assert mature_training_mask([9, 10, 11, 9, 8], [9, 2, 3, 10, 11], 10).tolist() == [
        True,
        False,
        False,
        False,
        False,
    ]


def test_mature_prefix_only_recomputes_weights_and_support():
    def fit(outlier):
        return fit_fold(
            [[0, 1], [1, 1], [2, 1], [outlier, 2], [outlier, 2], [outlier, 2]],
            [0, 1, 2, outlier, outlier, outlier],
            NAMES,
            start_ms=[0, 1, 4, 2, 3, 12],
            horizon_ms=[4, 5, 6, 10, 9, 13],
            available_ms=[2, 5, 6, 4, 10, 13],
            fit_ms=10,
            end_ms=20,
            weight_overlaps=True,
        )

    record, m = fit(1e300)
    assert (record, m) == fit(np.nan)
    assert record.status == FitStatus.OK and record.n_raw == 5 and record.n_mature == 3
    assert record.disjoint_episodes == 2 and record.dropped_constants == ("constant",)
    assert record.kept_features == ("x",) and record.model_hash == m.model_hash
    assert m == fit_weighted_ridge_model(
        [[0, 1], [1, 1], [2, 1]],
        [0, 1, 2],
        NAMES,
        inverse_concurrency_weights([0, 1, 4], [4, 5, 6]),
    )


def test_insufficient_spans_empty_and_numerical_failure(monkeypatch):
    def fit(starts, ends):
        return fit_fold(
            [[i] for i in range(len(ends))],
            starts,
            ["x"],
            start_ms=starts,
            horizon_ms=ends,
            available_ms=ends,
            fit_ms=10,
            end_ms=12,
        )

    for starts, ends in (([], []), ([0, 1], [3, 4])):
        r, m = fit(starts, ends)
        assert r.status == FitStatus.UNSUPPORTED_INSUFFICIENT_SPANS and m is None

    def fail(*args):
        raise np.linalg.LinAlgError

    monkeypatch.setattr(np.linalg, "solve", fail)
    r, m = fit([0, 2], [2, 4])
    assert r.status == FitStatus.FIT_FAILED and m is r.model_hash is None
