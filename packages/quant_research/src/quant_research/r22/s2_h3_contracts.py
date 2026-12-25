"""H3 precommitments and the narrow H4/H5 extension boundaries."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import product
from re import fullmatch

from .._common import D, ResearchError, digest, timestamp
from .lifecycle import Terms
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST, DEFAULT_R22_ORDER_FILTER_SCHEDULES
from .s2_bar_studies import EthRecoveryConfig
from .s2_h12_model import Limits
from .s2_h12_replay import PLANS, Path, Plan
from .s2_h12_states import BAR, State

SEED = 1640995200000  # 2022-01-01 UTC
FOLDS = tuple(int(datetime(y, 1, 1, tzinfo=UTC).timestamp()) * 1000 for y in range(2023, 2027))
TERMS = Terms(D(".01"), D(".001"), D(".10"), D(".05"), 1000, 3000)
LIMITS = Limits(125.0, 72000.0)
ORACLE_ACCOUNTING = (
    "Propose zero additional trials only for this fixed descriptive reduction of existing "
    "paired labels. No selection, fit, nomination or account. Record it with H3 and count "
    "any new selectable branch separately under the Owner-approved DEV grant."
)


@dataclass(frozen=True)
class PlanCatalog:
    plans: tuple[Plan, ...] = tuple(PLANS.values())

    def __post_init__(self):
        by_id = {}
        for p in self.plans:
            if (
                type(p) is not Plan
                or any(
                    type(x) is not str or not x.strip()
                    for x in (p.plan_id, p.entry, p.bracket, p.size)
                )
                or p.plan_id in by_id
                or type(p.duration_bars) is not int
                or (p.plan_id != "FLAT" and (p.duration_bars <= 0 or p.entry == "NONE"))
            ):
                raise ResearchError("Invalid plan definition")
            by_id[p.plan_id] = p
        if by_id.get("FLAT") != PLANS["FLAT"]:
            raise ResearchError("Missing canonical FLAT")
        object.__setattr__(self, "plans", tuple(by_id[k] for k in sorted(by_id)))

    @property
    def digest(self):
        return digest(self.plans)

    def require_h3(self):
        if self != H3:
            raise ResearchError("H3 requires the five frozen plans")


H3 = PlanCatalog()


@dataclass(frozen=True)
class Pins:
    code_head: str
    data_manifest_sha256: str
    projection_pin: str

    def __post_init__(self):
        if not (
            fullmatch("[0-9a-f]{40}", self.code_head)
            and fullmatch("[0-9a-f]{64}", self.data_manifest_sha256)
            and fullmatch("[0-9a-f]{64}", self.projection_pin)
        ):
            raise ResearchError("Expected exact code, inventory and projection hashes")


def scenarios(config=None, *, ttl_bars=1, residual_bars=2):
    """Order fixes reference to base, 1s, protective first, low then high."""
    config = config or EthRecoveryConfig()
    return tuple(
        Path(
            replace(TERMS, activation_ms=latency),
            priority,
            probes,
            cost,
            config,
            DEFAULT_R22_ORDER_FILTER_SCHEDULES["ETHUSDT"],
            ttl_bars,
            residual_bars,
        )
        for cost, latency, priority, probes in product(
            (BASE_PROXY_COST, ADVERSE_PROXY_COST),
            (1000, BAR),
            ("PROTECTIVE_FIRST", "FUNDING_FIRST"),
            ("LOW_THEN_HIGH", "HIGH_THEN_LOW"),
        )
    )


def describe(path):
    stress = {
        (False, False): "BASE",
        (True, False): "ADVERSE_COST",
        (False, True): "LATENCY_300S",
        (True, True): "JOINT_STRESS",
    }[path.cost == ADVERSE_PROXY_COST, path.terms.activation_ms == BAR]
    return {
        "scenario_id": path.scenario_id,
        "stress": stress,
        "cost": path.cost.name,
        "activation_ms": path.terms.activation_ms,
        "priority": path.priority,
        "probes": path.probes,
        "primary": stress == "BASE"
        and path.priority == "PROTECTIVE_FIRST"
        and path.probes == "LOW_THEN_HIGH",
    }


def inject(state: State, features, available_ms: int | None, namespace="h5"):
    """Adapt a plain mapping. No synthetic clock when every extension is missing."""
    if not namespace.isidentifier() or any(
        type(k) is not str or not k.isidentifier() for k in features
    ):
        raise ResearchError("Invalid external namespace or column")
    if available_ms is None:
        if any(v is not None for v in features.values()):
            raise ResearchError("Observed extension requires availability")
    elif timestamp(available_ms) > state.decision_ms:
        raise ResearchError("Future extension")
    values = {f"{namespace}.{k}": v for k, v in features.items()}
    return state.extend(
        values,
        {k: v is None for k, v in values.items()},
        state.feature_available_ms if available_ms is None else available_ms,
    )
