"""Causal 30-minute BTC challenger with frozen regime parameters and no numerical dependencies."""
import json
from functools import lru_cache, partial
from pathlib import Path

from . import library30 as base

VERSION = "btc-adaptive-30m-v2"
MODEL_PATH = Path(__file__).with_name("adaptive30.json")
ADDED = {
    "williams_14": ("williams_reentry", {"period_m5": 14, "extreme_pct": 20}),
    "williams_28": ("williams_reentry", {"period_m5": 28, "extreme_pct": 15}),
    "keltner_20": ("keltner_break", {"period_m5": 20, "range_multiple": 1.5}),
    "keltner_32": ("keltner_break", {"period_m5": 32, "range_multiple": 2.0}),
    "wick_6": ("wick_reversal", {"prior_m5": 6, "min_wick_fraction": 0.6}),
    "wick_12": ("wick_reversal", {"prior_m5": 12, "min_wick_fraction": 0.7}),
}
CANDIDATES = {**base.CANDIDATES, **ADDED}


def williams_position(bars):
    highest = max(bar[1] for bar in bars)
    lowest = min(bar[2] for bar in bars)
    if highest == lowest:
        return None
    return 100 * (bars[-1][3] - lowest) / (highest - lowest)


def williams_reentry(bars, period_m5, extreme_pct):
    prior = williams_position(bars[-period_m5-1:-1])
    current = williams_position(bars[-period_m5:])
    if prior is None or current is None:
        return 0
    if prior <= extreme_pct < current:
        return 1
    if prior >= 100 - extreme_pct > current:
        return -1
    return 0


def keltner_break(bars, period_m5, range_multiple):
    # The envelope is fully known before the trigger bar starts.
    history = bars[-3*period_m5-1:-1]
    ema = history[0][3]
    alpha = 2 / (period_m5 + 1)
    for bar in history[1:]:
        ema += alpha * (bar[3] - ema)
    pairs = zip(history[-period_m5-1:-1], history[-period_m5:])
    atr = base.mean([max(bar[1], prev[3]) - min(bar[2], prev[3]) for prev, bar in pairs])
    previous, current = history[-1][3], bars[-1][3]
    if atr > 0 and previous <= ema + range_multiple*atr < current:
        return 1
    if atr > 0 and previous >= ema - range_multiple*atr > current:
        return -1
    return 0


def wick_reversal(bars, prior_m5, min_wick_fraction):
    opening, high, low, close = bars[-1]
    span = high - low
    if not span:
        return 0
    trend = bars[-2][3] - bars[-prior_m5-1][0]
    lower, upper = min(opening, close)-low, high-max(opening, close)
    if trend < 0 and lower >= min_wick_fraction*span and upper <= .15*span:
        return 1
    if trend > 0 and upper >= min_wick_fraction*span and lower <= .15*span:
        return -1
    return 0


def facts(bars):
    regime, signals = base.facts(bars)
    rules = {"williams_reentry": williams_reentry, "keltner_break": keltner_break, "wick_reversal": wick_reversal}
    for name, (family, params) in ADDED.items():
        signals[name] = rules[family](bars, **params)
    return regime, signals


validate_model = partial(base.validate_model, version=VERSION, candidates=CANDIDATES)
response = partial(base.response, version=VERSION, candidates=CANDIDATES)


@lru_cache(maxsize=1)
def load_model():
    return validate_model(json.loads(MODEL_PATH.read_text(encoding="utf-8")))


def evaluate(candles, decision_ms, model=None):
    return base.decide(candles, decision_ms, model, load_model, facts, response)
