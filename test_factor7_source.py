"""Deterministic public-data provider checks; no credentials or trading calls."""
from __future__ import annotations

import copy
import importlib
import json
import random
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import factor7_source as provider
from factor7_runtime import adaptive30, entry_timing, library30, regime_mix


SLOT = 1_796_112_000_000


class Clock:
    def __init__(self, milliseconds=SLOT + 2000):
        self.ms = milliseconds

    def __call__(self):
        return self.ms / 1000


def bars_for(slot=SLOT, seed=52, drift=.35):
    rng = random.Random(seed)
    close = 60_000.
    bars = []
    for index in range(288):
        opening = close
        close = opening + rng.uniform(-10, 10) + drift
        high = max(opening, close) + rng.uniform(.1, 5)
        low = min(opening, close) - rng.uniform(.1, 5)
        bars.append(dict(time=slot - (288 - index) * provider.BAR_MS,
                         open=opening, high=high, low=low, close=close))
    return bars


def doc_for(bars):
    # Match the public HiBT endpoint's [O,H,L,C,t] format, latest first.
    return {"code": 0, "data": [[str(row[key]) for key in ("open", "high", "low", "close")]
                                + [row["time"]] for row in reversed(bars)]}


class Response:
    def __init__(self, doc, status_code=200):
        self.doc = doc
        self.status_code = status_code

    def json(self):
        return copy.deepcopy(self.doc)


class Session:
    def __init__(self, doc=None, after_request=None):
        self.doc = doc
        self.calls = []
        self.after_request = after_request

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        slot = kwargs["params"]["start"] + provider.BAR_MS
        if self.after_request:
            self.after_request()
        if isinstance(self.doc, BaseException):
            raise self.doc
        return Response(self.doc if self.doc is not None else doc_for(bars_for(slot)))


