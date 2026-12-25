"""Capital is an evaluation dimension, independent of hypothesis identity."""

import math

CAPITAL_ROLES = {
    500.0: "micro live-pilot",
    1000.0: "intermediate scaling",
    5000.0: "primary acceptance",
}
DEFAULT_CAPITALS = tuple(CAPITAL_ROLES)


def expand(specs, capitals=DEFAULT_CAPITALS):
    for spec in specs:
        caps = spec.get("capitals", capitals)
        if "capital" in spec:
            caps = [spec["capital"]]
        caps = list(map(float, caps))
        if not caps or any(c <= 0 or not math.isfinite(c) for c in caps):
            raise ValueError("positive finite capitals required")
        if spec["stage"].startswith("L3"):
            for cap in caps:
                yield dict(spec, capital=cap)
        elif spec["stage"] == "L2_shift_left":
            yield dict(spec, capitals=caps)
        else:
            yield spec
