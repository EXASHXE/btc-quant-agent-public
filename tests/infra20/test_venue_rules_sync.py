"""Offline tests for H2: VENUE_RULES_V1 venue rules, margin brackets & sync CLI."""

from __future__ import annotations

import ast
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from quant_api import venue_rules_sync

from quant_core.execution_kernel import (
    PINNED_PROXY_TERMINAL_FILTERS,
    VENUE_RULES_SCHEMA_VERSION,
    FilterResolutionError,
    MarginBracketTier,
    SymbolMarginBracketSpec,
    TermBasis,
    VenueRulesSnapshot,
    diff_filters_against_baseline,
    load_venue_rules_snapshot,
    parse_exchange_info_fixture,
    parse_leverage_bracket_fixture,
    resolve_margin_tier,
    save_venue_rules_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_MS = 1_766_000_000_000


def _assert_no_floats(value: Any, path: str = "root") -> None:
    assert not isinstance(value, float), f"Unexpected binary float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _sample_exchange_info(
    *,
    btc_min_notional: str = "50",
    eth_tick: str = "0.01",
    include_extra: bool = False,
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = [
        {
            "symbol": "BTCUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
                {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": btc_min_notional},
            ],
        },
        {
            "symbol": "ETHUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": eth_tick},
                {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "10000", "stepSize": "0.001"},
                {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "10000", "stepSize": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "20"},
            ],
        },
        {
            "symbol": "SOLUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "minQty": "0.01", "maxQty": "100000", "stepSize": "0.01"},
                {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01", "maxQty": "100000", "stepSize": "0.01"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        },
    ]
    if include_extra:
        symbols.append(
            {
                "symbol": "LINKUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.001"},
                    {"filterType": "LOT_SIZE", "minQty": "0.01", "maxQty": "100000", "stepSize": "0.01"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01", "maxQty": "100000", "stepSize": "0.01"},
                    {"filterType": "MIN_NOTIONAL", "notional": "20"},
                ],
            }
        )
    return {"serverTime": SNAPSHOT_MS, "symbols": symbols}


def _sample_leverage_brackets() -> list[dict[str, Any]]:
    return [
        {
            "symbol": "BTCUSDT",
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 125,
                    "notionalCap": "50000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.004",
                    "cum": "0",
                },
                {
                    "bracket": 2,
                    "initialLeverage": 100,
                    "notionalCap": "250000",
                    "notionalFloor": "50000",
                    "maintMarginRatio": "0.005",
                    "cum": "50",
                },
                {
                    "bracket": 3,
                    "initialLeverage": 50,
                    "notionalCap": "1000000",
                    "notionalFloor": "250000",
                    "maintMarginRatio": "0.01",
                    "cum": "1300",
                },
            ],
        },
        {
            "symbol": "ETHUSDT",
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 100,
                    "notionalCap": "10000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.005",
                    "cum": "0",
                },
                {
                    "bracket": 2,
                    "initialLeverage": 50,
                    "notionalCap": "100000",
                    "notionalFloor": "10000",
                    "maintMarginRatio": "0.01",
                    "cum": "50",
                },
            ],
        },
    ]


def test_venue_rules_module_is_pure_stdlib() -> None:
    path = REPO_ROOT / "packages/quant_core/src/quant_core/execution_kernel/venue_rules.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    stdlib = frozenset(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            assert node.module.split(".")[0] in stdlib


