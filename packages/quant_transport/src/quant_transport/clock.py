"""Bracket venue time and project it on the monotonic clock."""

import time
from dataclasses import dataclass

from .routes import require


@dataclass(frozen=True)
class TimingModel:
    connect_ms: int = 5000
    idle_ms: int = 4000
    request_timeout_ms: int = 8000
    exchange_info_timeout_ms: int = 12000
    scan_timeout_ms: int = 120_000
    max_clock_uncertainty_ms: int = 2500
    max_wall_step_ms: int = 1000
    max_clock_drift_ppm: int = 100
    edge_skew_ms: int = 50
    fast_freshness_ms: int = 10_000
    retry: int = 0


TIMING_MODEL = TimingModel()


@dataclass(frozen=True)
class Sample:
    wall_ms: int
    mono_ms: int


class SystemClock:
    def sample(self):
        return Sample(time.time_ns() // 1_000_000, time.monotonic_ns() // 1_000_000)


def check_elapsed(sent: Sample, received: Sample, policy: TimingModel) -> None:
    elapsed = received.mono_ms - sent.mono_ms
    require(elapsed >= 0, "MONOTONIC_CLOCK_REGRESSED")
    require(abs(received.wall_ms - sent.wall_ms - elapsed) <= policy.max_wall_step_ms, "WALL_CLOCK_DISCONTINUITY")


@dataclass(frozen=True)
class VenueTime:
    anchor: Sample
    lower_ms: int
    upper_ms: int

    @classmethod
    def bracket(cls, sent, received, venue_ms, policy=TIMING_MODEL):
        check_elapsed(sent, received, policy)
        require(type(venue_ms) is int and 0 < venue_ms < 2**63
                and abs(venue_ms - received.wall_ms) <= 300_000, "VENUE_CLOCK_OFFSET_UNBOUNDED")
        elapsed = received.mono_ms - sent.mono_ms
        result = cls(received, venue_ms - 1, venue_ms + elapsed + 2)
        result.check_width(policy)
        return result

    def projected(self, point, policy=TIMING_MODEL):
        elapsed = point.mono_ms - self.anchor.mono_ms
        drift = (abs(elapsed) * policy.max_clock_drift_ppm + 999_999) // 1_000_000
        return VenueTime(point, self.lower_ms + elapsed - drift, self.upper_ms + elapsed + drift)

    def reconcile(self, other, policy=TIMING_MODEL):
        check_elapsed(self.anchor, other.anchor, policy)
        projected = self.projected(other.anchor, policy)
        skew = policy.edge_skew_ms
        lo = max(projected.lower_ms - skew, other.lower_ms - skew)
        hi = min(projected.upper_ms + skew, other.upper_ms + skew)
        require(lo <= hi, "CLOCK_BRACKETS_DISAGREE")
        result = VenueTime(other.anchor, lo, hi)
        result.check_width(policy)
        return result

    def check_width(self, policy=TIMING_MODEL):
        require(0 <= self.upper_ms - self.lower_ms <= 2 * policy.max_clock_uncertainty_ms, "CLOCK_UNCERTAIN")
