"""Archived cadence evidence, allowing bounded timestamp jitter without rewriting events."""

from dataclasses import dataclass

from ._common import FUNDING_GRACE, HOUR


@dataclass
class Cadence:
    previous_ms: int | None = None
    interval_ms: int | None = None
    declared: bool = False

    def observe(self, event_ms, interval_hours):
        """Return missing-event bounds inferred from observed or declared cadence."""
        declared = None if interval_hours is None else interval_hours * HOUR
        missing = 0
        width = self.interval_ms
        if self.previous_ms is not None:
            elapsed = event_ms - self.previous_ms
            rounded = (elapsed + HOUR // 2) // HOUR * HOUR
            inferred = (
                rounded
                if 0 < rounded <= 24 * HOUR and abs(elapsed - rounded) < 2 * FUNDING_GRACE
                else None
            )

            # The incoming declaration can describe a cadence transition. A longer
            # decline in frequency is not evidence of lost rows during the change.
            width = declared or width
            if width is not None:
                missing = max(0, (elapsed + FUNDING_GRACE - 1) // width - 1)
            if declared is None and not self.declared and not missing:
                width = inferred or width
        self.previous_ms = event_ms
        self.interval_ms = declared or width
        self.declared = declared is not None or self.declared
        return missing
