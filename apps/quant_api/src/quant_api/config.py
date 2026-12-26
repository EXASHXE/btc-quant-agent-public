"""Explicit deployment configuration for personal local QUANT API & execution worker."""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DOMAINS = {
    "decision": ("operator/decision.sqlite", 0x51423244, 1),
    "market_evidence": ("operator/market_evidence.sqlite", 0x51544D45, 1),
    "radar_ops": ("radar/radar_ops.sqlite", 0x51524F50, 1),
    "guardian_ticks": ("radar/guardian_ticks.sqlite", 0x51533554, 1),
    "prospective_scorecard": ("radar/prospective_scorecard.sqlite", 0x51573253, 0),
    "account_context": ("radar/account_context.sqlite", 0x51494533, (1, 2)),
    "workspace_state": ("workspace/workspace_state.sqlite", 0x51575354, 1),
}
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
OPT_IN = ("HYPEUSDT", "LINKUSDT")
ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
    "https://localhost",
    "capacitor://localhost",
)
FRAMES = ("5m", "15m", "1h", "4h", "1d")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_API_TRADE_MODES = frozenset({"DISABLED", "SIMULATION"})


@dataclass(frozen=True, slots=True)
class Config:
    state_root: Path
    bind: str = "127.0.0.1"
    port: int = 8765
    origins: tuple[str, ...] = ORIGINS
    symbols: tuple[str, ...] = SYMBOLS
    market_ttl_ms: int = 900_000
    account_ttl_ms: int = 60_000
    # Optional personal bearer token. When None on 127.0.0.1 (with require_auth=False and no
    # reverse-proxy forwarding headers), unproxied local loopback requests are accepted
    # frictionlessly without requiring an Authorization header (LOCAL_LOOPBACK).
    api_token: str | None = None
    # When True, ALWAYS require Bearer authentication (never allow anonymous loopback bypass)
    # and fail closed at startup if api_token is unset.
    require_auth: bool = False
    # Release default remains DISABLED. SIMULATION enables paper FixtureExchange commands;
    # LIVE_OWNER_CONFIRMED remains hard-blocked until Phase II PILOT-1.
    trade_mode: str = "DISABLED"
    # Deprecated legacy approval kwargs retained as harmless no-ops for smooth caller migration.
    private_approval_sha256: str | None = None
    private_approval_not_before_ms: int = 0
    private_approval_expires_ms: int = 0
    allow_fixture_market: bool = False
    build_pin: str = "UNKNOWN"
    poll_seconds: float = 1.0
    ntfy_base_url: str | None = None
    ntfy_topics: tuple[tuple[str, str], ...] = ()
    manifest_config_path: Path | None = None

    def __post_init__(self):
        root = Path(self.state_root)
        if not root.is_absolute() or self.bind != "127.0.0.1":
            raise ValueError("EXPLICIT_ROOT_AND_LOOPBACK_REQUIRED")
        object.__setattr__(self, "state_root", root)
        if self.manifest_config_path is not None:
            mc = Path(self.manifest_config_path)
            if not mc.is_absolute():
                raise ValueError("EXPLICIT_MANIFEST_CONFIG_ROOT_REQUIRED")
            object.__setattr__(self, "manifest_config_path", mc)
        object.__setattr__(self, "origins", tuple(self.origins))
        object.__setattr__(self, "symbols", tuple(self.symbols))
        if not isinstance(self.build_pin, str) or not re.fullmatch(
            r"[A-Za-z0-9._:/-]{1,64}", self.build_pin
        ):
            raise ValueError("INVALID_BUILD_PIN")
        if self.trade_mode not in ALLOWED_API_TRADE_MODES:
            raise ValueError("INVALID_TRADE_MODE")
        if self.api_token is not None and (
            not isinstance(self.api_token, str)
            or not self.api_token.strip()
            or any(c.isspace() for c in self.api_token)
        ):
            raise ValueError("INVALID_API_TOKEN")
        if type(self.require_auth) is not bool:
            raise ValueError("INVALID_REQUIRE_AUTH")
        if self.require_auth and self.api_token is None:
            raise ValueError("REQUIRE_AUTH_NEEDS_API_TOKEN")
        if not 1 <= self.port <= 65535 or self.poll_seconds <= 0:
            raise ValueError("INVALID_CONFIG")
        if min(self.market_ttl_ms, self.account_ttl_ms) <= 0:
            raise ValueError("INVALID_TTL")
        if (
            not self.symbols
            or len(set(self.symbols)) != len(self.symbols)
            or not set(self.symbols) <= set(SYMBOLS + OPT_IN)
        ):
            raise ValueError("INVALID_SYMBOLS")
        for origin in self.origins:
            u = urlsplit(origin)
            if (
                "*" in origin
                or u.scheme not in ("http", "https", "capacitor")
                or not u.hostname
                or u.username
                or u.password
                or u.path
                or u.query
                or u.fragment
            ):
                raise ValueError("INVALID_CORS_ORIGIN")
        object.__setattr__(self, "ntfy_topics", tuple(self.ntfy_topics))
        if self.ntfy_base_url is not None:
            u = urlsplit(self.ntfy_base_url)
            is_loopback_http = u.scheme == "http" and (u.hostname or "").lower() in LOOPBACK_HOSTS
            if (
                (u.scheme != "https" and not is_loopback_http)
                or not u.hostname
                or u.username
                or u.password
                or u.query
                or u.fragment
                or u.path not in ("", "/")
            ):
                raise ValueError("INVALID_NTFY_BASE_URL")
            if {k for k, _ in self.ntfy_topics} != {"CRITICAL", "OPPORTUNITY", "INFO"}:
                raise ValueError("INVALID_NTFY_TOPICS")

    @property
    def auth_mode(self) -> str:
        return (
            "BEARER_TOKEN"
            if (self.require_auth or self.api_token is not None)
            else "LOCAL_LOOPBACK"
        )

    def domain(self, name):
        return self.state_root / DOMAINS[name][0]

    @property
    def terminal_db(self):
        return self.state_root / "terminal/terminal_app.sqlite"

    @property
    def execution_db(self):
        return self.state_root / "execution/trade_execution.sqlite"
