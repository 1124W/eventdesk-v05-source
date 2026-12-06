"""Local 30-minute BTC model. The same causal rules are used for research and event evaluation."""
import json
import math
from functools import lru_cache
from pathlib import Path

VERSION = "btc-library-30m-v1"
M5 = 300_000
DURATION_SECONDS = 1800
HORIZON = DURATION_SECONDS * 1000
LOOKBACK = 288
REGIMES = ("bull", "bear", "range")
MODEL_PATH = Path(__file__).with_name("model30.json")
CANDIDATES = {
    "trend_3_12": ("trend", {"fast_m30": 3, "slow_m30": 12}),
    "trend_6_24": ("trend", {"fast_m30": 6, "slow_m30": 24}),
    "breakout_12": ("breakout", {"lookback_m5": 12}),
    "breakout_24": ("breakout", {"lookback_m5": 24}),
    "reversion_20": ("reversion", {"lookback_m5": 20, "deviations": 1.75}),
    "reversion_36": ("reversion", {"lookback_m5": 36, "deviations": 2.0}),
    "momentum_6": ("momentum", {"lookback_m30": 6, "threshold": .75}),
    "momentum_12": ("momentum", {"lookback_m30": 12, "threshold": 1.0}),
}


def sign(value):
    return (value > 0) - (value < 0)


def mean(values):
    return math.fsum(values) / len(values)


def standardized_move(returns):
    scale = math.sqrt(math.fsum(r*r for r in returns))
    return math.fsum(returns)/scale if scale else 0.0


def facts(bars):
    """288 consecutive aligned M5 (open,high,low,close) tuples; guarded by the caller."""
    closes = [b[3] for b in bars[5::6]]
    prices = [bars[0][0], *closes]
    returns = [math.log(b/a) for a,b in zip(prices,prices[1:])]
    move24 = standardized_move(returns)
    move6 = math.fsum(returns[-12:])
    regime = "range"
    if move24 > .75 and move6 > 0:
        regime = "bull"
    elif move24 < -.75 and move6 < 0:
        regime = "bear"
    last = closes[-1]
    choices = {}
    for name, (family, params) in CANDIDATES.items():
        if family == "trend":
            short = mean(closes[-params["fast_m30"]:])
            long = mean(closes[-params["slow_m30"]:])
            choices[name] = sign(short-long)
        elif family == "breakout":
            previous = bars[-params["lookback_m5"]-1:-1]
            upper, lower = max(b[1] for b in previous), min(b[2] for b in previous)
            choices[name] = 1 if last > upper else -1 if last < lower else 0
        elif family == "reversion":
            prior = [b[3] for b in bars[-params["lookback_m5"]-1:-1]]
            center = mean(prior)
            sd = math.sqrt(mean([(c-center)**2 for c in prior]))
            offset = last-center
            choices[name] = -sign(offset) if sd and abs(offset) >= params["deviations"]*sd else 0
        else:
            strength = standardized_move(returns[-params["lookback_m30"]:])
            choices[name] = sign(strength) if abs(strength) >= params["threshold"] else 0
    return regime, choices


def validate_model(model, *, version=VERSION, candidates=CANDIDATES):
    if model["version"] != version or set(model["regimes"]) != set(REGIMES):
        raise ValueError("Unrecognized 30-minute model")
    for config in model["regimes"].values():
        if config["candidate"] != "cash" and config["candidate"] not in candidates:
            raise ValueError("Unknown strategy candidate")
        rate = config.get("confidence")
        if rate is not None and not 0 <= rate <= 1:
            raise ValueError("Invalid validation win rate")
    return model


@lru_cache(maxsize=1)
def load_model():
    with MODEL_PATH.open(encoding="utf-8") as stream:
        return validate_model(json.load(stream))


def response(regime="unknown", candidate="cash", direction=0, confidence=None, reason="", *, version=VERSION, candidates=CANDIDATES):
    family, params = candidates.get(candidate, ("cash", {}))
    return dict(version=version, regime=regime, strategy=family, candidate=candidate, params=dict(params),
                direction={0:None,1:"up",-1:"down"}[direction], confidence=confidence, reason=reason)


def closed_window(candles, decision_ms, *, cadence_ms=HORIZON):
    if cadence_ms not in (M5,HORIZON):
        raise ValueError("Unsupported decision interval")
    if not isinstance(decision_ms,int) or decision_ms % cadence_ms:
        return None, "not_half_hour" if cadence_ms==HORIZON else "not_m5"
    try:
        window = [row for row in candles if int(row["time"]) < decision_ms][-LOOKBACK:]
        expected = decision_ms-LOOKBACK*M5
        if len(window)!=LOOKBACK or any(int(row["time"]) != expected+i*M5 for i,row in enumerate(window)):
            return None, "incomplete_m5"
        bars = [tuple(float(row[k]) for k in ("open","high","low","close")) for row in window]
        for o,h,l,c in bars:
            if not (math.isfinite(h) and 0 < l <= min(o,c) <= max(o,c) <= h
                    and all(math.isfinite(value) for value in (o,c,l))):
                return None, "invalid_ohlc"
    except (KeyError,ValueError,TypeError,OverflowError):
        return None, "invalid_ohlc"
    return bars, ""


def decide(candles, decision_ms, model, model_loader, get_facts, make_response, *, cadence_ms=HORIZON):
    bars, error = closed_window(candles, decision_ms, cadence_ms=cadence_ms)
    if error:
        return make_response(reason=error)
    regime, choices = get_facts(bars)
    selected = (model_loader() if model is None else model)["regimes"][regime]
    candidate = selected["candidate"]
    if candidate == "cash":
        return make_response(regime=regime,reason="no_validated_edge")
    side = choices[candidate]
    return make_response(regime,candidate,side,selected["confidence"],"rule_signal" if side else "rule_inactive")


def evaluate(candles, decision_ms, model=None):
    """Input: sorted BTC closed M5 dictionaries, millisecond open timestamps. No network or writes."""
    return decide(candles, decision_ms, model, load_model, facts, response)
