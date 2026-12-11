import copy
import json

import pytest
from build_v6_visual_sandbox import CASES, _card_sets, build, validate_preview


def test_exact_six_preview_cases(tmp_path):
    dest = tmp_path / "run"
    index = build(dest)
    assert tuple(x["case"] for x in index) == CASES
    assert len(list((dest / "card-builder-previews").glob("*.json"))) == 6
    manifest = json.loads((dest / "ACCEPTANCE_MATRIX.json").read_text())
    assert manifest["automated_sends"] == 0
    assert manifest["provider_ack_count"] == 0
    assert all(x["live_callback"] == "NOT_RUN" for x in index)


@pytest.mark.parametrize("node", [
    {"tag": "button", "disabled": False},
    {"tag": "button", "disabled": True, "behaviors": []},
    {"tag": "div", "url": "https://example.com"},
])
def test_reject_active_controls_and_routes(node):
    card = copy.deepcopy(_card_sets()["market_overview"])
    card["body"]["elements"].append(node)
    with pytest.raises(ValueError):
        validate_preview(card)


def test_refuse_overwrite(tmp_path):
    with pytest.raises(FileExistsError):
        build(tmp_path)
