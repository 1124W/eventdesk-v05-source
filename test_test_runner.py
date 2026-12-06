"""Pair-runner invariants, exclusively using fabricated brokers and credentials."""
import tempfile
import threading
import unittest
import uuid
from decimal import Decimal
from pathlib import Path

from test_runner import PairTester, TestPlan

NOW = 1_796_097_600.0


def accepted(order_id):
    return {"status": "submitted", "broker_order_id": order_id, "details": "fabricated acceptance"}


class FakeBroker:
    def __init__(self, owner, responses):
        self.owner = owner
        self.responses = list(responses)
        self.closed = False

    def submit(self, order, amount):
        self.owner.calls.append((order, amount))
        self.owner.now += self.owner.delay
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    def close(self):
        self.closed = True


class PairTesterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "pair.sqlite"
        self.now = NOW
        self.delay = 0
        self.calls = []
        self.brokers = []
        self.responses = [accepted("long-123"), accepted("short-456")]
        self.credentials = {"ready": True, "expired": False}
        self.tester = PairTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.plan = TestPlan("BTCUSDT", 600, "TEN_MINUTE", "0.80")

    def factory(self, plan):
        broker = FakeBroker(self, self.responses)
        self.brokers.append(broker)
        return broker

    def run_plan(self, **kwargs):
        return self.tester.run(kwargs.pop("plan", self.plan),
                               kwargs.pop("manual_balance", "10"),
                               kwargs.pop("confirmed", True),
                               kwargs.pop("request_id", str(uuid.uuid4())), **kwargs)

    def tearDown(self):
        self.tester.close()
        self.directory.cleanup()

    def test_pair_is_long_then_short_fixed_five_and_exposure_uses_response_time(self):
        self.delay = 7
        result = self.run_plan()
        self.assertEqual(result["status"], "completed_pair")
        self.assertEqual([call[0].direction for call in self.calls], ["LONG", "SHORT"])
        self.assertTrue(all(call[1] == Decimal("5") for call in self.calls))
        self.assertEqual(result["accepted_principal"], "10")
        self.assertEqual(result["unknown_principal"], "0")
        self.assertEqual(result["total_planned"], "10")
        self.assertEqual(result["expected_one_win_one_loss_pnl"], "-1.00")
        self.assertTrue(result["expected_pnl_is_assumption"])
        self.assertTrue(result["manual_balance_only"])
        self.assertEqual(result["legs"][0]["target_expires_at"], NOW + 7 + 600)
        self.assertEqual(result["legs"][1]["target_expires_at"], NOW + 14 + 600)
        self.assertEqual(self.tester.active_exposure()["principal"], "10")
        self.assertTrue(self.brokers[0].closed)

    def test_first_rejection_never_sends_second_leg(self):
        self.responses = [{"status": "failed", "details": "fabricated rejection"}]
        result = self.run_plan()
        self.assertEqual(result["status"], "first_leg_failed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["legs"][1]["status"], "not_sent")
        self.assertEqual(result["accepted_principal"], "0")
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.tester.active_exposure()["count"], 0)

    def test_first_timeout_is_unknown_with_no_retry_or_second_leg(self):
        self.delay = 11
        self.responses = [TimeoutError("secret must not be emitted")]
        result = self.run_plan()
        self.assertEqual(result["status"], "first_leg_unknown")
        self.assertEqual(result["unknown_principal"], "5")
        self.assertEqual(result["accepted_principal"], "0")
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(result["needs_review"])
        self.assertNotIn("secret", result["legs"][0]["details"])
        self.assertEqual(result["legs"][0]["target_expires_at"], NOW + 11 + 600)

    def test_success_without_order_id_is_unknown_and_stops_second_leg(self):
        self.responses = [{"status": "submitted", "details": "success but no order id"}]
        result = self.run_plan()
        self.assertEqual(result["status"], "first_leg_unknown")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["accepted_principal"], "0")

    def test_second_failed_leaves_one_accepted_leg_and_needs_review(self):
        self.responses = [accepted("long-1"), {"status": "failed", "details": "rejected"}]
        result = self.run_plan()
        self.assertEqual(result["status"], "second_leg_failed")
        self.assertEqual(result["accepted_principal"], "5")
        self.assertEqual(result["unknown_principal"], "0")
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(result["needs_review"])
        self.assertEqual(self.tester.active_exposure()["principal"], "5")

    def test_second_unknown_never_compensates_or_retries(self):
        self.responses = [accepted("long-1"), {"status": "unknown", "details": "uncertain"}]
        result = self.run_plan()
        self.assertEqual(result["status"], "second_leg_unknown")
        self.assertEqual(result["accepted_principal"], "5")
        self.assertEqual(result["unknown_principal"], "5")
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(result["needs_review"])

    def test_duplicate_request_id_cannot_send_again_even_with_changed_plan(self):
        request_id = str(uuid.uuid4())
        self.run_plan(request_id=request_id)
        duplicate = self.run_plan(request_id=request_id,
                                  plan=TestPlan("ETHUSDT", 86400, "ONE_DAY", "0.85"))
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(duplicate["previous_status"], "completed_pair")
        self.assertEqual(duplicate["symbol"], "BTCUSDT")
        self.assertEqual(len(self.calls), 2)

    def test_active_pair_blocks_new_request_until_last_leg_expiry(self):
        self.delay = 5
        self.run_plan()
        self.assertEqual(self.run_plan()["status"], "blocked_active")
        self.assertEqual(len(self.calls), 2)
        self.now = NOW + 607
        self.assertEqual(self.tester.active_exposure()["count"], 1)
        self.assertEqual(self.run_plan()["status"], "blocked_active")
        self.now = NOW + 611
        self.assertEqual(self.tester.active_exposure()["count"], 0)
        self.assertEqual(self.run_plan()["status"], "completed_pair")
        self.assertEqual(len(self.calls), 4)

    def test_review_is_persistent_and_does_not_clear_active_positions(self):
        self.responses = [accepted("long-1"), {"status": "failed", "details": "rejected"}]
        result = self.run_plan()
        self.assertEqual(self.run_plan()["status"], "blocked_review")
        with self.assertRaises(ValueError):
            self.tester.mark_reviewed(result["request_id"])
        self.tester.mark_reviewed(result["request_id"], confirmed=True)
        self.assertEqual(self.tester.active_exposure()["count"], 1)
        self.assertEqual(self.run_plan()["status"], "blocked_active")
        self.now += 601
        self.responses = [accepted("long-2"), accepted("short-2")]
        self.assertEqual(self.run_plan()["status"], "completed_pair")

    def test_unknown_review_block_survives_restart_after_expiry(self):
        self.responses = [{"status": "unknown", "details": "uncertain"}]
        result = self.run_plan()
        self.tester.close()
        self.now += 601
        self.tester = PairTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.assertEqual(self.tester.active_exposure()["count"], 0)
        self.assertEqual(self.run_plan()["status"], "blocked_review")
        self.assertEqual(len(self.calls), 1)
        self.tester.mark_reviewed(result["request_id"], confirmed=True)

    def test_invalid_config_balance_confirmation_or_credentials_send_nothing(self):
        cases = [{"confirmed": False}, {"confirmed": 1}, {"manual_balance": "9.99"},
                 {"manual_balance": "NaN"}, {"manual_balance": "Infinity"},
                 {"plan": TestPlan("BTCUSDT", 600, "TEN_MINUTE", ".8", amount="10")},
                 {"plan": TestPlan("BTCUSDT", 600, "ONE_DAY", ".8")},
                 {"plan": TestPlan("BTCUSDT", 600, "", ".8")},
                 {"plan": TestPlan("BTCUSDT", 601, "TEN_MINUTE", ".8")},
                 {"plan": TestPlan("OTHER", 600, "TEN_MINUTE", ".8")},
                 {"plan": TestPlan("BTCUSDT", 600, "TEN_MINUTE", "NaN")},
                 {"request_id": "not-a-uuid"}]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(self.run_plan(**case)["status"], "rejected")
        self.credentials = {"ready": False}
        self.assertEqual(self.run_plan()["status"], "rejected")
        self.credentials = {"ready": True, "expired": True}
        self.assertEqual(self.run_plan()["status"], "rejected")
        self.assertFalse(self.calls)
        self.assertFalse(self.brokers)
        self.assertEqual(self.tester.history(), [])

    def test_all_four_explicit_durations_are_supported(self):
        for duration, increment in ((600, "TEN_MINUTE"), (1800, "THIRTY_MINUTE"),
                                    (3600, "ONE_HOUR"), (86400, "ONE_DAY")):
            with self.subTest(duration=duration):
                self.assertEqual(TestPlan("ETHUSDT", duration, increment, ".85").validate()["duration_seconds"], duration)

    def test_credentials_lost_between_legs_stops_before_second_request(self):
        check_count = 0
        def credential_status():
            nonlocal check_count
            check_count += 1
            return {"ready": check_count < 3}
        self.tester.credential_status = credential_status
        result = self.run_plan()
        self.assertEqual(result["status"], "second_leg_failed")
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(result["needs_review"])

    def test_interrupted_submit_is_not_changed_on_init_but_explicitly_recovers_unknown(self):
        self.responses = [KeyboardInterrupt()]
        request_id = str(uuid.uuid4())
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan(request_id=request_id)
        self.tester.close()
        self.now += 20
        self.tester = PairTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.assertEqual(self.tester.get(request_id)["legs"][0]["status"], "submitting")
        with self.assertRaises(ValueError):
            self.tester.recover_interrupted()
        recovered = self.tester.recover_interrupted(exclusive=True)
        self.assertEqual(recovered[0]["status"], "first_leg_unknown")
        self.assertEqual(recovered[0]["legs"][0]["target_expires_at"], NOW + 20 + 600)
        self.assertTrue(recovered[0]["needs_review"])
        self.assertEqual(self.run_plan(request_id=request_id)["status"], "duplicate")
        self.assertEqual(len(self.calls), 1)

    def test_interruption_between_legs_does_not_resume_short(self):
        checks = 0
        def credentials():
            nonlocal checks
            checks += 1
            if checks == 3:
                raise KeyboardInterrupt()
            return {"ready": True}
        self.tester.credential_status = credentials
        request_id = str(uuid.uuid4())
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan(request_id=request_id)
        recovered = self.tester.recover_interrupted(exclusive=True)[0]
        self.assertEqual(recovered["status"], "second_leg_failed")
        self.assertEqual(recovered["legs"][1]["status"], "not_sent")
        self.assertEqual(recovered["accepted_principal"], "5")
        self.assertTrue(recovered["needs_review"])
        self.assertEqual(len(self.calls), 1)

    def test_another_instance_cannot_duplicate_or_mutate_current_submit(self):
        entered, release = threading.Event(), threading.Event()
        def blocking_broker(order, amount):
            self.calls.append((order, amount))
            entered.set()
            self.assertTrue(release.wait(3))
            return {"status": "failed", "details": "fabricated refusal"}
        self.tester.broker_factory = lambda plan: blocking_broker
        request_id = str(uuid.uuid4())
        results = []
        thread = threading.Thread(target=lambda: results.append(self.run_plan(request_id=request_id)))
        thread.start()
        self.assertTrue(entered.wait(3))
        other = PairTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        try:
            self.assertEqual(other.get(request_id)["legs"][0]["status"], "submitting")
            duplicate = other.run(self.plan, "10", True, request_id)
            self.assertEqual(duplicate["status"], "duplicate")
            self.assertEqual(other.run(self.plan, "10", True, str(uuid.uuid4()))["status"], "blocked_active")
            self.assertEqual(other.get(request_id)["legs"][0]["status"], "submitting")
        finally:
            release.set()
            thread.join(3)
            other.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.calls), 1)

    def test_history_contains_plan_leg_and_review_fields(self):
        result = self.run_plan()
        rows = self.tester.history(limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["request_id"], result["request_id"])
        self.assertEqual(rows[0]["symbol"], "BTCUSDT")
        self.assertEqual(rows[0]["duration_seconds"], 600)
        self.assertEqual(rows[0]["payout_ratio"], "0.80")
        self.assertEqual(rows[0]["created_at"], NOW)


if __name__ == "__main__":
    unittest.main()
