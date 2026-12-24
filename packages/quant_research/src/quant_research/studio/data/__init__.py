"""Exposed DEV admission and immutable inputs."""

from .digest import sha256_json as sha256_json

MAJORS_3 = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


def __getattr__(name):
    if name in ("load_panel", "MarketPanel", "feed_provenance"):
        from . import panel

        return getattr(panel, name)
    if name in ("load_exogenous_bundle", "admit_exogenous_manifest", "nyse_session_bounds_ms"):
        from . import exogenous

        return getattr(exogenous, name)
    raise AttributeError(name)