class Factor7SourceTests(unittest.TestCase):
    def test_exact_bundled_model_fingerprint(self):
        import hashlib
        self.assertEqual(hashlib.sha256(provider.MODEL_PATH.read_bytes()).hexdigest(),
                         provider.MODEL_SHA256)
        self.assertEqual(provider.Factor7Source()._model["version"], provider.MODEL_VERSION)

    def test_up_and_down_equal_original_frozen_inference(self):
        for seed, expected_direction in ((52, "up"), (11, "down")):
            with self.subTest(seed=seed):
                bars = bars_for(seed=seed)
                source = provider.Factor7Source(Session(doc_for(bars)), Clock())
                payload = source.fetch()
                reference = entry_timing.evaluate(bars, SLOT, source._model, "first_m5")
                window, error = library30.closed_window(bars, SLOT, cadence_ms=provider.BAR_MS)
                self.assertFalse(error)
                regime, signals = adaptive30.facts(window)
                self.assertEqual(payload["factor7_meta"]["factors"], regime_mix.factor_values(signals))
                self.assertEqual(payload["factor7_meta"]["regime"], regime)
                self.assertEqual(payload["factor7_meta"]["p_up"], reference["probability_up"])
                self.assertEqual(payload["orders"][0]["direction"], expected_direction)
                self.assertEqual(payload["orders"][0]["direction"], reference["direction"])
                order = payload["orders"][0]
                self.assertEqual(order["id"], f"F7:{provider.MODEL_VERSION}:{SLOT}")
                self.assertEqual(order["symbol"], "BTCUSDT")
                self.assertEqual(order["entryTime"], SLOT)
                self.assertEqual(order["expireTime"], SLOT + 1_800_000)
                self.assertEqual(order["durationSec"], 1800)
                self.assertIsNone(order["amount"])
                self.assertIsNone(order["rate"])

    def test_exact_runtime_copy_matches_existing_server_when_present(self):
        original = Path(__file__).resolve().parent.parent / "event-paper" / "strategies30"
        if not original.is_dir():
            self.skipTest("Original server checkout is not part of the standalone distribution")
        runtime = provider.MODEL_PATH.parent
        for name in ("library30.py", "adaptive30.py", "regime_mix.py", "entry_timing.py",
                     "regime_mix_model.json"):
            self.assertEqual((runtime / name).read_bytes(), (original / name).read_bytes(), name)
        package_name = "_factor7_original_test"
        package = types.ModuleType(package_name)
        package.__path__ = [str(original)]
        with patch.dict(sys.modules, {package_name: package}):
            reference = importlib.import_module(package_name + ".entry_timing")
            model = json.loads((original / "regime_mix_model.json").read_bytes())
            for seed in (0, 11, 52, 100):
                bars = bars_for(seed=seed)
                self.assertEqual(entry_timing.evaluate(bars, SLOT, model, "first_m5"),
                                 reference.evaluate(bars, SLOT, model, "first_m5"))

    def test_market_source_is_pinned_to_hibt_public_m5(self):
        session = Session()
        provider.Factor7Source(session, Clock()).fetch()
        url, kwargs = session.calls[0]
        self.assertEqual(url, "https://fapi.hibt0.com/open-api/v2/market/indexCandle")
        self.assertEqual(kwargs["params"], {"symbol": "btc_usdt", "type": "M5", "limit": 500,
                                            "start": SLOT - 300_000})
        self.assertEqual(kwargs["allow_redirects"], False)
        self.assertEqual(kwargs["timeout"], (5, 10))
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertNotIn("Cookie", kwargs["headers"])

    def test_successful_slot_is_cached_and_returns_same_id(self):
        clock, session = Clock(), Session()
        source = provider.Factor7Source(session, clock)
        first = source.fetch()
        clock.ms += 5000
        second = source.fetch()
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(first["orders"], second["orders"])
        self.assertGreater(second["generated_at"], first["generated_at"])
        # Exposed metadata cannot modify the cached factors.
        second["factor7_meta"]["factors"]["trend"] = 100
        self.assertNotEqual(source.fetch()["factor7_meta"]["factors"]["trend"], 100)
        clock.ms = SLOT + provider.BAR_MS + 2000
        source.fetch()
        self.assertEqual(len(session.calls), 2)

    def test_outside_window_never_downloads_or_emits(self):
        for offset, reason in ((0, "before_window"), (1249, "before_window"),
                               (45000, "outside_window"), (45001, "outside_window"),
                               (299999, "outside_window")):
            with self.subTest(offset=offset):
                session = Session()
                payload = provider.Factor7Source(session, Clock(SLOT + offset)).fetch()
                self.assertEqual(payload["orders"], [])
                self.assertEqual(payload["factor7_meta"]["reason_code"], reason)
                self.assertEqual(len(payload["factor7_meta"]["factors"]), 7)
                self.assertEqual(session.calls, [])

    def test_window_includes_1250ms_and_excludes_45000ms(self):
        for offset in (1250, 44999):
            with self.subTest(offset=offset):
                payload = provider.Factor7Source(Session(), Clock(SLOT + offset)).fetch()
                self.assertEqual(len(payload["orders"]), 1)

    def test_late_network_response_cannot_emit_backdated_signal(self):
        for finished, reason in ((SLOT + 45000, "outside_window"),
                                 (SLOT + 45001, "outside_window"),
                                 (SLOT + provider.BAR_MS + 2000, "crossed_slot")):
            with self.subTest(finished=finished):
                clock = Clock(SLOT + 44_000)
                session = Session(after_request=lambda: setattr(clock, "ms", finished))
                payload = provider.Factor7Source(session, clock).fetch()
                self.assertEqual(payload["generated_at"], finished)
                self.assertEqual(payload["orders"], [])
                self.assertEqual(payload["factor7_meta"]["reason_code"], reason)
                self.assertIsNone(payload["factor7_meta"]["direction"])

    def test_cached_meta_may_remain_visible_after_window_without_order(self):
        clock = Clock()
        source = provider.Factor7Source(Session(), clock)
        first = source.fetch()
        clock.ms = SLOT + 46_000
        after = source.fetch()
        self.assertEqual(after["orders"], [])
        self.assertEqual(after["factor7_meta"]["factors"], first["factor7_meta"]["factors"])
        self.assertIsNone(after["factor7_meta"]["direction"])

    def test_bear_and_range_cannot_emit_orders(self):
        for drift, regime in ((-20., "bear"), (0., "range")):
            bars = bars_for(drift=drift) if drift else [
                dict(time=SLOT - (288 - i) * provider.BAR_MS,
                     open=60_000., high=60_001., low=59_999., close=60_000.) for i in range(288)]
            payload = provider.Factor7Source(Session(doc_for(bars)), Clock()).fetch()
            self.assertEqual(payload["factor7_meta"]["regime"], regime)
            self.assertEqual(payload["factor7_meta"]["reason_code"], "no_validated_edge")
            self.assertEqual(payload["orders"], [])

    def test_forming_bar_is_excluded(self):
        bars = bars_for()
        forming = dict(time=SLOT, open=60_000., high=999_999., low=1., close=900_000.)
        expected = provider.Factor7Source(Session(doc_for(bars)), Clock()).fetch()
        actual = provider.Factor7Source(Session(doc_for(bars + [forming])), Clock()).fetch()
        self.assertEqual(actual, expected)

    def test_incomplete_duplicate_unaligned_and_invalid_price_fail_closed(self):
        good = doc_for(bars_for())
        cases = []
        missing = copy.deepcopy(good)
        missing["data"].pop(50)
        cases.append(missing)
        duplicate = copy.deepcopy(good)
        duplicate["data"].append(duplicate["data"][0])
        cases.append(duplicate)
        unaligned = copy.deepcopy(good)
        unaligned["data"][0][4] += 1
        cases.append(unaligned)
        for bad in ("nan", "inf", "0", "-1", True, None):
            invalid = copy.deepcopy(good)
            invalid["data"][0][0] = bad
            cases.append(invalid)
        cases.extend(({"code": 120004, "data": []}, {"code": 0, "data": {}}, {}))
        for doc in cases:
            with self.subTest(doc=str(doc)[:60]):
                with self.assertRaises(provider.Factor7SourceError):
                    provider.Factor7Source(Session(doc), Clock()).fetch()

    def test_network_failure_is_safe_and_not_cached(self):
        session = Session(requests.Timeout("raw network diagnostic"))
        source = provider.Factor7Source(session, Clock())
        with self.assertRaises(provider.Factor7SourceError) as context:
            source.fetch()
        self.assertNotIn("raw network diagnostic", str(context.exception))
        session.doc = None
        self.assertEqual(len(source.fetch()["orders"]), 1)
        self.assertEqual(len(session.calls), 2)

    def test_model_tampering_fails_before_any_download_including_cached_decision(self):
        session = Session()
        source = provider.Factor7Source(session, Clock())
        source.fetch()
        with tempfile.TemporaryDirectory() as folder:
            bad_path = Path(folder) / "model.json"
            bad_path.write_bytes(provider.MODEL_PATH.read_bytes() + b" ")
            with patch.object(provider, "MODEL_PATH", bad_path):
                with self.assertRaises(provider.Factor7SourceError):
                    source.fetch()
                with self.assertRaises(provider.Factor7SourceError):
                    provider.Factor7Source(session, Clock())
        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
