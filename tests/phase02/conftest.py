import pytest

from quant_core.cli import evaluate, offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import base_card
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, digest
from quant_transport.budget import BudgetLedger

from loopback import run_openssl


@pytest.fixture
def private_state(tmp_path):
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def core_state(private_state):
    clock = FixtureClock(1_735_689_720_000)
    ledger = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="bridge-qa")
    scope = offline_scope("S3_PLAN_A", clock)
    publication = collect(ledger, scope, FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    cards = evaluate(private_state, publication["scan"], origin=ORIGIN_FIXTURE)
    return private_state, publication, cards


@pytest.fixture
def watch_plan():
    return {
        "entry_low": "99.000000000001", "entry_high": "99.0700", "hard_stop": "93.9900",
        "targets": [
            {"label": "TP1", "price": "113.4444", "net_r": "1.10000000000000000001"},
            {"label": "TP2", "price": "118.8000", "net_r": "2.200"},
            {"label": "TP3", "price": None, "net_r": None, "reason": "UNESTABLISHED"},
        ],
        "obstacles": {"first": {"frame": "4h", "price": "120.2300"}, "4h": {"price": "120.2300"}, "1d": None},
        "first_obstacle_after_cost_r": "2.0500",
    }


@pytest.fixture
def write_card(private_state, watch_plan):
    path = private_state / "decision.sqlite"
    journal = Journal(path, create=True, policy=DEFAULT_POLICY)

    def publish(*, status="WATCH", stamp=1_735_689_720_000, lane="SYNTHETIC_QA_ONLY", episode=None,
                symbol="BTCUSDT"):
        receipt = {"source_lane": lane, "source_published_venue_ms": stamp}
        if lane == "PERSONAL_PUBLIC_MARKET_GENUINE":
            # This journal and provenance are isolated fixtures, never venue evidence.
            receipt.update(source_origin="PERSONAL_TRANSPORT_V3", source_publication_sha256="a" * 64,
                           source_scan_id=1, source_lineage="b" * 64)
        plan = watch_plan if status in {"WATCH", "EXECUTABLE"} else None
        card = base_card(
            symbol, stamp, receipt, card_id=digest([symbol, stamp, status, lane]), evidence=lane,
            episode=episode, episode_id=episode["episode_id"] if episode else None,
            episode_state=status if episode else None, market_status=status, policy=DEFAULT_POLICY.data(), plan=plan,
            reasons=["FIRST_REASON", "SECOND_REASON"],
            card_context={
                "quote": {"age_ms": 1200, "values": {"bidPrice": "98.9800", "askPrice": "99.0000"}},
                "mark": {"age_ms": 1300, "values": {"markPrice": "98.9900", "lastFundingRate": "-0.000013000"}},
            },
            features_view={"background_1d": {"tone": "ABOVE_EMA"}, "regime_4h": {"state": "UP"}},
        )
        with journal.connect(write=True) as db:
            if episode and not db.execute("SELECT 1 FROM episodes WHERE id=?", (episode["episode_id"],)).fetchone():
                journal.add_episode(db, episode)
            return journal.publish(db, card, [("PUBLICATION", {"evaluated_venue_ms": stamp, "status": status})])

    return publish


@pytest.fixture(scope="session")
def feishu_test_certs(tmp_path_factory):
    path = tmp_path_factory.mktemp("phase02-tls")
    cert, key = path / "feishu.pem", path / "feishu.key"
    run_openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 2,
                "-subj", "/CN=Phase02 Feishu Loopback", "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", key, "-out", cert)
    return cert, key