def test_parse_leverage_brackets_and_resolve_tier_boundaries() -> None:
    specs = parse_leverage_bracket_fixture(
        _sample_leverage_brackets(),
        snapshot_ms=SNAPSHOT_MS,
        symbols_filter=frozenset({"BTCUSDT", "ETHUSDT"}),
    )
    btc = specs["BTCUSDT"]
    assert isinstance(btc, SymbolMarginBracketSpec)
    assert len(btc.tiers) == 3

    # Also accepts {"symbols": [...]} mapping wrapper
    wrapped = parse_leverage_bracket_fixture(
        {"symbols": _sample_leverage_brackets()},
        snapshot_ms=SNAPSHOT_MS,
    )
    assert set(wrapped) == {"BTCUSDT", "ETHUSDT"}

    # Exact tier resolution boundaries
    assert resolve_margin_tier(btc, "0") == (Decimal("0.008"), Decimal("0.004"), Decimal("0"))
    assert resolve_margin_tier(btc, "49999.99") == (Decimal("0.008"), Decimal("0.004"), Decimal("0"))
    assert resolve_margin_tier(btc, "50000") == (Decimal("0.01"), Decimal("0.005"), Decimal("50"))
    assert resolve_margin_tier(btc, "250000") == (Decimal("0.02"), Decimal("0.01"), Decimal("1300"))
    assert resolve_margin_tier(btc, "1000000") == (Decimal("0.02"), Decimal("0.01"), Decimal("1300"))

    with pytest.raises(FilterResolutionError):
        resolve_margin_tier(btc, "1000000.01")
    with pytest.raises(FilterResolutionError):
        resolve_margin_tier(btc, "-1")
    with pytest.raises(FilterResolutionError):
        resolve_margin_tier(btc, 100.0)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_brackets",
    [
        # Binary float rejected
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 20,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": 0.004,
                        "cum": "0",
                    }
                ],
            }
        ],
        # Gap between tiers
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 50,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    },
                    {
                        "bracket": 2,
                        "initialLeverage": 25,
                        "notionalCap": "200000",
                        "notionalFloor": "50001",
                        "maintMarginRatio": "0.02",
                        "cum": "500",
                    },
                ],
            }
        ],
        # Overlap between tiers
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 50,
                        "notionalCap": "60000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    },
                    {
                        "bracket": 2,
                        "initialLeverage": 25,
                        "notionalCap": "200000",
                        "notionalFloor": "50000",
                        "maintMarginRatio": "0.02",
                        "cum": "500",
                    },
                ],
            }
        ],
        # Duplicate bracket ID
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 50,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    },
                    {
                        "bracket": 1,
                        "initialLeverage": 25,
                        "notionalCap": "200000",
                        "notionalFloor": "50000",
                        "maintMarginRatio": "0.02",
                        "cum": "500",
                    },
                ],
            }
        ],
        # Non-zero opening floor
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 20,
                        "notionalCap": "50000",
                        "notionalFloor": "100",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    }
                ],
            }
        ],
        # maint_margin_ratio >= 1/initial_leverage
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 20,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.05",
                        "cum": "0",
                    }
                ],
            }
        ],
        # Duplicate symbol
        [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 20,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    }
                ],
            },
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 20,
                        "notionalCap": "50000",
                        "notionalFloor": "0",
                        "maintMarginRatio": "0.01",
                        "cum": "0",
                    }
                ],
            },
        ],
    ],
)
def test_parse_leverage_brackets_rejects_invalid_inputs(bad_brackets: list[dict[str, Any]]) -> None:
    with pytest.raises(FilterResolutionError):
        parse_leverage_bracket_fixture(bad_brackets, snapshot_ms=SNAPSHOT_MS)


def test_margin_tier_rejects_initial_leverage_below_one() -> None:
    with pytest.raises(FilterResolutionError):
        MarginBracketTier(
            bracket=1,
            initial_leverage=Decimal("0.5"),
            notional_floor=Decimal("0"),
            notional_cap=Decimal("1000"),
            maint_margin_ratio=Decimal("0.01"),
            cum_maint_amount=Decimal("0"),
        )


