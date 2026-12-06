"""Read public HiBT index M5 candles and evaluate the pinned seven-factor model.

This provider never reads credentials or places orders. Consumers must establish
a baseline after starting, changing source, or recovering from a read failure.
The amount and payout ratio in the resulting signal are intentionally unknown;
neither the paper server's stake nor its payout assumption is a Binance quote.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any, Callable

import requests

from factor7_runtime import adaptive30, entry_timing, library30, regime_mix


MODEL_VERSION = "btc-regime-factor-mix-30m-v1"
MODEL_SHA256 = "be4fb3fb47eb3a5695cfcf757b5f9c724a187c15d55220d4b32afce49cdebafa"
MODEL_PATH = Path(__file__).resolve().parent / "factor7_runtime" / "regime_mix_model.json"
CANDLE_URL = "https://fapi.hibt0.com/open-api/v2/market/indexCandle"
SOURCE = "factor7_live_signal"
TIME_BASIS = "closed_candle_v1"
BAR_MS = 300_000
DURATION_MS = 1_800_000
WINDOW_START_MS = 1_250
WINDOW_END_MS = 45_000
LOOKBACK = 288

REASONS = {
    "before_window": "等待本次5分钟K线收盘后1.25秒。",
    "outside_window": "已超过本次45秒入场窗口，等待下一个5分钟检查点。",
    "crossed_slot": "行情读取跨越检查点，本次不产生信号。",
    "no_validated_edge": "当前为未启用的熊市或震荡市况，不开仓。",
    "rule_inactive": "七因子概率处于45%至55%之间，本次不开仓。",
    "rule_signal": "七因子概率达到冻结模型阈值。",
    "before_model_cutoff": "检查时间早于冻结模型生效时间，不开仓。",
}


class Factor7SourceError(ValueError):
    """A safe data/model failure; the monitor must reset its execution baseline."""


class Factor7Source:
    def __init__(self, session: Any = None, clock: Callable[[], float] = time.time):
        self.session = session if session is not None else requests.Session()
        self.clock = clock
        self._cached_slot: int | None = None
        self._cached_evaluation: dict | None = None
        self._model = self._read_model()

    @staticmethod
    def _read_model() -> dict:
        try:
            raw = MODEL_PATH.read_bytes()
            if hashlib.sha256(raw).hexdigest() != MODEL_SHA256:
                raise Factor7SourceError("七因子冻结模型指纹不一致，已停止读取信号。")
            model = regime_mix.validate_model(json.loads(raw))
            if model["version"] != MODEL_VERSION:
                raise Factor7SourceError("七因子模型版本不一致。")
            return model
        except Factor7SourceError:
            raise
        except Exception as exc:
            raise Factor7SourceError("无法读取或验证七因子冻结模型。") from exc

    def _now_ms(self) -> int:
        try:
            value = self.clock()
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError("Invalid clock")
            return int(value * 1000)
        except Exception as exc:
            raise Factor7SourceError("本机时间无效，七因子信号已停止。") from exc

    def _read_bars(self, slot: int) -> list[dict]:
        try:
            response = self.session.get(
                CANDLE_URL,
                params={"symbol": "btc_usdt", "type": "M5", "limit": 500,
                        "start": slot - BAR_MS},
                headers={"User-Agent": "ArcPaper-Factor7/1.0", "Accept": "application/json"},
                timeout=(5, 10), allow_redirects=False,
            )
            if response.status_code != 200:
                raise ValueError("Unexpected HTTP status")
            doc = response.json()
            if (not isinstance(doc, dict) or type(doc.get("code")) is not int
                    or doc["code"] != 0 or not isinstance(doc.get("data"), list)
                    or len(doc["data"]) > 1000):
                raise ValueError("Invalid candle response")
            mapped: dict[int, dict] = {}
            for row in doc["data"]:
                if not isinstance(row, list) or len(row) < 5:
                    raise ValueError("Invalid candle row")
                stamp_value = row[4]
                if (isinstance(stamp_value, bool)
                        or not isinstance(stamp_value, (int, str))
                        or (isinstance(stamp_value, str) and not stamp_value.isascii())):
                    raise ValueError("Invalid candle timestamp")
                stamp = int(stamp_value)
                if stamp <= 0 or stamp % BAR_MS or stamp in mapped:
                    raise ValueError("Duplicate or unaligned candle")
                if any(isinstance(value, bool) for value in row[:4]):
                    raise ValueError("Invalid candle price")
                prices = [float(value) for value in row[:4]]
                if (not all(math.isfinite(value) and value > 0 for value in prices)
                        or min(prices) != prices[2] or max(prices) != prices[1]):
                    raise ValueError("Invalid OHLC candle")
                mapped[stamp] = dict(zip(("open", "high", "low", "close"), prices), time=stamp)
            expected = list(range(slot - LOOKBACK * BAR_MS, slot, BAR_MS))
            actual = sorted(stamp for stamp in mapped if expected[0] <= stamp < slot)
            if actual != expected:
                raise ValueError("Incomplete closed history")
            return [mapped[stamp] for stamp in expected]
        except Exception as exc:
            raise Factor7SourceError("HiBT官方指数M5行情读取失败或已收盘K线不连续；本次不产生信号。") from exc

    def _evaluate(self, bars: list[dict], slot: int) -> dict:
        try:
            model = self._read_model()
            result = entry_timing.evaluate(bars, slot, model, "first_m5")
            window, error = library30.closed_window(bars, slot, cadence_ms=BAR_MS)
            if error:
                raise ValueError("Invalid closed window")
            regime, signals = adaptive30.facts(window)
            factors = regime_mix.factor_values(signals)
            if (result.get("version") != MODEL_VERSION
                    or result.get("scheme") != "first_m5"
                    or result.get("regime") != regime
                    or result.get("direction") not in (None, "up", "down")):
                raise ValueError("Invalid inference output")
            probability = result.get("probability_up")
            if probability is not None and (not math.isfinite(probability) or not 0 <= probability <= 1):
                raise ValueError("Invalid model probability")
            self._model = model
            return {"result": result, "factors": factors,
                    "weights": model["regimes"][regime]["weights"].copy(),
                    "last_bar_time": bars[-1]["time"]}
        except Factor7SourceError:
            raise
        except Exception as exc:
            raise Factor7SourceError("七因子冻结模型推理失败；本次不产生信号。") from exc

    def _payload(self, now: int, slot: int, evaluation: dict | None = None,
                 override_reason: str | None = None) -> dict:
        result = evaluation["result"] if evaluation else {}
        code = override_reason or result.get("reason", "rule_inactive")
        meta = {
            "regime": result.get("regime", "unknown"),
            "p_up": result.get("probability_up"),
            "factors": evaluation["factors"].copy() if evaluation else
                       {family: None for family in regime_mix.FAMILIES},
            "weights": evaluation["weights"].copy() if evaluation else {},
            "reason": REASONS.get(code, "模型未给出可执行方向，本次不开仓。"),
            "reason_code": code,
            "slot": slot, "model_version": MODEL_VERSION, "model_sha256": MODEL_SHA256,
            "direction": result.get("direction") if override_reason is None else None,
            "scheme": "first_m5", "interval_sec": 300, "duration_sec": 1800,
            "threshold": .55, "market_source": CANDLE_URL,
            "closed_bars": LOOKBACK if evaluation else 0,
            "last_bar_time": evaluation["last_bar_time"] if evaluation else None,
            "enabled_regimes": ["bull"],
        }
        orders = []
        if override_reason is None and result.get("direction"):
            orders.append({
                "id": f"F7:{MODEL_VERSION}:{slot}", "symbol": "BTCUSDT",
                "direction": result["direction"], "amount": None, "rate": None,
                "entryIndex": None, "entryTime": slot, "durationSec": 1800,
                "expireTime": slot + DURATION_MS, "status": "open",
                "exitIndex": None, "settleTime": None, "result": None, "pnl": None,
                "entryQuote": None, "exitQuote": None,
            })
        return {"schema": 1, "source": SOURCE, "time_basis": TIME_BASIS,
                "generated_at": now, "model_version": MODEL_VERSION,
                "model_sha256": MODEL_SHA256, "orders": orders, "factor7_meta": meta}

    def fetch(self) -> dict:
        # Validate even a cached decision against the pinned on-disk model.
        self._read_model()
        before = self._now_ms()
        slot = before // BAR_MS * BAR_MS
        age = before - slot
        cached = self._cached_evaluation if self._cached_slot == slot else None
        if age < WINDOW_START_MS:
            return self._payload(before, slot, cached, "before_window")
        if age >= WINDOW_END_MS:
            return self._payload(before, slot, cached, "outside_window")
        if cached is None:
            bars = self._read_bars(slot)
            cached = self._evaluate(bars, slot)
            self._cached_slot, self._cached_evaluation = slot, cached
        # Reading/validating the candles can take us past either the window or
        # the next M5 boundary. Never backdate an order on a late response.
        after = self._now_ms()
        if after // BAR_MS * BAR_MS != slot:
            return self._payload(after, slot, cached, "crossed_slot")
        age = after - slot
        if age < WINDOW_START_MS:
            return self._payload(after, slot, cached, "before_window")
        if age >= WINDOW_END_MS:
            return self._payload(after, slot, cached, "outside_window")
        return self._payload(after, slot, cached)
