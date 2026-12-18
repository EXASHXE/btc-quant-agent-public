"""Explicit deployment configuration; no production paths or implicit credentials."""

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
    "https://localhost",
    "capacitor://localhost",
)
FRAMES = ("5m", "15m", "1h", "4h", "1d")


@dataclass(frozen=True, slots=True)
class Config:
    state_root: Path
    bind: str = "127.0.0.1"
    port: int = 8765
    origins: tuple[str, ...] = ORIGINS
    symbols: tuple[str, ...] = SYMBOLS
    market_ttl_ms: int = 900_000
    account_ttl_ms: int = 60_000
    private_approval_sha256: str | None = None
    private_approval_not_before_ms: int = 0
    private_approval_expires_ms: int = 0
    allow_fixture_market: bool = False
    build_pin: str = "UNKNOWN"
    poll_seconds: float = 1.0
    ntfy_base_url: str | None = None
    ntfy_topics: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        root = Path(self.state_root)
        if not root.is_absolute() or self.bind != "127.0.0.1":
            raise ValueError("EXPLICIT_ROOT_AND_LOOPBACK_REQUIRED")
        object.__setattr__(self, "state_root", root)
        object.__setattr__(self, "origins", tuple(self.origins))
        object.__setattr__(self, "symbols", tuple(self.symbols))
        if self.build_pin != "UNKNOWN" and not re.fullmatch(r"[a-f0-9]{40}", self.build_pin):
            raise ValueError("INVALID_BUILD_PIN")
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
        if self.private_approval_sha256 is not None and not re.fullmatch(
            r"[a-f0-9]{64}", self.private_approval_sha256
        ):
            raise ValueError("INVALID_APPROVAL_PIN")
        if self.private_approval_sha256 is not None and not (
            0 <= self.private_approval_not_before_ms < self.private_approval_expires_ms
        ):
            raise ValueError("INVALID_APPROVAL_WINDOW")
        object.__setattr__(self, "ntfy_topics", tuple(self.ntfy_topics))
        if self.ntfy_base_url is not None:
            u = urlsplit(self.ntfy_base_url)
            if (
                u.scheme != "https"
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

    def domain(self, name):
        return self.state_root / DOMAINS[name][0]

    @property
    def terminal_db(self):
        return self.state_root / "terminal/terminal_app.sqlite"
