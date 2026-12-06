"""Single-position 30-minute shadow model with configurable entry clocks. Never submits orders."""
from datetime import datetime

from . import library30, regime_mix

GRID_OFFSETS = {f"grid_{minute:02d}":minute for minute in range(0,30,5)}
SCHEMES = (*GRID_OFFSETS,"first_m5")
PRIMARY = ("grid_00","grid_15","first_m5")
VERSION = "btc-entry-timing-30m-v1"


def eligible_time(stamp, scheme):
    if scheme not in SCHEMES:
        raise ValueError("Unknown entry timing scheme")
    if type(stamp) is not int or stamp % library30.M5:
        return False
    return scheme=="first_m5" or (stamp//60_000)%30==GRID_OFFSETS[scheme]


def evaluate(candles, decision_ms, model, scheme, *, occupied_until_ms=0):
    out=dict(direction=None,entry_ms=None,settlement_ms=None,scheme=scheme)
    if not eligible_time(decision_ms,scheme):
        return {**out,"reason":"outside_schedule"}
    if decision_ms<occupied_until_ms:
        return {**out,"reason":"open_position"}
    if decision_ms<int(datetime.fromisoformat(model["cutoff"]).timestamp()*1000):
        return {**out,"reason":"before_model_cutoff"}
    if model["version"]==regime_mix.VERSION:
        result=regime_mix.evaluate(candles,decision_ms,model,cadence_ms=library30.M5)
    elif model["version"]==library30.VERSION:
        result=library30.decide(candles,decision_ms,model,library30.load_model,library30.facts,
                                library30.response,cadence_ms=library30.M5)
    else:
        raise ValueError("Unknown frozen 30-minute signal model")
    if result["direction"]:
        out.update(entry_ms=decision_ms,settlement_ms=decision_ms+library30.HORIZON)
    return {**out,**result}
