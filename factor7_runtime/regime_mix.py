"""CPU-only inference for the frozen BTC 30-minute regime-specific logistic factor model."""
import json
import math
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import adaptive30, library30

VERSION = "btc-regime-factor-mix-30m-v1"
MODEL_PATH = Path(__file__).with_name("regime_mix_model.json")
THRESHOLD = .55
FAMILIES = tuple(dict.fromkeys(family for family, _ in adaptive30.CANDIDATES.values()))
MEMBERS = {family: tuple(name for name,(group,_) in adaptive30.CANDIDATES.items() if group==family)
           for family in FAMILIES}


def factor_values(signals):
    return {family: library30.mean([signals[c] for c in members]) for family,members in MEMBERS.items()}


def validate_model(model):
    if (model["version"]!=VERSION or model["threshold"]!=THRESHOLD or model["families"]!=list(FAMILIES)
            or set(model["regimes"])!=set(library30.REGIMES)):
        raise ValueError("Invalid factor mixture")
    for row in model["regimes"].values():
        if (type(row["enabled"]) is not bool or set(row["weights"])!=set(FAMILIES)
                or not all(math.isfinite(w) for w in row["weights"].values())):
            raise ValueError("Invalid frozen regime coefficients")
    return model


@lru_cache(maxsize=1)
def load_model():
    return validate_model(json.loads(MODEL_PATH.read_text(encoding="utf-8")))


def evaluate(candles, decision_ms, model=None, *, cadence_ms=library30.HORIZON):
    bars, error = library30.closed_window(candles,decision_ms,cadence_ms=cadence_ms)
    out = dict(version=VERSION,regime="unknown",strategy="regime_factor_mix",candidate="regime_factor_mix",
               params={"threshold":THRESHOLD},direction=None,confidence=None,reason=error)
    if error:
        return out
    frozen=model if model is not None else load_model()
    if "cutoff" in frozen:
        cutoff_ms=int(datetime.fromisoformat(frozen["cutoff"]).timestamp()*1000)
        if decision_ms<cutoff_ms:
            return {**out,"reason":"before_model_cutoff"}
    regime,signals = adaptive30.facts(bars)
    row=frozen["regimes"][regime]
    out["regime"]=regime
    out["params"]["weights"]=row["weights"].copy()
    if not row["enabled"]:
        return {**out,"reason":"no_validated_edge"}
    factors=factor_values(signals)
    score=math.fsum(row["weights"][family]*factors[family] for family in FAMILIES)
    probability=1/(1+math.exp(-max(-36.,min(36.,score))))
    direction="up" if probability>=THRESHOLD else "down" if probability<=1-THRESHOLD else None
    return {**out,"direction":direction,"confidence":max(probability,1-probability),
            "reason":"rule_signal" if direction else "rule_inactive","probability_up":probability}
