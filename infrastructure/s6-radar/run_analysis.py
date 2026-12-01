"""Offline closeout entrypoint. Native production dispatch remains fenced."""

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
import re
import sys

from quant_agent_bridge.hermes_runs_client import DECLARED_SESSION, DISPATCH_BLOCKERS, SOURCE_REVISION
from quant_agent_bridge.proactive_analysis import AnalysisApproval, LIMITS, NATIVE_HARD, NATIVE_SOFT, POLICY
from quant_transport.scope import protected_file

APPROVAL = Path("/etc/quant-s6-radar/owner-analysis-v1.json")
MANIFEST = Path("/etc/quant-s6-radar/RELEASE_MANIFEST.json")
QUEUE = Path("/root/.quant-v080-radar-v2")
SCHEMA = "QUANT_S5_ANALYSIS_AUTHORIZATION_V2"


def _pairs(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("ANALYSIS_APPROVAL_DUPLICATE_FIELDS")
    return dict(pairs)


def _utc(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise ValueError("ANALYSIS_APPROVAL_UTC_REQUIRED")
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() * 1000)


def read_approval(path=APPROVAL, release_manifest=MANIFEST):
    data = json.loads(protected_file(path), object_pairs_hook=_pairs)
    required = {"schema", "policy", "provider", "model", "destination", "release_sha256",
                "valid_from_utc", "valid_until_utc", "limits", "model_allowed", "delivery_allowed", "revoked",
                "feishu_config_sha256"}
    if type(data) is not dict or set(data) != required or data["schema"] != SCHEMA or data["policy"] != POLICY:
        raise ValueError("ANALYSIS_APPROVAL_SCHEMA")
    for key in ("provider", "model", "destination"):
        value = data[key]
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value):
            raise ValueError("ANALYSIS_APPROVAL_BINDING")
    expected = {**LIMITS, "ordinary_physical_daily": 30, "hard_physical_daily": 60, "summary_slots": 6,
                "ordinary_runs_daily": NATIVE_SOFT, "total_runs_daily": NATIVE_HARD, "concurrent_runs": 1}
    limits = data["limits"]
    if type(limits) is not dict or limits != expected or any(type(value) is not int for value in limits.values()):
        raise ValueError("ANALYSIS_APPROVAL_LIMITS")
    pin = data["release_sha256"]
    # The later deployment decision supplies the release manifest and its pinned hash.
    release = protected_file(release_manifest)
    if not isinstance(pin, str) or not hmac.compare_digest(hashlib.sha256(release).hexdigest(), pin):
        raise ValueError("ANALYSIS_APPROVAL_RELEASE")
    start, end = _utc(data["valid_from_utc"]), _utc(data["valid_until_utc"])
    if start >= end or any(type(data[key]) is not bool for key in ("model_allowed", "delivery_allowed", "revoked")):
        raise ValueError("ANALYSIS_APPROVAL_VALIDITY")
    feishu_pin = data["feishu_config_sha256"]
    if not isinstance(feishu_pin, str) or not re.fullmatch(r"[a-f0-9]{64}", feishu_pin):
        raise ValueError("ANALYSIS_FEISHU_CONFIG_PIN")
    return AnalysisApproval(
        data["provider"], data["model"], data["destination"], pin, start, end,
        data["delivery_allowed"], data["revoked"], data["model_allowed"], feishu_pin,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.parse_args(argv)
    # This executable has no transition from evidence collection to a live
    # client. A configuration file or credential cannot turn on this build.
    print(json.dumps({
        "state": "PRODUCTION_DISPATCH_DISABLED", "blockers": DISPATCH_BLOCKERS,
        "hermes_source_revision": SOURCE_REVISION, "declared_session_key": DECLARED_SESSION,
        "provider_execution": "NOT_RUN", "cache_and_billing": "NOT_RUN",
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
