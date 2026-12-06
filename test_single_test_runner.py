"""No network: independent-order receipts and legacy-review safety invariants."""
import json
import sqlite3
from contextlib import closing
import tempfile
import threading
import unittest
import uuid
from decimal import Decimal
from pathlib import Path

from single_test_runner import SinglePlan, SingleTester
from test_runner import PairTester, TestPlan

NOW = 1_796_097_600.0


def accepted(order_id="single-123"):
    return {"status": "submitted", "broker_order_id": order_id, "details": "fabricated acceptance",
            "receipt": {"stage": "response", "request_sent": True, "http_status": 200,
                        "api_success": True, "order_id_found": True,
                        "response_body": {"success": True, "data": {"orderId": order_id}}}}


class FakeBroker:
    def __init__(self, owner):
        self.owner, self.closed = owner, False

    def submit(self, order, amount):
        self.owner.calls.append((order, amount))
        self.owner.now += self.owner.delay
        response = self.owner.response
        if isinstance(response, BaseException):
            raise response
        return response

    def close(self):
        self.closed = True


class SingleTesterTests(unittest.TestCase):
    def hibt_plan(self, **updates):
        values = {"symbol": "BTCUSDT", "direction": "LONG", "duration_seconds": 600,
                  "time_increment": "10", "payout_ratio": ".8", "target_exchange": "hibt",
                  "direction_up": "1", "direction_down": "-1", "period_confidence": "user_confirmed"}
        values.update(updates)
        return SinglePlan(**values)

    def test_hibt_explicit_plan_retains_target_and_direction_mapping(self):
        plans = []
        def factory(plan):
            plans.append(plan)
            return self.factory(plan)
        self.tester.broker_factory = factory
        result = self.run_one(plan=self.hibt_plan())
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["target_exchange"], "hibt")
        self.assertEqual(self.calls[0][0].target_exchange, "hibt")
        self.assertEqual({"LONG":plans[0].direction_up,"SHORT":plans[0].direction_down}, {"LONG":"1","SHORT":"-1"})
        self.assertEqual(self.tester.history()[0]["target_exchange"], "hibt")
        self.assertEqual(result["period_confidence"], "user_confirmed")

    def test_hibt_requires_explicit_numeric_period_distinct_directions_and_confirmation(self):
        invalid = [self.hibt_plan(time_increment="TEN_MINUTE"), self.hibt_plan(time_increment=""),
                   self.hibt_plan(time_increment="0"), self.hibt_plan(time_increment="-1"),
                   self.hibt_plan(direction_up=""), self.hibt_plan(direction_down="SHORT"),
                   self.hibt_plan(direction_up="01",direction_down="+1"),
                   self.hibt_plan(direction_up="+1"),self.hibt_plan(direction_up="-0"),
                   self.hibt_plan(direction_up="00"),self.hibt_plan(time_increment="010"),
                   self.hibt_plan(time_increment="00001"),self.hibt_plan(time_increment="86401"),
                   self.hibt_plan(direction_down="1001"), self.hibt_plan(period_confidence="example"),
                   self.hibt_plan(duration_seconds=3600),self.hibt_plan(target_exchange="invalid")]
        for plan in invalid:
            with self.subTest(plan=plan):
                self.assertEqual(self.run_one(plan=plan)["status"], "rejected")
        self.assertFalse(self.calls)
        normalized=self.hibt_plan(duration_seconds=1800,time_increment="30",direction_up="0",direction_down="2").validate()
        self.assertEqual(normalized["target_exchange"], "hibt")
        self.assertEqual(normalized["direction_up"], "0")

    def test_hibt_receipt_keeps_only_safe_platform_payload_and_hides_v(self):
        self.response = accepted()
        self.response["receipt"].update({"target":"hibt", "request_payload": {
            "amount":"5","direction":1,"symbol":"btc_usdt","timeUnit":10,"langCode":"zh_CN",
            "v":"PRIVATE_V_SECRET","payoutRatio":".8","cookie":"PRIVATE_COOKIE"},
            "response_body":{"data":{"v":"PRIVATE_V_SECRET","orderId":"ok-123"}}})
        result=self.run_one(plan=self.hibt_plan())
        receipt=result["receipt"]
        self.assertEqual(receipt["target"],"hibt")
        self.assertEqual(set(receipt["request_payload"]),{"amount","direction","symbol","timeUnit","langCode"})
        self.assertEqual(receipt["response_body"]["data"]["v"],"[已隐藏]")
        self.assertNotIn("PRIVATE_",json.dumps(result))

    def test_unknown_review_and_uuid_dedup_are_global_across_targets(self):
        self.response={"status":"unknown","details":"uncertain"}
        request_id=str(uuid.uuid4())
        first=self.run_one(plan=self.hibt_plan(),request_id=request_id)
        self.assertEqual(first["target_exchange"],"hibt")
        duplicate=self.run_one(request_id=request_id)
        self.assertEqual(duplicate["status"],"duplicate")
        self.assertEqual(duplicate["target_exchange"],"hibt")
        blocked=self.run_one()
        self.assertEqual(blocked["status"],"blocked_review")
        self.assertEqual(blocked["target_exchange"],"binance")
        self.assertEqual(len(self.calls),1)

    def test_v04_single_history_migrates_column_and_plan_target_without_status_change(self):
        result=self.run_one()
        self.tester.close()
        with closing(sqlite3.connect(self.path)) as legacy, legacy:
            old_plan=json.loads(legacy.execute("SELECT plan_json FROM single_tests WHERE request_id=?",(result["request_id"],)).fetchone()[0])
            old_plan.pop("target_exchange")
            legacy.execute("UPDATE single_tests SET plan_json=? WHERE request_id=?",(json.dumps(old_plan),result["request_id"]))
            legacy.execute("ALTER TABLE single_tests DROP COLUMN target_exchange")
        self.tester=SingleTester(self.path,self.factory,lambda:self.credentials,clock=lambda:self.now)
        migrated=self.tester.get(result["request_id"])
        self.assertEqual(migrated["target_exchange"],"binance")
        self.assertEqual(migrated["status"],"submitted")
        stored=json.loads(self.tester.db.execute("SELECT plan_json FROM single_tests WHERE request_id=?",(result["request_id"],)).fetchone()[0])
        self.assertEqual(stored["target_exchange"],"binance")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "pair_tests.sqlite3"
        self.now, self.delay = NOW, 0
        self.calls, self.brokers = [], []
        self.response = accepted()
        self.credentials = {"ready": True, "expired": False}
        self.plan = SinglePlan("BTCUSDT", "LONG", 600, "TEN_MINUTE", ".80")
        self.tester = SingleTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)

    def factory(self, plan):
        broker = FakeBroker(self)
        self.brokers.append(broker)
        return broker

    def run_one(self, **kwargs):
        return self.tester.run(kwargs.pop("plan", self.plan), kwargs.pop("manual_balance", "5"),
                               kwargs.pop("confirmed", True), kwargs.pop("request_id", str(uuid.uuid4())), **kwargs)

    def tearDown(self):
        self.tester.close()
        self.temp.cleanup()

    def test_long_button_sends_exactly_one_five_u_long(self):
        result = self.run_one()
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0].direction, "LONG")
        self.assertEqual(self.calls[0][1], Decimal("5"))
        self.assertEqual(result["accepted_principal"], "5")
        self.assertEqual(result["total_planned"], "5")
        self.assertTrue(result["manual_balance_only"])
        self.assertTrue(self.brokers[0].closed)

    def test_short_button_sends_exactly_one_five_u_short(self):
        result = self.run_one(plan=SinglePlan("ETHUSDT", "SHORT", 600, "TEN_MINUTE", ".80"))
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0].direction, "SHORT")
        self.assertEqual(self.calls[0][0].symbol, "ETHUSDT")

    def test_known_accepted_active_order_does_not_force_wait_for_independent_opposite(self):
        self.run_one()
        self.assertEqual(self.tester.active_exposure()["count"], 1)
        self.response = accepted("short-456")
        result = self.run_one(plan=SinglePlan("BTCUSDT", "SHORT", 600, "TEN_MINUTE", ".80"), manual_balance="5")
        self.assertEqual(result["status"], "submitted")
        self.assertEqual([call[0].direction for call in self.calls], ["LONG", "SHORT"])
        self.assertEqual(self.tester.active_exposure()["principal"], "10")

    def test_success_without_order_id_remains_unknown_but_retains_api_receipt(self):
        self.response = {"status": "unknown", "details": "success without order id",
                         "receipt": {"stage": "response", "http_status": 200, "api_success": True,
                                     "api_code": "000000", "order_id_found": False,
                                     "response_body": {"success": True, "data": {}}}}
        result = self.run_one()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["receipt"]["http_status"], 200)
        self.assertTrue(result["receipt"]["api_success"])
        self.assertEqual(result["unknown_principal"], "5")
        self.assertEqual(result["accepted_principal"], "0")
        self.assertTrue(result["needs_review"])
        self.assertEqual(len(self.calls), 1)

    def test_submitted_without_order_id_is_reclassified_unknown_and_never_followed(self):
        self.response = {"status": "submitted", "details": "not enough evidence"}
        result = self.run_one()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.run_one()["status"], "blocked_review")
        self.assertEqual(len(self.calls), 1)

    def test_unknown_requires_review_and_review_does_not_clear_existing_exposure(self):
        self.response = {"status": "unknown", "details": "fabricated uncertainty"}
        original = self.run_one()
        self.assertEqual(self.run_one()["status"], "blocked_review")
        with self.assertRaises(ValueError):
            self.tester.mark_reviewed(original["request_id"])
        reviewed = self.tester.mark_reviewed(original["request_id"], confirmed=True)
        self.assertEqual(reviewed["status"], "unknown")
        self.assertTrue(reviewed["reviewed"])
        self.assertEqual(self.tester.active_exposure()["principal"], "5")
        self.response = accepted("independent-short")
        self.assertEqual(self.run_one(plan=SinglePlan(direction="SHORT", payout_ratio=".8"))["status"], "submitted")
        self.assertEqual(len(self.calls), 2)

    def test_duplicate_uuid_never_sends_another_order_or_changes_direction(self):
        request_id = str(uuid.uuid4())
        self.run_one(request_id=request_id)
        result = self.run_one(request_id=request_id, plan=SinglePlan(direction="SHORT", payout_ratio=".8"))
        self.assertEqual(result["status"], "duplicate")
        self.assertEqual(result["previous_status"], "submitted")
        self.assertEqual(result["direction"], "LONG")
        self.assertEqual(len(self.calls), 1)

    def test_each_new_request_requires_fresh_confirmation_and_at_least_five_manual_balance(self):
        self.run_one()
        for kwargs in ({"confirmed": False}, {"confirmed": 1}, {"manual_balance": "4.99"},
                       {"manual_balance": "NaN"}, {"manual_balance": "Infinity"}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.run_one(**kwargs)["status"], "rejected")
        self.assertEqual(len(self.calls), 1)

    def test_fixed_amount_and_explicit_inferred_period_are_validated(self):
        for plan in (SinglePlan(payout_ratio=".8", amount="10"),
                     SinglePlan(direction="BUY", payout_ratio=".8"),
                     SinglePlan(duration_seconds=1800, time_increment="TEN_MINUTE", payout_ratio=".8", period_confidence="inferred"),
                     SinglePlan(duration_seconds=1800, time_increment="THIRTY_MINUTE", payout_ratio=".8"),
                     SinglePlan(payout_ratio="NaN"), SinglePlan(payout_ratio="1.1")):
            with self.subTest(plan=plan):
                self.assertEqual(self.run_one(plan=plan)["status"], "rejected")
        self.assertFalse(self.calls)
        result = self.run_one(plan=SinglePlan("BTCUSDT", "SHORT", 1800, "THIRTY_MINUTE", ".8", period_confidence="inferred"))
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["period_confidence"], "inferred")
        self.assertEqual(self.calls[0][0].period_minutes, 30)

    def test_credentials_are_checked_before_claim_and_again_before_submission(self):
        self.credentials = {"ready": True, "expired": True}
        self.assertEqual(self.run_one()["status"], "rejected")
        self.assertFalse(self.brokers)
        count = 0
        def status():
            nonlocal count
            count += 1
            return {"ready": count == 1}
        self.tester.credential_status = status
        result = self.run_one()
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["receipt"]["request_sent"])
        self.assertFalse(self.calls)

    def test_timeout_has_one_call_and_conservative_response_completion_expiry(self):
        self.delay = 17
        self.response = TimeoutError("csrftoken=must-not-leak")
        result = self.run_one()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["target_expires_at"], NOW + 17 + 600)
        self.assertEqual(result["receipt"]["exception_type"], "TimeoutError")
        self.assertNotIn("must-not-leak", json.dumps(result))
        self.assertEqual(len(self.calls), 1)

    def test_receipt_is_persisted_with_headers_secrets_and_extra_payload_removed(self):
        self.response = accepted()
        self.response["receipt"].update({
            "headers": {"authorization": "private-header"},
            "request_payload": {"symbolName": "BTCUSDT", "direction": "LONG", "orderAmount": "5", "p20t": "private"},
            "response_body": {"token": "private-token", "result": {"orderId": "single-123", "password": "private-password"}},
        })
        result = self.run_one()
        receipt = result["receipt"]
        self.assertNotIn("headers", receipt)
        self.assertNotIn("p20t", receipt["request_payload"])
        self.assertEqual(receipt["response_body"]["token"], "[已隐藏]")
        self.assertNotIn("private", json.dumps(receipt))
        self.assertEqual(self.tester.history()[0]["receipt"], receipt)
        self.assertEqual(self.tester.get(result["request_id"])["receipt"], receipt)

    def test_adapter_transport_and_decode_flags_are_persisted_without_hiding_safe_error_code(self):
        self.response = {"status": "unknown", "details": "fabricated transport uncertainty",
                         "receipt": {"stage": "transport", "request_attempted": True,
                                     "request_sent": None, "response_decoded": False,
                                     "transport_error": "ReadTimeout", "api_code": "INVALID_CSRF_TOKEN"}}
        result = self.run_one()
        receipt = result["receipt"]
        self.assertIs(receipt["request_attempted"], True)
        self.assertIsNone(receipt["request_sent"])
        self.assertIs(receipt["response_decoded"], False)
        self.assertEqual(receipt["transport_error"], "ReadTimeout")
        self.assertEqual(receipt["api_code"], "INVALID_CSRF_TOKEN")
        self.tester.close()
        self.tester = SingleTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.assertEqual(self.tester.get(result["request_id"])["receipt"], receipt)

    def test_unknown_review_requirement_survives_restart_and_expiry(self):
        self.response = {"status": "unknown", "details": "uncertain"}
        self.run_one()
        self.tester.close()
        self.now += 601
        self.tester = SingleTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.assertEqual(self.tester.active_exposure()["count"], 0)
        self.assertEqual(self.run_one()["status"], "blocked_review")
        self.assertEqual(len(self.calls), 1)

    def test_legacy_pair_unknown_blocks_until_explicit_review_without_rewriting_old_status(self):
        pair = PairTester(self.path, lambda plan: lambda order, amount: {"status": "unknown", "details": "legacy uncertainty"},
                          lambda: {"ready": True}, clock=lambda: self.now)
        try:
            prior = pair.run(TestPlan("BTCUSDT", 600, "TEN_MINUTE", ".8"), "10", True, str(uuid.uuid4()))
            self.assertEqual(self.run_one()["status"], "blocked_review")
            self.assertFalse(self.calls)
            pair.mark_reviewed(prior["request_id"], confirmed=True)
            self.assertEqual(self.run_one()["status"], "submitted")
            self.assertEqual(pair.get(prior["request_id"])["status"], "first_leg_unknown")
            self.assertEqual(pair.active_exposure()["principal"], "5")
        finally:
            pair.close()

    def test_legacy_running_pair_blocks_independent_order(self):
        pair = PairTester(self.path, lambda plan: lambda order, amount: (_ for _ in ()).throw(KeyboardInterrupt()),
                          lambda: {"ready": True}, clock=lambda: self.now)
        try:
            with self.assertRaises(KeyboardInterrupt):
                pair.run(TestPlan("BTCUSDT", 600, "TEN_MINUTE", ".8"), "10", True, str(uuid.uuid4()))
            self.assertEqual(self.run_one()["status"], "blocked_running")
            self.assertFalse(self.calls)
        finally:
            pair.close()

    def test_inflight_single_is_not_mutated_on_init_and_blocks_a_second_instance(self):
        entered, release = threading.Event(), threading.Event()
        def block(order, amount):
            self.calls.append((order, amount))
            entered.set()
            self.assertTrue(release.wait(3))
            return accepted()
        self.tester.broker_factory = lambda plan: block
        request_id = str(uuid.uuid4())
        thread = threading.Thread(target=lambda: self.run_one(request_id=request_id))
        thread.start()
        self.assertTrue(entered.wait(3))
        other = SingleTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        try:
            self.assertEqual(other.get(request_id)["status"], "submitting")
            result = other.run(self.plan, "5", True, str(uuid.uuid4()))
            self.assertEqual(result["status"], "blocked_running")
            self.assertEqual(other.get(request_id)["status"], "submitting")
        finally:
            release.set()
            thread.join(3)
            other.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.calls), 1)

    def test_interrupted_submission_recovers_unknown_without_resending(self):
        self.response = KeyboardInterrupt()
        request_id = str(uuid.uuid4())
        with self.assertRaises(KeyboardInterrupt):
            self.run_one(request_id=request_id)
        self.tester.close()
        self.now += 12
        self.tester = SingleTester(self.path, self.factory, lambda: self.credentials, clock=lambda: self.now)
        self.assertEqual(self.tester.get(request_id)["status"], "submitting")
        with self.assertRaises(ValueError):
            self.tester.recover_interrupted()
        result = self.tester.recover_interrupted(exclusive=True)[0]
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["target_expires_at"], NOW + 12 + 600)
        self.assertEqual(self.run_one(request_id=request_id)["status"], "duplicate")
        self.assertEqual(len(self.calls), 1)

    def test_interrupted_factory_is_known_unsent_and_recovers_failed(self):
        def interrupted(plan):
            raise KeyboardInterrupt()
        self.tester.broker_factory = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.run_one()
        result = self.tester.recover_interrupted(exclusive=True)[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["receipt"]["request_sent"])
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.tester.active_exposure()["count"], 0)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
