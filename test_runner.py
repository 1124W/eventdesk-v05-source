"""Durable, user-confirmed two-leg tests. This module never queries balances.

The caller must pause automated trading and hold the application's single-instance
lock. A broker is injected, so tests of this module require no network or secrets.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

AMOUNT = Decimal("5")
TOTAL = Decimal("10")
DURATIONS = frozenset({600, 1800, 3600, 86400})
ACTIVE = ("submitting", "submitted", "unknown")


def _decimal(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label}必须是有效数值。") from None
    if not result.is_finite():
        raise ValueError(f"{label}必须是有限数值。")
    return result


def _text(value: Decimal) -> str:
    return format(value, "f")


def _safe_details(value: Any) -> str:
    result = str(value or "")[:300]
    if re.search(r"csrftoken|p20t|authorization|cookie|x-token", result, re.I):
        return "接口信息含登录字段，详情已隐藏。"
    return result


@dataclass(frozen=True)
class TestPlan:
    symbol: str = "BTCUSDT"
    duration_seconds: int = 1800
    time_increment: str = ""
    payout_ratio: Any = ""
    amount: Any = "5"

    def validate(self) -> dict:
        if not isinstance(self.symbol, str) or self.symbol not in {"BTCUSDT", "ETHUSDT"}:
            raise ValueError("测试仅支持 BTCUSDT / ETHUSDT。")
        if type(self.duration_seconds) is not int or self.duration_seconds not in DURATIONS:
            raise ValueError("测试周期仅支持 10 分钟、30 分钟、1 小时或 1 天。")
        if (not isinstance(self.time_increment, str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{2,39}", self.time_increment)):
            raise ValueError("必须显式填写并核对币安周期参数。")
        known = {"TEN_MINUTE": 600, "THIRTY_MINUTE": 1800, "ONE_HOUR": 3600, "ONE_DAY": 86400}
        if self.time_increment in known and known[self.time_increment] != self.duration_seconds:
            raise ValueError("币安周期参数与所选周期不一致。")
        if _decimal(self.amount, "每腿金额") != AMOUNT:
            raise ValueError("双向测试每腿金额固定为 5 U，总计划本金为 10 U。")
        payout = _decimal(self.payout_ratio, "币安净赔付率")
        if not 0 < payout <= 1:
            raise ValueError("币安净赔付率必须大于 0 且不超过 1。")
        return {"symbol": self.symbol, "duration_seconds": self.duration_seconds,
                "time_increment": self.time_increment, "payout_ratio": _text(payout), "amount": "5"}


@dataclass(frozen=True)
class TestOrder:
    symbol: str
    direction: str
    duration_seconds: int
    source_id: str
    opened_at: float

    @property
    def period_minutes(self) -> float:
        return self.duration_seconds / 60


class PairTester:
    def __init__(self, db_path: str | Path, broker_factory: Callable,
                 credential_status: Callable, clock: Callable[[], float] = time.time):
        self.broker_factory = broker_factory
        self.credential_status = credential_status
        self.clock = clock
        self._db_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self.db = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS pair_tests (
                request_id TEXT PRIMARY KEY, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                status TEXT NOT NULL, plan_json TEXT NOT NULL, manual_balance TEXT NOT NULL,
                details TEXT NOT NULL, needs_review INTEGER NOT NULL DEFAULT 0, reviewed_at REAL
            );
            CREATE TABLE IF NOT EXISTS test_legs (
                request_id TEXT NOT NULL, direction TEXT NOT NULL, amount TEXT NOT NULL,
                status TEXT NOT NULL, broker_order_id TEXT, details TEXT NOT NULL,
                started_at REAL, completed_at REAL, target_expires_at REAL,
                PRIMARY KEY (request_id,direction)
            );
        """)
        # Do not recover here: another instance could currently own a request.

    def close(self) -> None:
        with self._db_lock:
            self.db.close()

    def _now(self) -> float:
        now = self.clock()
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("本机时钟无效。")
        return float(now)

    def _credentials_ready(self) -> bool:
        try:
            status = self.credential_status()
            if not isinstance(status, dict) or status.get("expired") is True:
                return False
            return (status.get("ready") is True or status.get("valid_fields") is True
                    or (status.get("csrftoken_present") is True and status.get("p20t_present") is True))
        except Exception:
            return False

    @staticmethod
    def _rejected(status: str, details: str, request_id: str = "") -> dict:
        return {"request_id": request_id, "status": status, "details": details, "legs": [],
                "accepted_principal": "0", "unknown_principal": "0", "total_planned": "10",
                "manual_balance_only": True, "duplicate": False}

    def _exposure_locked(self, now: float) -> dict:
        rows = self.db.execute("""SELECT amount,target_expires_at FROM test_legs
            WHERE status IN ('submitting','submitted','unknown') AND target_expires_at>?""", (now,)).fetchall()
        return {"count": len(rows),
                "principal": _text(sum((Decimal(row["amount"]) for row in rows), Decimal("0"))),
                "latest_expiry": max((row["target_expires_at"] for row in rows), default=None)}

    def active_exposure(self) -> dict:
        with self._db_lock:
            return self._exposure_locked(self._now())

    def get(self, request_id: str) -> dict | None:
        with self._db_lock:
            row = self.db.execute("SELECT * FROM pair_tests WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result.update(json.loads(result.pop("plan_json")))
            result["legs"] = [dict(leg) for leg in self.db.execute("""SELECT * FROM test_legs WHERE request_id=?
                ORDER BY CASE direction WHEN 'LONG' THEN 0 ELSE 1 END""", (request_id,))]
        result["needs_review"] = bool(result["needs_review"])
        result["reviewed"] = result["reviewed_at"] is not None
        result["manual_balance_only"] = True
        result["duplicate"] = False
        result["total_planned"] = "10"
        result["accepted_principal"] = _text(sum(
            (Decimal(leg["amount"]) for leg in result["legs"] if leg["status"] == "submitted"), Decimal("0")))
        result["unknown_principal"] = _text(sum(
            (Decimal(leg["amount"]) for leg in result["legs"] if leg["status"] in {"submitting", "unknown"}), Decimal("0")))
        result["expected_one_win_one_loss_pnl"] = _text(AMOUNT * Decimal(result["payout_ratio"]) - AMOUNT)
        result["expected_pnl_is_assumption"] = True
        return result

    def history(self, limit: int = 10) -> list[dict]:
        with self._db_lock:
            ids = [row[0] for row in self.db.execute(
                "SELECT request_id FROM pair_tests ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),))]
            return [self.get(request_id) for request_id in ids]

    def _finish(self, request_id: str, status: str, details: str, needs_review: bool = False) -> dict:
        with self._db_lock, self.db:
            self.db.execute("""UPDATE pair_tests SET status=?,details=?,needs_review=?,updated_at=?
                WHERE request_id=?""", (status, details, int(needs_review), self._now(), request_id))
        return self.get(request_id)

    def _leg_result(self, request_id: str, direction: str, status: str, details: str,
                    duration: int, broker_id: str | None = None) -> None:
        now = self._now()
        expiry = now + duration if status in {"submitted", "unknown"} else None
        with self._db_lock, self.db:
            self.db.execute("""UPDATE test_legs SET status=?,details=?,broker_order_id=?,completed_at=?,
                target_expires_at=? WHERE request_id=? AND direction=?""",
                (status, _safe_details(details), broker_id, now, expiry, request_id, direction))

    def _perform_leg(self, broker: Any, plan: TestPlan, request_id: str, direction: str) -> str:
        if not self._credentials_ready():
            self._leg_result(request_id, direction, "failed", "凭证已不可用，本腿未发送。", plan.duration_seconds)
            return "failed"
        now = self._now()
        with self._db_lock, self.db:
            # A durable submitting marker must exist before any POST can leave.
            self.db.execute("""UPDATE test_legs SET status='submitting',started_at=?,target_expires_at=?,
                details='已持久登记，等待币安响应。' WHERE request_id=? AND direction=?""",
                (now, now + plan.duration_seconds, request_id, direction))
        source_order = TestOrder(plan.symbol, direction, plan.duration_seconds,
                                 f"pair-test:{request_id}:{direction}", now)
        try:
            submit = broker if callable(broker) else broker.submit
            response = submit(source_order, AMOUNT)
            if not isinstance(response, dict):
                raise ValueError("Unrecognized response")
            status = str(response.get("status", "unknown")).lower()
            if status not in {"submitted", "failed", "unknown"}:
                status = "unknown"
            broker_id = response.get("broker_order_id")
            if isinstance(broker_id, int) and not isinstance(broker_id, bool):
                broker_id = str(broker_id)
            valid_id = isinstance(broker_id, str) and re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", broker_id)
            details = _safe_details(response.get("details"))
            if status == "submitted" and not valid_id:
                status, broker_id = "unknown", None
                details = "响应未含可核验币安订单号；本腿结果待核实，不会继续或重试。"
            elif status != "submitted":
                broker_id = None
        except Exception as exc:
            status, broker_id = "unknown", None
            details = f"请求结果不确定（{type(exc).__name__}）；请核对币安，不自动重试。"
        self._leg_result(request_id, direction, status, details, plan.duration_seconds, broker_id)
        return status

    def run(self, plan: TestPlan, manual_balance: Any, confirmed: bool,
            request_id: str) -> dict:
        if not self._run_lock.acquire(blocking=False):
            return self._rejected("busy", "已有双向测试正在执行，不会另发请求。", str(request_id))
        try:
            try:
                request_id = str(uuid.UUID(str(request_id)))
                existing = self.get(request_id)
                if existing:
                    existing.update(duplicate=True, previous_status=existing["status"], status="duplicate")
                    return existing
                if confirmed is not True:
                    raise ValueError("需要用户亲自确认本次真实双向测试。")
                normalized = plan.validate()
                balance = _decimal(manual_balance, "手动核对的可用余额")
                if balance < TOTAL:
                    raise ValueError("手动核对的可用余额需至少为 10 U；程序未查询实际余额。")
                if not self._credentials_ready():
                    raise ValueError("本地登录凭证尚未就绪或已过期，未发送测试订单。")
            except (ValueError, TypeError, AttributeError) as exc:
                return self._rejected("rejected", _safe_details(str(exc)), str(request_id))
            now = self._now()
            with self._db_lock:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    existing = self.db.execute("SELECT 1 FROM pair_tests WHERE request_id=?", (request_id,)).fetchone()
                    if existing:
                        self.db.rollback()
                        result = self.get(request_id)
                        result.update(duplicate=True, previous_status=result["status"], status="duplicate")
                        return result
                    pending_review = self.db.execute("""SELECT request_id FROM pair_tests
                        WHERE needs_review=1 AND reviewed_at IS NULL LIMIT 1""").fetchone()
                    if pending_review:
                        self.db.rollback()
                        return self._rejected("blocked_review", "之前测试有单腿或不确定结果，需先到币安核对并手动标记已核对。", request_id)
                    running = self.db.execute("SELECT 1 FROM pair_tests WHERE status='running' LIMIT 1").fetchone()
                    if running or self._exposure_locked(now)["count"]:
                        self.db.rollback()
                        return self._rejected("blocked_active", "已有测试正在执行或测试腿尚未预计到期，不再新增双向测试。", request_id)
                    self.db.execute("""INSERT INTO pair_tests (request_id,created_at,updated_at,status,plan_json,
                        manual_balance,details) VALUES (?,?,?,'running',?,?,?)""",
                        (request_id, now, now, json.dumps(normalized, ensure_ascii=False), _text(balance),
                         "用户已确认：每腿 5 U，总计划本金 10 U；余额仅由用户手动核对。"))
                    for direction in ("LONG", "SHORT"):
                        self.db.execute("""INSERT INTO test_legs (request_id,direction,amount,status,details)
                            VALUES (?,?,'5','not_sent','尚未发送。')""", (request_id, direction))
                    self.db.commit()
                except BaseException:
                    self.db.rollback()
                    raise
            broker = None
            try:
                try:
                    broker = self.broker_factory(plan)
                except Exception as exc:
                    self._leg_result(request_id, "LONG", "failed",
                                     f"连接初始化失败（{type(exc).__name__}），未发送测试订单。", plan.duration_seconds)
                    return self._finish(request_id, "first_leg_failed", "第一腿未发送；第二腿不会发送。")
                first = self._perform_leg(broker, plan, request_id, "LONG")
                if first != "submitted":
                    return self._finish(request_id, f"first_leg_{first}",
                                        "第一腿未明确受理并返回订单号，第二腿未发送；不会重试。", first == "unknown")
                second = self._perform_leg(broker, plan, request_id, "SHORT")
                if second != "submitted":
                    return self._finish(request_id, f"second_leg_{second}",
                                        "第一腿已受理，第二腿未明确受理；可能留下单腿，请到币安核对，不自动补单或补偿。", True)
                return self._finish(request_id, "completed_pair",
                                    "两腿均返回受理订单号，共 10 U；实际成交与结算仍以币安为准，不保证只亏 1 U。")
            finally:
                closer = getattr(broker, "close", None)
                if closer is None:
                    closer = getattr(getattr(broker, "__self__", None), "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
        finally:
            self._run_lock.release()

    def mark_reviewed(self, request_id: str, confirmed: bool = False) -> dict:
        if confirmed is not True:
            raise ValueError("仅能在用户手动核对币安结果后标记已核对。")
        with self._db_lock, self.db:
            row = self.db.execute("SELECT status FROM pair_tests WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("未找到此测试。")
            if row["status"] == "running":
                raise ValueError("此测试仍在运行，不能标记核对完成。")
            self.db.execute("UPDATE pair_tests SET reviewed_at=?,updated_at=? WHERE request_id=?",
                            (self._now(), self._now(), request_id))
        # This marker does not close positions or clear the holding estimate.
        return self.get(request_id)

    def recover_interrupted(self, exclusive: bool = False) -> list[dict]:
        """Only call while holding the GUI single-instance lock, before tests start."""
        if exclusive is not True:
            raise ValueError("恢复需要应用独占访问且尚未开始测试。")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("当前测试仍在运行，不能恢复历史状态。")
        recovered = []
        try:
            with self._db_lock:
                ids = [row[0] for row in self.db.execute("SELECT request_id FROM pair_tests WHERE status='running'")]
            for request_id in ids:
                result = self.get(request_id)
                duration = result["duration_seconds"]
                for leg in result["legs"]:
                    if leg["status"] == "submitting":
                        self._leg_result(request_id, leg["direction"], "unknown",
                                         "应用在提交期间中断；需到币安核对，不续发、不重试。", duration)
                result = self.get(request_id)
                first, second = result["legs"]
                if first["status"] == "submitted" and second["status"] == "submitted":
                    recovered.append(self._finish(request_id, "completed_pair", "恢复到两腿均有受理订单号的记录；以币安结果为准。"))
                elif first["status"] == "submitted":
                    status = "second_leg_unknown" if second["status"] == "unknown" else "second_leg_failed"
                    recovered.append(self._finish(request_id, status, "应用中断后可能留下单腿；不自动补发第二腿。", True))
                elif first["status"] == "unknown":
                    recovered.append(self._finish(request_id, "first_leg_unknown", "第一腿结果待核实；第二腿不发送。", True))
                else:
                    recovered.append(self._finish(request_id, "first_leg_failed", "应用在明确受理第一腿前中断；未续发测试。"))
            return recovered
        finally:
            self._run_lock.release()
