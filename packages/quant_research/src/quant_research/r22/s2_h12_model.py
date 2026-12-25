"""H12-v1 synthetic research settings. No data access, fitting schedule or execution grant."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import isclose, isfinite

import numpy as np
from sklearn.linear_model import QuantileRegressor, Ridge
from sklearn.preprocessing import StandardScaler

from .._common import HOUR, ResearchError, exact, timestamp
from .market import DEV_CUTOFF_MS
from .s2_h12_replay import PLANS, Label
from .s2_h12_states import BAR, PERP, SPOT, State

ACTIONS = tuple(k for k in PLANS if k != "FLAT")
REFERENCE = "IMMEDIATE_24H"


@dataclass(frozen=True)
class Forecast:
    mean: float
    lower: float
    capital_hours: float  # USDT hours
    fill_probability: float


@dataclass(frozen=True)
class Limits:
    loss_usdt: float
    capital_hours: float

    def __post_init__(self):
        if not all(isfinite(x) and x >= 0 for x in (self.loss_usdt, self.capital_hours)):
            raise ResearchError("Invalid policy limits")


def _winner(values):
    best = max(values.values(), default=0.0)
    winners = [k for k, v in values.items() if isclose(v, best, abs_tol=1e-9)]
    return winners[0] if best > 1e-9 and len(winners) == 1 else "FLAT"


def select(forecasts, limits: Limits, feasible=ACTIONS):
    """Feasibility must be known ex ante. No realized filter, fill or outcome inputs."""
    return _winner(
        {
            k: v.mean
            for k, v in forecasts.items()
            if k in ACTIONS
            and k in feasible
            and isfinite(v.mean)
            and isfinite(v.lower)
            and v.lower >= -limits.loss_usdt
            and 0 <= v.capital_hours <= limits.capital_hours
        }
    )


def _features(state, names):
    values = [state.features.get(k) for k in names]
    return [0.0 if v is None else v for v in values] + [float(v is None) for v in values]


def _design(z):
    # One shared slope plus plan-specific departures and intercepts.
    indicators = np.tile(np.eye(len(ACTIONS)), (len(z), 1))
    shared = np.repeat(z, len(ACTIONS), axis=0)
    interactions = (shared[:, None, :] * indicators[:, :, None]).reshape(len(shared), -1)
    return np.hstack((shared, indicators, interactions))


@dataclass(frozen=True)
class Model:
    scenario_id: str
    mechanism_id: str
    asof: int
    names: tuple[str, ...]
    scaler: StandardScaler
    ridge: Ridge
    tail: QuantileRegressor
    fixed_peer: str
    weights: dict[str, float]
    excluded: dict[str, str]
    groups: int
    last_maturity: int

    def predict(self, state: State, scenario_id: str):
        if (
            scenario_id != self.scenario_id
            or state.mechanism_id != self.mechanism_id
            or state.decision_ms < self.asof
        ):
            raise ResearchError("Mixed path or prediction before fit")
        x = _design(self.scaler.transform([_features(state, self.names)]))
        out = {}
        for key, (mean, capital, fill), lower in zip(
            ACTIONS, self.ridge.predict(x), self.tail.predict(x), strict=True
        ):
            if not all(map(isfinite, (mean, capital, fill, lower))):
                raise ResearchError("Nonfinite forecast")
            out[key] = Forecast(
                float(mean), float(lower), max(0.0, float(capital)), float(np.clip(fill, 0, 1))
            )
        return out

    def policy(self, limits, mode="joint"):
        if mode not in ("filter", "joint", "peer"):
            raise ResearchError("Unknown policy")

        def choose(state, scenario_id):
            forecasts = self.predict(state, scenario_id)
            if mode == "peer":
                return self.fixed_peer
            return select(forecasts, limits, (REFERENCE,) if mode == "filter" else ACTIONS)

        return choose


def fixed(plan_id):
    if plan_id not in PLANS:
        raise ResearchError("Unknown plan")
    return lambda state, scenario_id: plan_id


def purge(labels, asof):
    if not 0 < timestamp(asof) < DEV_CUTOFF_MS:
        raise ResearchError("Invalid fit clock")
    train, excluded, seen = [], {}, set()
    for row in labels:
        k = row.state.episode_id
        if k in seen:
            raise ResearchError("Duplicate origin")
        seen.add(k)
        if row.state.decision_ms >= asof:
            excluded[k] = "FUTURE"
        elif row.exclusion or row.max_maturity_ms is None:
            excluded[k] = row.exclusion or "UNRESOLVED_MATURITY"
        elif row.max_maturity_ms >= asof:
            excluded[k] = "PURGED"
        elif any(
            row.max_maturity_ms < v.expiry_ms + 288 * BAR
            or v.maturity_ms is None
            or v.net_usdt is None
            or v.unsupported_reason
            or not row.state.decision_ms <= v.maturity_ms <= row.max_maturity_ms
            for v in row.outcomes
        ):
            excluded[k] = "UNRESOLVED_MATURITY"
        else:
            train.append(row)
    train.sort(key=lambda r: (r.state.decision_ms, r.state.episode_id))
    return train, excluded


@exact
def fit(labels, asof, scenario_id, *, perpetual_only=False, extensions=()):
    """Weight each move once, split across origins then four unconditional actions.

    Extensions are opt-in, predeclared causal namespaces. Perp-only uses no extensions.
    Zeros with missing indicators are standardized using the mature training fold only.
    """
    train, excluded = purge(labels, asof)
    groups = Counter(r.state.episode_group for r in train)
    if len(groups) < 2:
        raise ResearchError("Insufficient independent mature moves")
    if (
        len(set(extensions)) != len(extensions)
        or any("." not in k for k in extensions)
        or (extensions and perpetual_only)
    ):
        raise ResearchError("Invalid extension columns")
    names = PERP if perpetual_only else PERP + SPOT + tuple(extensions)
    first = train[0]
    weights, targets = {}, []
    if not first.outcomes:
        raise ResearchError("Empty action set")
    budget = first.outcomes[0].budget
    for r in train:
        outcomes = {v.plan_id: v for v in r.outcomes}
        if (
            r.state.mechanism_id != first.state.mechanism_id
            or len(r.outcomes) != len(PLANS)
            or outcomes.keys() != PLANS.keys()
            or any(v.scenario_id != scenario_id or v.budget != budget for v in r.outcomes)
        ):
            raise ResearchError("Mixed scenario, plan set or budget")
        weights[r.state.episode_id] = 1 / groups[r.state.episode_group]
        for k in ACTIONS:
            v = outcomes[k]
            targets.append(
                (float(v.net_usdt), float(v.capital_time / HOUR), float(v.filled_qty > 0))
            )
    w = np.array(list(weights.values()))
    y = np.array(targets)
    raw = np.array([_features(r.state, names) for r in train])
    scaler = StandardScaler().fit(raw, sample_weight=w)
    x = _design(scaler.transform(raw))
    action_weights = np.repeat(w / len(ACTIONS), len(ACTIONS))
    ridge = Ridge(alpha=1.0).fit(x, y, sample_weight=action_weights)
    tail = QuantileRegressor(quantile=0.1, alpha=0.01, solver="highs").fit(
        x, y[:, 0], sample_weight=action_weights
    )
    means = np.average(y[:, 0].reshape(len(w), -1), weights=w, axis=0)
    return Model(
        scenario_id,
        first.state.mechanism_id,
        asof,
        names,
        scaler,
        ridge,
        tail,
        _winner(dict(zip(ACTIONS, means, strict=True))),
        weights,
        excluded,
        len(groups),
        max(r.max_maturity_ms for r in train),
    )


@exact
def paired(row: Label, selected, peer):
    """USDT lift on a common flat state. Never an account return."""
    outcomes = {v.plan_id: v for v in row.outcomes}
    a, b = outcomes[selected], outcomes[peer]
    if a.scenario_id != b.scenario_id or a.budget != b.budget:
        raise ResearchError("Unpaired paths")
    return None if a.net_usdt is None or b.net_usdt is None else a.net_usdt - b.net_usdt
