"""Exposed DEV admission and immutable inputs."""

import hashlib
import json

MAJORS_3 = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


def sha256_json(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def __getattr__(name):
    if name in ("load_panel", "MarketPanel"):
        from . import panel

        return getattr(panel, name)
    raise AttributeError(name)
