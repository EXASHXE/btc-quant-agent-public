"""Portable built-in rules for causal weight functions and fixed-horizon compositions."""


def composition(closes, now, position, state, params):
    n = params["lookback"]
    if position:
        if now - position["opened_ms"] >= params["hold_ms"]:
            return 0, state
        return None, state
    if len(closes) < n + 1 or len(closes) < 3:
        return None, state
    trend = closes[-1] / closes[-n - 1] - 1
    change = closes[-1] / closes[-2] - 1
    if params["entry"] == "pullback":
        signal = -change if trend * change < 0 else 0
    else:
        previous = closes[-2] / closes[-3] - 1
        signal = change if trend * change > 0 and abs(change) > abs(previous) else 0
    if not signal or abs(signal) < float(params["threshold"]):
        return None, state
    side = "long" if signal > 0 else "short"
    if params["direction"] not in ("both", side):
        return None, state
    return params["weight_bp"] * (1 if signal > 0 else -1), state