def test_save_load_snapshot_sha_verification_and_diff(tmp_path: Path) -> None:
    filters = parse_exchange_info_fixture(
        _sample_exchange_info(btc_min_notional="100", eth_tick="0.05", include_extra=True),
        snapshot_ms=SNAPSHOT_MS,
        term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
    )
    brackets = parse_leverage_bracket_fixture(
        _sample_leverage_brackets(),
        snapshot_ms=SNAPSHOT_MS,
    )
    snap = VenueRulesSnapshot(
        snapshot_ms=SNAPSHOT_MS,
        source_origin="offline_fixture",
        term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
        filters=filters,
        margin_brackets=brackets,
    )
    assert snap.schema_version == VENUE_RULES_SCHEMA_VERSION
    _assert_no_floats(snap.as_dict())

    out_path = tmp_path / "venue_rules.json"
    sha = save_venue_rules_snapshot(snap, out_path)
    assert sha == snap.snapshot_sha256

    loaded = load_venue_rules_snapshot(out_path)
    assert loaded.snapshot_sha256 == sha
    assert loaded.as_dict() == snap.as_dict()
    assert loaded.margin_brackets["BTCUSDT"].tiers[0].maint_margin_ratio == Decimal("0.004")

    # Tampered payload must fail closed on SHA-256 verification
    tampered = json.loads(out_path.read_text(encoding="utf-8"))
    tampered["source_origin"] = "tampered"
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(FilterResolutionError, match="snapshot_sha256"):
        load_venue_rules_snapshot(tampered_path)

    # Raw JSON float literal must fail closed
    float_path = tmp_path / "float.json"
    float_path.write_text(
        out_path.read_text(encoding="utf-8").replace('"snapshot_ms":', '"bad_float":0.5,"snapshot_ms":'),
        encoding="utf-8",
    )
    with pytest.raises(FilterResolutionError, match="float"):
        load_venue_rules_snapshot(float_path)

    # Structured diff vs PINNED_PROXY_TERMINAL_FILTERS
    diff = diff_filters_against_baseline(loaded, baseline=PINNED_PROXY_TERMINAL_FILTERS)
    assert diff["has_diff"] is True
    assert diff["added_symbols"] == ["LINKUSDT"]
    assert diff["removed_symbols"] == []
    assert diff["changed_symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert diff["diffs"]["BTCUSDT"] == {
        "min_notional": {"baseline": "50", "snapshot": "100"}
    }
    assert diff["diffs"]["ETHUSDT"] == {
        "tick_size": {"baseline": "0.01", "snapshot": "0.05"}
    }


def test_diff_ignores_equivalent_decimal_formatting() -> None:
    payload = _sample_exchange_info()
    # BTC tickSize "0.1" equals baseline "0.10" numerically
    payload["symbols"][0]["filters"][0]["tickSize"] = "0.1"
    filters = parse_exchange_info_fixture(payload, snapshot_ms=SNAPSHOT_MS)
    snap = VenueRulesSnapshot(
        snapshot_ms=SNAPSHOT_MS,
        source_origin="offline_fixture",
        term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
        filters=filters,
    )
    diff = diff_filters_against_baseline(snap, baseline=PINNED_PROXY_TERMINAL_FILTERS)
    assert diff["has_diff"] is False
    assert diff["diffs"] == {}


