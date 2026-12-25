"""Single-market example. Target weights are signed basis points, None means hold."""


def six_hour(closes, now, position, state, params):
    n = params["lookback"]
    if position:
        if now - position["opened_ms"] >= params["hold_hours"] * 3_600_000:
            return 0, state
        return None, state
    if len(closes) <= n or closes[-1] == closes[-1 - n]:
        return None, state
    sign = 1 if closes[-1] > closes[-1 - n] else -1
    if params["direction"] not in ("both", "long" if sign > 0 else "short"):
        return None, state
    return sign * params["weight_bp"], {"signals": state.get("signals", 0) + 1}


def template(**changes):
    from .portable import Portable

    params = {
        "lookback": 6,
        "hold_hours": 6,
        "direction": "both",
        "weight_bp": 1500,
        "stop_bp": 300,
    }
    params.update(changes)
    if not 6 <= params["hold_hours"] <= 72:
        raise ValueError("template horizon is 6h–3d")
    return Portable(six_hour, params, "STUDIO_SIX_HOUR")
