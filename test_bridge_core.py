"""Safety invariants with fabricated source orders and an injected broker."""
import tempfile
import unittest
import sqlite3
from datetime import datetime
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from bridge_core import Engine, Settings, SnapshotError, BEIJING, FACTOR7_MODEL_VERSION, FACTOR7_MODEL_SHA256

NOW = 1_796_097_600.0


def order(source_id="new", age=5, **updates):
    opened = int((NOW - age) * 1000)
    row = {"id": source_id, "symbol": "BTCUSDT", "direction": "up", "amount": 200,
           "rate": 0.853, "entryIndex": None, "entryTime": opened, "durationSec": 1800,
           "expireTime": opened + 1_800_000, "status": "open", "result": None, "pnl": None}
    row.update(updates)
    return row


def snapshot(*rows, generated=None, **updates):
    doc = {"schema": 1, "source": "executed_dual_ledger", "time_basis": "ledger_exact_v1",
           "generated_at": int(NOW * 1000) if generated is None else generated, "orders": list(rows)}
    doc.update(updates)
    return doc


def factor_order(source_id="F7:new", opened=NOW + 300, **updates):
    row = order(source_id, entryTime=int(opened * 1000), expireTime=int((opened + 1800) * 1000),
                amount=None, rate=None)
    row.update(updates)
    return row


def factor_snapshot(*rows, generated=None, **updates):
    return snapshot(*rows, generated=generated, source="factor7_live_signal", time_basis="closed_candle_v1",
                    model_version=FACTOR7_MODEL_VERSION, model_sha256=FACTOR7_MODEL_SHA256, **updates)


class BridgeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.sqlite"
        self.calls = []
        self.now = NOW
        self.engine = Engine(self.path, self.submit, clock=lambda: self.now)
        self.settings = Settings("5", mode="live", max_open_orders=10)

    def submit(self, source_order, amount):
        self.calls.append((source_order, amount))
        return {"status": "submitted", "broker_order_id": "fabricated-123", "details": "accepted"}

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def baseline(self, *rows):
        events = self.engine.poll(snapshot(*rows), self.settings)
        self.assertEqual(events[0]["status"], "baseline_ready")
        self.assertFalse(self.calls)

    def test_target_exchange_is_validated_and_paper_records_keep_target(self):
        for value in ("other", "", None, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings(target_exchange=value).validate()
        hibt = Settings("5", mode="paper", target_exchange="hibt")
        ready = self.engine.poll(snapshot(), hibt)[0]
        self.assertEqual(ready["target_exchange"], "hibt")
        result = self.engine.poll(snapshot(order()), hibt)[0]
        self.assertEqual(result["status"], "paper")
        self.assertEqual(result["target_exchange"], "hibt")
        self.assertFalse(self.calls)

    def test_target_switch_rebaselines_without_replaying_or_relabeling_old_orders(self):
        self.baseline()
        self.engine.poll(snapshot(order("first")), self.settings)
        hibt = Settings("5", mode="live", max_open_orders=10, target_exchange="hibt")
        ready = self.engine.poll(snapshot(order("first"), order("missed", age=4)), hibt)[0]
        self.assertEqual(ready["status"], "baseline_ready")
        self.assertEqual(ready["target_exchange"], "hibt")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.engine.poll(snapshot(order("first"), order("missed", age=4)), hibt), [])
        rows = self.engine.ledger(include_baseline=True)
        self.assertEqual(next(row for row in rows if row["source_id"] == "first")["target_exchange"], "binance")
        self.assertEqual(next(row for row in rows if row["source_id"] == "missed")["target_exchange"], "hibt")
        duplicate = self.engine.poll(snapshot(order("renamed")), hibt)[0]
        self.assertEqual(duplicate["status"], "skipped_duplicate")
        self.assertEqual(len(self.calls), 1)

    def test_target_switch_preserves_global_daily_limit(self):
        binance = Settings("5", mode="live", max_daily_orders=1, max_open_orders=10)
        hibt = Settings("5", mode="live", max_daily_orders=1, max_open_orders=10, target_exchange="hibt")
        self.engine.poll(snapshot(), binance)
        self.engine.poll(snapshot(order("first")), binance)
        self.engine.poll(snapshot(order("first")), hibt)
        event = self.engine.poll(snapshot(order("first"), order("other", age=4)), hibt)[0]
        self.assertEqual(event["status"], "skipped_daily_limit")
        self.assertEqual(event["target_exchange"], "hibt")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.engine.counts("live")["today_orders"], 1)

    def test_unknown_active_position_blocks_other_target(self):
        binance = Settings("5", mode="live", max_open_orders=1)
        hibt = Settings("5", mode="live", max_open_orders=1, target_exchange="hibt")
        self.engine.broker = lambda *args: {"status": "unknown", "details": "timeout"}
        self.engine.poll(snapshot(), binance)
        self.assertEqual(self.engine.poll(snapshot(order("uncertain")), binance)[0]["status"], "unknown")
        self.engine.poll(snapshot(order("uncertain")), hibt)
        event = self.engine.poll(snapshot(order("uncertain"), order("new-platform", age=4)), hibt)[0]
        self.assertEqual(event["status"], "skipped_open_limit")
        self.assertEqual(self.engine.counts("live")["active"], 1)

    def test_v04_ledger_column_migration_defaults_history_to_binance(self):
        self.baseline()
        self.engine.poll(snapshot(order("legacy-v04")), self.settings)
        self.engine.close()
        with closing(sqlite3.connect(self.path)) as legacy, legacy:
            legacy.execute("ALTER TABLE ledger DROP COLUMN target_exchange")
        self.engine = Engine(self.path, self.submit, clock=lambda: self.now)
        row = self.engine.ledger()[0]
        self.assertEqual(row["source_id"], "legacy-v04")
        self.assertEqual(row["target_exchange"], "binance")
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(self.engine.counts("live")["today_orders"], 1)

    def test_first_snapshot_is_baseline_even_if_orders_are_fresh(self):
        self.baseline(order())
        self.assertEqual(self.engine.counts()["baseline"], 1)
        self.assertEqual(self.engine.ledger(), [])

    def test_fresh_new_order_is_claimed_once_and_direction_is_mapped(self):
        self.baseline()
        doc = snapshot(order(direction="down"))
        self.assertEqual(self.engine.poll(doc, self.settings)[0]["status"], "submitted")
        self.assertEqual(self.engine.poll(doc, self.settings), [])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0].direction, "SHORT")
        self.assertEqual(self.calls[0][1], Decimal("5"))
        self.assertEqual(self.engine.ledger()[0]["broker_order_id"], "fabricated-123")

    def test_semantic_duplicate_is_blocked_even_with_another_id(self):
        self.baseline()
        self.engine.poll(snapshot(order("first")), self.settings)
        result = self.engine.poll(snapshot(order("first"), order("renamed")), self.settings)
        self.assertEqual(result[0]["status"], "skipped_duplicate")
        self.assertEqual(len(self.calls), 1)

    def test_settled_stale_and_non_30_minute_orders_are_never_submitted(self):
        self.baseline()
        rows = [order("settled", age=3, status="settled"), order("stale", age=61),
                order("period", age=4, durationSec=600, expireTime=int((NOW - 4 + 600) * 1000))]
        statuses = {event["status"] for event in self.engine.poll(snapshot(*rows), self.settings)}
        self.assertEqual(statuses, {"skipped_settled", "skipped_stale", "skipped_period"})
        self.assertFalse(self.calls)

    def test_top1_signals_never_become_orders(self):
        self.baseline()
        self.assertEqual(self.engine.poll(snapshot(top1_signals={"orders": [order()]}), self.settings), [])
        self.assertFalse(self.calls)

    def test_invalid_snapshot_does_not_change_baseline_or_claim_anything(self):
        bad_docs = [snapshot(order(direction="buy")), snapshot(order(symbol="OTHER")),
                    snapshot(order(), order()), snapshot(order(expireTime=123)),
                    snapshot(order(entryTime=True)), snapshot(orders="not-list"),
                    snapshot(order(direction=[])), snapshot(order(symbol={})),
                    snapshot(order(durationSec=10**400)), snapshot(generated=10**400)]
        for doc in bad_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(SnapshotError):
                    self.engine.poll(doc, self.settings)
        self.assertFalse(self.calls)
        self.assertEqual(self.engine.counts()["total"], 0)
        self.baseline(order())

    def test_generation_rollback_is_rejected(self):
        self.baseline()
        with self.assertRaises(SnapshotError):
            self.engine.poll(snapshot(order(), generated=int(NOW * 1000) - 1), self.settings)
        self.assertFalse(self.calls)

    def test_timeout_is_unknown_and_never_automatically_retried_across_restart(self):
        self.baseline()
        def timeout(source_order, amount):
            self.calls.append((source_order, amount))
            self.now += 10
            raise TimeoutError("do not emit credentials in exception text")
        self.engine.broker = timeout
        self.assertEqual(self.engine.poll(snapshot(order()), self.settings)[0]["status"], "unknown")
        self.assertEqual(self.engine.ledger()[0]["target_expires_at"], NOW + 10 + 1800)
        self.engine.close()
        self.engine = Engine(self.path, self.submit, clock=lambda: self.now)
        self.engine.poll(snapshot(order()), self.settings)
        self.engine.poll(snapshot(order()), self.settings)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.engine.ledger()[0]["status"], "unknown")

    def test_slow_first_request_does_not_allow_a_second_order_past_freshness(self):
        self.baseline()
        def slow_submit(source_order, amount):
            self.calls.append((source_order, amount))
            self.now += 70
            return {"status": "submitted", "details": "fabricated delayed response"}
        self.engine.broker = slow_submit
        events = self.engine.poll(snapshot(order("first", age=5),
                                           order("second", age=4, symbol="ETHUSDT")), self.settings)
        self.assertEqual([event["status"] for event in events], ["submitted", "skipped_stale"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(events[0]["target_expires_at"], NOW + 70 + 1800)
        self.assertEqual(events[1]["observed_at"], NOW + 70)

    def test_interrupted_submit_is_recovered_as_unknown(self):
        self.baseline()
        self.engine.poll(snapshot(order()), self.settings)
        with self.engine.db:
            self.engine.db.execute("UPDATE ledger SET status='submitting'")
        self.engine.close()
        self.engine = Engine(self.path, self.submit, clock=lambda: self.now)
        self.assertEqual(self.engine.ledger()[0]["status"], "unknown")
        self.engine.poll(snapshot(order()), self.settings)
        self.assertEqual(len(self.calls), 1)

    def test_paper_mode_never_calls_broker_and_preserves_source_settlement(self):
        settings = Settings("8.5", mode="paper")
        self.engine.poll(snapshot(), settings)
        self.assertEqual(self.engine.poll(snapshot(order()), settings)[0]["status"], "paper")
        settled = order(status="settled", result="win", pnl=170.6)
        self.engine.poll(snapshot(settled), settings)
        row = self.engine.ledger()[0]
        self.assertEqual(row["source_result"], "win")
        self.assertEqual(row["amount"], "8.5")
        self.assertEqual(row["source_rate"], "0.853")
        self.assertFalse(self.calls)

    def test_restart_and_network_rebaseline_never_replay_missed_orders(self):
        self.baseline()
        self.engine.reset_baseline()
        self.engine.poll(snapshot(order()), self.settings)
        self.assertFalse(self.calls)
        self.engine.poll(snapshot(order(), order("after", age=1)), self.settings)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0].source_id, "after")

    def test_open_limit_and_daily_limit_do_not_queue_orders(self):
        self.baseline()
        single = Settings("5", mode="live", max_open_orders=1, max_daily_orders=1)
        self.engine.poll(snapshot(order("first")), single)
        result = self.engine.poll(snapshot(order("first"), order("second", age=1)), single)
        self.assertEqual(result[0]["status"], "skipped_daily_limit")
        self.now += 1801
        self.engine.poll(snapshot(order("first"), order("second", age=1),
                                  generated=int(self.now * 1000)), single)
        self.assertEqual(len(self.calls), 1)

    def test_paused_observation_never_replays_on_enable(self):
        self.baseline()
        self.assertEqual(self.engine.poll(snapshot(order()), Settings(""), enabled=False)[0]["status"], "observed")
        self.assertEqual(self.engine.poll(snapshot(order()), self.settings), [])
        self.assertFalse(self.calls)

    def test_invalid_amount_never_calls_broker(self):
        self.baseline()
        for amount in ("NaN", "Infinity", "-1", "0", "", "xyz"):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    self.engine.poll(snapshot(order()), Settings(amount, mode="live"))
        self.assertFalse(self.calls)

    def fdoc(self, *rows):
        return factor_snapshot(*rows, generated=int(self.now * 1000))

    def factor_baseline(self):
        events = self.engine.poll(self.fdoc(), self.settings, source_kind="factor7")
        self.assertEqual(events[0]["status"], "baseline_ready")
        self.assertEqual(events[0]["source_kind"], "factor7")

    def test_sources_with_same_id_and_semantic_fields_keep_separate_namespaces(self):
        raw = factor_order("F7:shared", opened=NOW - 5)
        self.engine.poll(snapshot(raw), self.settings)
        self.engine.poll(self.fdoc(raw), self.settings, source_kind="factor7")
        rows = self.engine.ledger(include_baseline=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["source_id"] for row in rows}, {"F7:shared"})
        self.assertEqual({row["ledger_key"] for row in rows}, {"hibt:F7:shared", "factor7:F7:shared"})
        self.assertEqual(self.engine.db.execute("SELECT COUNT(*) FROM semantic_keys").fetchone()[0], 2)
        self.assertFalse(self.calls)

    def test_factor7_rejects_wrong_model_metadata_and_invalid_order_family(self):
        valid = factor_snapshot(factor_order(opened=NOW - 1))
        cases = []
        for key, value in (("model_version", "other"), ("model_sha256", "0" * 64),
                           ("source", "executed_dual_ledger"), ("time_basis", "ledger_exact_v1")):
            changed = dict(valid)
            changed[key] = value
            cases.append(changed)
        for row in (factor_order("ordinary-id", opened=NOW - 1),
                    factor_order(opened=NOW - 1, symbol="ETHUSDT"),
                    factor_order(opened=NOW - 1, durationSec=600,
                                 expireTime=int((NOW - 1 + 600) * 1000))):
            cases.append(factor_snapshot(row))
        for doc in cases:
            with self.subTest(doc=doc):
                with self.assertRaises(SnapshotError):
                    self.engine.poll(doc, self.settings, source_kind="factor7")
        self.assertEqual(self.engine.counts()["total"], 0)
        self.assertFalse(self.calls)

    def test_factor7_empty_startup_snapshot_cannot_follow_the_startup_slot_later(self):
        self.now = NOW + 0.5
        self.factor_baseline()
        self.now = NOW + 2
        event = self.engine.poll(self.fdoc(factor_order(opened=NOW)), self.settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_startup_slot")
        self.assertFalse(self.calls)

    def test_factor7_later_slot_executes_and_preserves_model_fields(self):
        self.factor_baseline()
        self.now = NOW + 301
        event = self.engine.poll(self.fdoc(factor_order()), self.settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "submitted")
        self.assertEqual(event["source_kind"], "factor7")
        self.assertEqual(event["model_version"], FACTOR7_MODEL_VERSION)
        self.assertEqual(event["model_sha256"], FACTOR7_MODEL_SHA256)
        self.assertIsNone(event["source_amount"])
        self.assertEqual(len(self.calls), 1)

    def test_factor7_window_is_strictly_less_than_45_seconds(self):
        self.factor_baseline()
        self.now = NOW + 345
        event = self.engine.poll(self.fdoc(factor_order()), Settings("5", freshness_seconds=120),
                                 source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_stale")
        self.assertFalse(self.calls)

    def test_source_switch_does_not_clear_shared_daily_limit(self):
        settings = Settings("5", mode="paper", max_daily_orders=1, max_open_orders=20)
        self.engine.poll(snapshot(), settings)
        self.engine.poll(snapshot(order()), settings)
        self.now = NOW + 3601
        self.engine.poll(self.fdoc(), settings, source_kind="factor7")
        self.now = NOW + 3901
        event = self.engine.poll(self.fdoc(factor_order(opened=NOW + 3900)), settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_daily_limit")
        self.assertEqual(self.engine.counts(mode="paper")["today_orders"], 1)

    def test_hibt_open_position_blocks_factor7_even_with_high_gui_limit(self):
        settings = Settings("5", mode="paper", max_open_orders=20)
        self.engine.poll(snapshot(), settings)
        self.engine.poll(snapshot(order()), settings)
        self.engine.poll(self.fdoc(), settings, source_kind="factor7")
        self.now = NOW + 301
        event = self.engine.poll(self.fdoc(factor_order()), settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_open_limit")

    def test_factor7_open_position_blocks_hibt_after_source_switch(self):
        settings = Settings("5", mode="paper", max_open_orders=20)
        self.engine.poll(self.fdoc(), settings, source_kind="factor7")
        self.now = NOW + 301
        self.engine.poll(self.fdoc(factor_order()), settings, source_kind="factor7")
        self.engine.poll(snapshot(generated=int(self.now * 1000)), settings)
        self.now += 5
        event = self.engine.poll(snapshot(order("hibt-after", age=-301),
                                          generated=int(self.now * 1000)), settings)[0]
        self.assertEqual(event["status"], "skipped_open_limit")

    def test_factor7_cooldown_is_mode_specific_and_does_not_retry_unknown(self):
        paper = Settings("5", mode="paper", max_open_orders=20)
        self.engine.poll(self.fdoc(), paper, source_kind="factor7")
        self.now = NOW + 301
        self.engine.poll(self.fdoc(factor_order("F7:paper")), paper, source_kind="factor7")
        self.engine.reset_baseline()
        self.engine.poll(self.fdoc(), self.settings, source_kind="factor7")
        self.now = NOW + 601
        self.engine.broker = lambda source_order, amount: {"status": "unknown", "details": "fabricated uncertainty"}
        event = self.engine.poll(self.fdoc(factor_order("F7:live", opened=NOW + 600)),
                                 self.settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "unknown")
        self.now = NOW + 901
        event = self.engine.poll(self.fdoc(factor_order("F7:next", opened=NOW + 900)),
                                 self.settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_cooldown")
        self.assertEqual(self.engine.counts(mode="live")["today_orders"], 1)

    def test_factor7_defers_unclaimed_slot_until_prior_expiry_plus_one_second(self):
        settings = Settings("5", mode="paper", max_open_orders=20)
        self.engine.poll(self.fdoc(), settings, source_kind="factor7")
        self.now = NOW + 301
        first = factor_order("F7:first")
        self.engine.poll(self.fdoc(first), settings, source_kind="factor7")
        # A source settlement update must not extend the execution cooldown.
        self.now = NOW + 1000
        settled = dict(first, status="settled", result="win", pnl=4)
        self.engine.poll(self.fdoc(settled), settings, source_kind="factor7")
        self.now = NOW + 2100.5
        next_order = factor_order("F7:next", opened=NOW + 2100)
        event = self.engine.poll(self.fdoc(next_order), settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "deferred")
        self.assertEqual(len(self.engine.ledger()), 1)
        self.assertIsNone(self.engine.db.execute("SELECT 1 FROM ledger WHERE source_id='F7:next'").fetchone())
        self.now = NOW + 2102
        event = self.engine.poll(self.fdoc(next_order), settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "paper")
        self.assertEqual(self.engine.counts(mode="paper")["today_orders"], 2)
        self.assertEqual(self.engine.poll(self.fdoc(next_order), settings, source_kind="factor7"), [])

    def test_factor7_will_not_defer_to_the_excluded_45_second_boundary(self):
        settings = Settings("5", mode="paper", max_open_orders=20)
        self.engine.poll(self.fdoc(), settings, source_kind="factor7")
        self.now = NOW + 344
        self.engine.poll(self.fdoc(factor_order("F7:first")), settings, source_kind="factor7")
        self.now = NOW + 2101
        event = self.engine.poll(self.fdoc(factor_order("F7:next", opened=NOW + 2100)),
                                 settings, source_kind="factor7")[0]
        self.assertEqual(event["status"], "skipped_cooldown")

    def test_legacy_database_migration_preserves_history_usage_and_semantic_dedup(self):
        legacy_path = Path(self.tmp.name) / "legacy.sqlite"
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.executescript("""CREATE TABLE ledger (
                source_id TEXT PRIMARY KEY,symbol TEXT NOT NULL,direction TEXT NOT NULL,
                opened_at REAL NOT NULL,expires_at REAL NOT NULL,source_status TEXT NOT NULL,
                source_amount TEXT,source_rate TEXT,source_result TEXT,source_pnl TEXT,
                observed_at REAL NOT NULL,updated_at REAL NOT NULL,day TEXT NOT NULL,
                status TEXT NOT NULL,mode TEXT NOT NULL,amount TEXT NOT NULL,details TEXT NOT NULL,
                broker_order_id TEXT,target_expires_at REAL);
                CREATE TABLE semantic_keys (semantic_key TEXT PRIMARY KEY,source_id TEXT NOT NULL);
                CREATE INDEX idx_ledger_day ON ledger(day,mode,status);""")
            db.execute("INSERT INTO ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("legacy", "BTCUSDT", "LONG", NOW - 5, NOW + 1795, "open", "200", ".85",
                        None, None, NOW, NOW, datetime.fromtimestamp(NOW, BEIJING).date().isoformat(),
                        "paper", "paper", "5", "legacy record", None, NOW + 1800))
            db.execute("INSERT INTO semantic_keys VALUES (?,?)", (f"BTCUSDT:LONG:{int((NOW-5)*1000)}", "legacy"))
        migrated = Engine(legacy_path, clock=lambda: NOW)
        try:
            row = migrated.ledger()[0]
            self.assertEqual(row["source_kind"], "hibt")
            self.assertEqual(row["ledger_key"], "hibt:legacy")
            self.assertIsNone(row["model_version"])
            self.assertEqual(row["execution_completed_at"], NOW)
            self.assertEqual(migrated.counts(mode="paper")["today_orders"], 1)
            self.assertEqual(migrated.counts(mode="paper")["active"], 1)
            migrated.poll(snapshot(), Settings("5"))
            event = migrated.poll(snapshot(order("renamed")), Settings("5"))[0]
            self.assertEqual(event["status"], "skipped_duplicate")
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