def test_venue_rules_sync_cli_offline_and_mocked_public_fetch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ex_path = tmp_path / "exchange_info.json"
    br_path = tmp_path / "leverage_bracket.json"
    out_offline = tmp_path / "out_offline.json"
    ex_path.write_text(json.dumps(_sample_exchange_info(btc_min_notional="100")), encoding="utf-8")
    br_path.write_text(json.dumps(_sample_leverage_brackets()), encoding="utf-8")

    rc = venue_rules_sync.main(
        [
            "--exchange-info-fixture",
            str(ex_path),
            "--leverage-bracket-fixture",
            str(br_path),
            "--symbols",
            "BTCUSDT,ETHUSDT",
            "--output",
            str(out_offline),
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema_version"] == VENUE_RULES_SCHEMA_VERSION
    assert report["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert report["margin_bracket_symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert report["diff_against_baseline"]["diffs"]["BTCUSDT"]["min_notional"] == {
        "baseline": "50",
        "snapshot": "100",
    }

    # Explicit --fetch-public via MockTransport: strictly public GET /fapi/v1/exchangeInfo
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "fapi.binance.com"
        assert request.url.path == "/fapi/v1/exchangeInfo"
        assert not request.url.query
        assert "authorization" not in request.headers
        assert "x-mbx-apikey" not in request.headers
        return httpx.Response(200, json=_sample_exchange_info())

    out_public = tmp_path / "out_public.json"
    rc_pub = venue_rules_sync.main(
        ["--fetch-public", "--output", str(out_public)],
        transport=httpx.MockTransport(handler),
    )
    assert rc_pub == 0
    assert len(seen_requests) == 1
    pub_report = json.loads(capsys.readouterr().out)
    assert pub_report["source_origin"] == "binance_usdm_public_exchange_info"
    assert pub_report["diff_against_baseline"]["has_diff"] is False
    loaded_pub = load_venue_rules_snapshot(out_public)
    assert loaded_pub.snapshot_sha256 == pub_report["snapshot_sha256"]


def test_venue_rules_sync_parses_json_numeric_floats_as_decimals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real Binance JSON payloads expose numeric literals (e.g. maintMarginRatio: 0.004)."""
    ex_raw = """{
      "serverTime": 1766000000000,
      "symbols": [
        {
          "symbol": "BTCUSDT",
          "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": 0.1},
            {"filterType": "LOT_SIZE", "minQty": 0.001, "maxQty": 1000, "stepSize": 0.001},
            {"filterType": "MARKET_LOT_SIZE", "minQty": 0.001, "maxQty": 1000, "stepSize": 0.001},
            {"filterType": "MIN_NOTIONAL", "notional": 100.0}
          ]
        }
      ]
    }"""
    br_raw = """[
      {
        "symbol": "BTCUSDT",
        "brackets": [
          {
            "bracket": 1,
            "initialLeverage": 125,
            "notionalCap": 50500.0,
            "notionalFloor": 0,
            "maintMarginRatio": 0.004,
            "cum": 0.0
          },
          {
            "bracket": 2,
            "initialLeverage": 100,
            "notionalCap": 250000.0,
            "notionalFloor": 50500.0,
            "maintMarginRatio": 0.005,
            "cum": 50.5
          }
        ]
      }
    ]"""
    ex_path = tmp_path / "exchange_info_float.json"
    br_path = tmp_path / "leverage_bracket_float.json"
    out_offline = tmp_path / "out_float_offline.json"
    ex_path.write_text(ex_raw, encoding="utf-8")
    br_path.write_text(br_raw, encoding="utf-8")

    rc = venue_rules_sync.main(
        [
            "--exchange-info-fixture",
            str(ex_path),
            "--leverage-bracket-fixture",
            str(br_path),
            "--symbols",
            "BTCUSDT",
            "--output",
            str(out_offline),
        ]
    )
    assert rc == 0
    capsys.readouterr()
    loaded = load_venue_rules_snapshot(out_offline)
    _assert_no_floats(loaded.as_dict())
    assert loaded.filters["BTCUSDT"].tick_size == Decimal("0.1")
    assert loaded.filters["BTCUSDT"].min_notional == Decimal("100")
    assert loaded.margin_brackets["BTCUSDT"].tiers[0].maint_margin_ratio == Decimal("0.004")
    assert loaded.margin_brackets["BTCUSDT"].tiers[1].cum_maint_amount == Decimal("50.5")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=ex_raw, headers={"Content-Type": "application/json"})

    out_public = tmp_path / "out_float_public.json"
    rc_pub = venue_rules_sync.main(
        ["--fetch-public", "--symbols", "BTCUSDT", "--output", str(out_public)],
        transport=httpx.MockTransport(handler),
    )
    assert rc_pub == 0
    capsys.readouterr()
    loaded_pub = load_venue_rules_snapshot(out_public)
    _assert_no_floats(loaded_pub.as_dict())
    assert loaded_pub.filters["BTCUSDT"].tick_size == Decimal("0.1")
    assert loaded_pub.filters["BTCUSDT"].min_notional == Decimal("100")


def test_harden_r1_sol_infra_01_02_and_nrule01_strict_validation(tmp_path: Path) -> None:
    snap_ms = 1_760_000_000_000
    # SOL-INFRA-01: opening tier with non-zero cum_maint_amount rejected (would yield -$950 MM at $10k)
    with pytest.raises(FilterResolutionError, match="cum_maint_amount=0"):
        SymbolMarginBracketSpec(
            symbol="BTCUSDT",
            snapshot_ms=snap_ms,
            term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
            tiers=(
                MarginBracketTier(
                    bracket=1,
                    initial_leverage=Decimal("20"),
                    notional_floor=Decimal("0"),
                    notional_cap=Decimal("50000"),
                    maint_margin_ratio=Decimal("0.005"),
                    cum_maint_amount=Decimal("1000"),
                ),
            ),
        )

    # SOL-INFRA-01: discontinuous boundary maintenance margin rejected
    with pytest.raises(FilterResolutionError, match="maintenance margin discontinuity"):
        SymbolMarginBracketSpec(
            symbol="BTCUSDT",
            snapshot_ms=snap_ms,
            term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
            tiers=(
                MarginBracketTier(
                    bracket=1,
                    initial_leverage=Decimal("20"),
                    notional_floor=Decimal("0"),
                    notional_cap=Decimal("50000"),
                    maint_margin_ratio=Decimal("0.005"),
                    cum_maint_amount=Decimal("0"),
                ),
                MarginBracketTier(
                    bracket=2,
                    initial_leverage=Decimal("10"),
                    notional_floor=Decimal("50000"),
                    notional_cap=Decimal("100000"),
                    maint_margin_ratio=Decimal("0.01"),
                    cum_maint_amount=Decimal("1000"),
                ),
            ),
        )

    # N-RULE-01: non-monotonic leverage/MMR across tiers rejected
    with pytest.raises(FilterResolutionError, match="initial_leverage increased"):
        SymbolMarginBracketSpec(
            symbol="BTCUSDT",
            snapshot_ms=snap_ms,
            term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
            tiers=(
                MarginBracketTier(1, Decimal("20"), Decimal("0"), Decimal("50000"), Decimal("0.005"), Decimal("0")),
                MarginBracketTier(2, Decimal("50"), Decimal("50000"), Decimal("100000"), Decimal("0.01"), Decimal("250")),
            ),
        )
    with pytest.raises(FilterResolutionError, match="maint_margin_ratio decreased"):
        SymbolMarginBracketSpec(
            symbol="BTCUSDT",
            snapshot_ms=snap_ms,
            term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
            tiers=(
                MarginBracketTier(1, Decimal("20"), Decimal("0"), Decimal("50000"), Decimal("0.01"), Decimal("0")),
                MarginBracketTier(2, Decimal("10"), Decimal("50000"), Decimal("100000"), Decimal("0.005"), Decimal("0")),
            ),
        )

    # Valid multi-tier Binance BTCUSDT bracket has exact continuous maintenance margin at 50k and 250k
    valid_spec = SymbolMarginBracketSpec(
        symbol="BTCUSDT",
        snapshot_ms=snap_ms,
        term_basis=TermBasis.VERIFIED_EXCHANGE_SPEC,
        tiers=(
            MarginBracketTier(1, Decimal("125"), Decimal("0"), Decimal("50000"), Decimal("0.004"), Decimal("0")),
            MarginBracketTier(2, Decimal("100"), Decimal("50000"), Decimal("250000"), Decimal("0.005"), Decimal("50")),
            MarginBracketTier(3, Decimal("50"), Decimal("250000"), Decimal("1000000"), Decimal("0.01"), Decimal("1300")),
        ),
    )
    for boundary, left_idx, right_idx, expected_mm in (
        (Decimal("50000"), 0, 1, Decimal("200")),
        (Decimal("250000"), 1, 2, Decimal("1200")),
    ):
        tl, tr = valid_spec.tiers[left_idx], valid_spec.tiers[right_idx]
        assert boundary * tl.maint_margin_ratio - tl.cum_maint_amount == expected_mm
        assert boundary * tr.maint_margin_ratio - tr.cum_maint_amount == expected_mm

    # SOL-INFRA-02: duplicate JSON key rejected even when collapsed digest would match original seal
    snap = venue_rules_sync.build_snapshot_from_payloads(
        _sample_exchange_info(),
        leverage_brackets=_sample_leverage_brackets(),
        symbols=("BTCUSDT", "ETHUSDT"),
        snapshot_ms=snap_ms,
    )
    snap_path = tmp_path / "valid_snap.json"
    save_venue_rules_snapshot(snap, snap_path)
    raw = snap_path.read_text(encoding="utf-8")
    dup_raw = raw.replace('"lot_step":"0.001"', '"lot_step":"-1","lot_step":"0.001"', 1)
    assert dup_raw != raw
    dup_path = tmp_path / "dup_snap.json"
    dup_path.write_text(dup_raw, encoding="utf-8")
    with pytest.raises(FilterResolutionError, match="Duplicate JSON key"):
        load_venue_rules_snapshot(dup_path)
    with pytest.raises(FilterResolutionError, match="Duplicate JSON key"):
        venue_rules_sync._load_json_file(dup_path)

