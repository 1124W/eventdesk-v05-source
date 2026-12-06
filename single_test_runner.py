"""One user-confirmed 5 U order per invocation, with durable local receipts.

No balance query, automatic opposite order, compensation, or retry lives here.
The UI must pause automation and wait for in-flight requests before calling run.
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
DURATIONS = frozenset({600, 1800, 3600, 86400})
RECEIPT_FIELDS = frozenset({"stage", "request_attempted", "request_sent", "http_status", "api_success", "api_code",
                            "received_at", "response_shape", "response_body", "request_payload",
                            "response_decoded", "order_id_found", "exception_type", "transport_error", "target"})
HIBT_PAYLOAD_FIELDS = frozenset({"amount", "direction", "symbol", "timeUnit", "langCode"})
PAYLOAD_FIELDS = frozenset({"orderAmount", "timeIncrements", "symbolName", "payoutRatio", "direction",
                            "amount", "symbol", "timeUnit", "langCode"})
PRIVATE_KEY = re.compile(r"token|cookie|authorization|password|secret|credential|session|csrf|api.?key|^v$", re.I)
PRIVATE_VALUE = re.compile(r"\b(?:web|app)\.[0-9]+\.[A-Za-z0-9_-]+|(?:csrftoken|p20t|x-token)\s*[:=]", re.I)


def decimal_value(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label}必须是有效数值。") from None
    if not result.is_finite():
        raise ValueError(f"{label}必须是有限数值。")
    return result


def safe_text(value: Any, limit: int = 400) -> str:
    text = str(value or "")
    if PRIVATE_VALUE.search(text) or re.search(r"csrftoken|p20t|authorization|cookie|x-token", text, re.I):
        return "[含登录字段，已隐藏]"
    return text[:limit]


def _safe_tree(value: Any, depth: int = 0) -> Any:
    if depth > 5:
        return "[超过显示深度]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if value.bit_length() < 1024 else "[超大整数已省略]"
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return safe_text(value, 1500)
    if isinstance(value, dict):
        output = {}
        for key, item in list(value.items())[:30]:
            key = str(key)[:100]
            output[key] = "[已隐藏]" if PRIVATE_KEY.search(key) else _safe_tree(item, depth + 1)
        return output
    if isinstance(value, (list, tuple)):
        return [_safe_tree(item, depth + 1) for item in value[:30]]
    return "[不支持的字段类型]"


def safe_receipt(value: Any) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in RECEIPT_FIELDS:
        if key not in value:
            continue
        item = value[key]
        if key == "request_payload":
            allowed = HIBT_PAYLOAD_FIELDS if value.get("target") == "hibt" else PAYLOAD_FIELDS
            item = {k: v for k, v in item.items() if k in allowed} if isinstance(item, dict) else None
        result[key] = _safe_tree(item)
    if len(json.dumps(result, ensure_ascii=False)) > 32768:
        result["response_body"] = "[回执过长，响应正文已省略]"
        result["response_shape"] = "[回执过长，仅保留摘要]"
    return result


@dataclass(frozen=True)
class SinglePlan:
    symbol: str = "BTCUSDT"
    direction: str = "LONG"
    duration_seconds: int = 600
    time_increment: str = "TEN_MINUTE"
    payout_ratio: Any = ""
    amount: Any = "5"
    period_confidence: str = "example"
    target_exchange: str = "binance"
    direction_up: str = ""
    direction_down: str = ""

    def validate(self) -> dict:
        if not isinstance(self.symbol, str) or self.symbol not in {"BTCUSDT", "ETHUSDT"}:
            raise ValueError("仅支持 BTCUSDT / ETHUSDT。")
        if not isinstance(self.direction, str) or self.direction not in {"LONG", "SHORT"}:
            raise ValueError("必须明确选择 LONG 或 SHORT。")
        if not isinstance(self.target_exchange, str) or self.target_exchange not in {"binance", "hibt"}:
            raise ValueError("目标平台必须是 binance 或 hibt。")
        if type(self.duration_seconds) is not int or self.duration_seconds not in DURATIONS:
            raise ValueError("仅支持 10 分钟、30 分钟、1 小时或 1 天。")
        if self.target_exchange == "binance" and (not isinstance(self.time_increment, str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{2,39}", self.time_increment)):
            raise ValueError("需要显式核对币安周期参数。")
        known = {"TEN_MINUTE": 600, "THIRTY_MINUTE": 1800, "ONE_HOUR": 3600, "ONE_DAY": 86400}
        if self.target_exchange == "binance" and self.time_increment in known and known[self.time_increment] != self.duration_seconds:
            raise ValueError("所选周期与接口参数不一致。")
        if (not isinstance(self.period_confidence, str)
                or self.period_confidence not in {"example", "inferred", "user_confirmed"}):
            raise ValueError("周期参数依据必须标记为 example、inferred 或 user_confirmed。")
        if self.target_exchange == "binance" and self.period_confidence == "user_confirmed":
            raise ValueError("币安周期参数仍须标记原示例 example 或推测 inferred。")
        if self.target_exchange == "binance" and self.period_confidence == "example" and (self.duration_seconds != 600 or self.time_increment != "TEN_MINUTE"):
            raise ValueError("仅 10 分钟 TEN_MINUTE 来自上游示例，其它周期需标记为 inferred 并由用户核对。")
        if self.target_exchange == "hibt":
            if self.duration_seconds not in {600, 1800}:
                raise ValueError("HiBT 独立测试仅支持 10 分钟或 30 分钟。")
            if (not isinstance(self.time_increment, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", self.time_increment)
                    or not 0 < int(self.time_increment) <= 86400):
                raise ValueError("HiBT timeUnit 需要用户显式填写正整数参数，不预设其周期已证实。")
            if self.period_confidence != "user_confirmed":
                raise ValueError("HiBT 周期与方向参数需要用户核对并标记 user_confirmed。")
            for value in (self.direction_up, self.direction_down):
                if (not isinstance(value, str) or not re.fullmatch(r"(?:0|-?[1-9][0-9]{0,3})", value)
                        or not -1000 <= int(value) <= 1000):
                    raise ValueError("HiBT 买涨与买跌参数必须显式填写为有符号或无符号小整数。")
            if int(self.direction_up) == int(self.direction_down):
                raise ValueError("HiBT 买涨与买跌参数必须不同。")
        if decimal_value(self.amount, "金额") != AMOUNT:
            raise ValueError("独立测试每次仅提交一笔固定 5 U 订单。")
        payout = decimal_value(self.payout_ratio, "净赔付率")
        if not 0 < payout <= 1:
            raise ValueError("净赔付率必须大于 0 且不超过 1。")
        return {"symbol": self.symbol, "direction": self.direction, "duration_seconds": self.duration_seconds,
                "time_increment": self.time_increment, "payout_ratio": format(payout, "f"), "amount": "5",
                "period_confidence": self.period_confidence, "target_exchange": self.target_exchange,
                "direction_up": self.direction_up, "direction_down": self.direction_down}


@dataclass(frozen=True)
class SingleOrder:
    symbol: str
    direction: str
    duration_seconds: int
    source_id: str
    opened_at: float
    target_exchange: str = "binance"

    @property
    def period_minutes(self) -> float:
        return self.duration_seconds / 60


class SingleTester:
    def __init__(self, db_path: str | Path, broker_factory: Callable,
                 credential_status: Callable, clock: Callable[[], float] = time.time):
        self.broker_factory, self.credential_status, self.clock = broker_factory, credential_status, clock
        self._db_lock, self._run_lock = threading.RLock(), threading.Lock()
        self.db = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS single_tests (
            request_id TEXT PRIMARY KEY, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            status TEXT NOT NULL, plan_json TEXT NOT NULL, manual_balance TEXT NOT NULL,
            details TEXT NOT NULL, broker_order_id TEXT, receipt_json TEXT NOT NULL DEFAULT '{}',
            started_at REAL, completed_at REAL, target_expires_at REAL,
            needs_review INTEGER NOT NULL DEFAULT 0, reviewed_at REAL,
            target_exchange TEXT NOT NULL DEFAULT 'binance')""")
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(single_tests)")}
        if "target_exchange" not in columns:
            self.db.execute("ALTER TABLE single_tests ADD COLUMN target_exchange TEXT NOT NULL DEFAULT 'binance'")
        # Metadata-only migration; never recover or alter a potentially live status here.
        for row in self.db.execute("SELECT request_id,plan_json,target_exchange FROM single_tests").fetchall():
            plan_data = json.loads(row["plan_json"])
            if "target_exchange" not in plan_data:
                plan_data["target_exchange"] = row["target_exchange"]
                self.db.execute("UPDATE single_tests SET plan_json=? WHERE request_id=? AND plan_json=?",
                    (json.dumps(plan_data, ensure_ascii=False), row["request_id"], row["plan_json"]))
        self.db.commit()
        # Never mutate a potentially live request during construction.

    def close(self) -> None:
        with self._db_lock:
            self.db.close()

    def _now(self) -> float:
        value = self.clock()
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("本机时钟无效。")
        return float(value)

    def _credentials_ready(self) -> bool:
        try:
            state = self.credential_status()
            if not isinstance(state, dict) or state.get("expired") is True:
                return False
            return (state.get("ready") is True or state.get("valid_fields") is True
                    or (state.get("csrftoken_present") is True and state.get("p20t_present") is True))
        except Exception:
            return False

    @staticmethod
    def _rejected(status: str, details: str, request_id: str = "", target_exchange: str = "binance") -> dict:
        return {"request_id": request_id, "status": status, "details": details, "receipt": {},
                "target_exchange": target_exchange,
                "accepted_principal": "0", "unknown_principal": "0", "total_planned": "5",
                "manual_balance_only": True, "duplicate": False}

    def get(self, request_id: str) -> dict | None:
        with self._db_lock:
            row = self.db.execute("SELECT * FROM single_tests WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result.update(json.loads(result.pop("plan_json")))
        result["target_exchange"] = row["target_exchange"]
        result["receipt"] = json.loads(result.pop("receipt_json"))
        result["needs_review"] = bool(result["needs_review"])
        result["reviewed"] = result["reviewed_at"] is not None
        result["accepted_principal"] = "5" if result["status"] == "submitted" else "0"
        result["unknown_principal"] = "5" if result["status"] in {"submitting", "unknown"} else "0"
        result.update(total_planned="5", manual_balance_only=True, duplicate=False)
        return result

    def history(self, limit: int = 10) -> list[dict]:
        with self._db_lock:
            ids = [row[0] for row in self.db.execute(
                "SELECT request_id FROM single_tests ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),))]
            return [self.get(request_id) for request_id in ids]

    def active_exposure(self) -> dict:
        with self._db_lock:
            rows = self.db.execute("""SELECT target_expires_at FROM single_tests
                WHERE status IN ('submitting','submitted','unknown') AND target_expires_at>?""",
                                   (self._now(),)).fetchall()
        return {"count": len(rows), "principal": str(5 * len(rows)),
                "latest_expiry": max((row[0] for row in rows), default=None)}

    def _legacy_blocker(self) -> tuple[str, str] | None:
        exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pair_tests'").fetchone()
        if not exists:
            return None
        if self.db.execute("SELECT 1 FROM pair_tests WHERE status='running' LIMIT 1").fetchone():
            return "blocked_running", "旧双向测试仍有进行中记录，需先核对并恢复其状态。"
        if self.db.execute("SELECT 1 FROM pair_tests WHERE needs_review=1 AND reviewed_at IS NULL LIMIT 1").fetchone():
            return "blocked_review", "旧双向测试有未核实结果；请先在记录标记的目标平台核对并手动标记，不推定其成功。"
        return None

    def _finish(self, request_id: str, status: str, details: str, duration: int,
                broker_id: str | None = None, receipt: dict | None = None) -> dict:
        now = self._now()
        expiry = now + duration if status in {"submitted", "unknown"} else None
        with self._db_lock, self.db:
            self.db.execute("""UPDATE single_tests SET status=?,details=?,broker_order_id=?,receipt_json=?,
                completed_at=?,updated_at=?,target_expires_at=?,needs_review=? WHERE request_id=?""",
                (status, safe_text(details), broker_id, json.dumps(safe_receipt(receipt), ensure_ascii=False),
                 now, now, expiry, int(status == "unknown"), request_id))
        return self.get(request_id)

    def run(self, plan: SinglePlan, manual_balance: Any, confirmed: bool, request_id: str) -> dict:
        target = getattr(plan, "target_exchange", "binance")
        target = target if isinstance(target, str) and target in {"binance", "hibt"} else "binance"
        if not self._run_lock.acquire(blocking=False):
            return self._rejected("busy", "已有请求正在提交，不并发发送另一笔。", str(request_id), target)
        try:
            try:
                request_id = str(uuid.UUID(str(request_id)))
                existing = self.get(request_id)
                if existing:
                    existing.update(duplicate=True, previous_status=existing["status"], status="duplicate")
                    return existing
                if confirmed is not True:
                    raise ValueError("需要用户亲自确认本次独立 5 U 真实订单。")
                normalized = plan.validate()
                balance = decimal_value(manual_balance, "手动核对的可用余额")
                if balance < AMOUNT:
                    raise ValueError("本次需重新手动核对至少 5 U 可用余额；程序未查询余额。")
                if not self._credentials_ready():
                    raise ValueError("本地凭证尚未就绪或已过期，未发送订单。")
            except (ValueError, TypeError, AttributeError) as exc:
                return self._rejected("rejected", safe_text(exc), str(request_id), target)
            now = self._now()
            with self._db_lock:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    existing = self.db.execute("SELECT 1 FROM single_tests WHERE request_id=?", (request_id,)).fetchone()
                    if existing:
                        self.db.rollback()
                        result = self.get(request_id)
                        result.update(duplicate=True, previous_status=result["status"], status="duplicate")
                        return result
                    blocker = self._legacy_blocker()
                    if blocker is None and self.db.execute("""SELECT 1 FROM single_tests
                        WHERE needs_review=1 AND reviewed_at IS NULL LIMIT 1""").fetchone():
                        blocker = "blocked_review", "有结果未知的独立测试尚未核实；不自动重试，请先在记录标记的目标平台核对。"
                    if blocker is None and self.db.execute("""SELECT 1 FROM single_tests
                        WHERE status IN ('running','submitting') LIMIT 1""").fetchone():
                        blocker = "blocked_running", "已有独立请求正在提交或尚未恢复状态，当前不并发新增请求。"
                    if blocker:
                        self.db.rollback()
                        return self._rejected(*blocker, request_id, target)
                    self.db.execute("""INSERT INTO single_tests
                        (request_id,created_at,updated_at,status,plan_json,manual_balance,details,target_exchange)
                        VALUES (?,?,?,'running',?,?,?,?)""",
                        (request_id, now, now, json.dumps(normalized, ensure_ascii=False), format(balance, "f"),
                         "用户已确认本次一笔 5 U 订单；余额由用户手动核对，不会自动提交另一方向。", target))
                    self.db.commit()
                except BaseException:
                    self.db.rollback()
                    raise
            broker = None
            try:
                try:
                    broker = self.broker_factory(plan)
                except Exception as exc:
                    return self._finish(request_id, "failed", f"连接初始化失败（{type(exc).__name__}）；未发送订单。",
                                        plan.duration_seconds, receipt={"stage": "factory", "request_sent": False,
                                                                       "exception_type": type(exc).__name__})
                if not self._credentials_ready():
                    return self._finish(request_id, "failed", "凭证已不可用，本次未发送订单。", plan.duration_seconds,
                                        receipt={"stage": "credentials", "request_sent": False})
                started_at = self._now()
                with self._db_lock, self.db:
                    self.db.execute("""UPDATE single_tests SET status='submitting',started_at=?,updated_at=?,
                        target_expires_at=?,details='已持久登记，等待本次唯一请求的回执。' WHERE request_id=?""",
                        (started_at, started_at, started_at + plan.duration_seconds, request_id))
                order = SingleOrder(plan.symbol, plan.direction, plan.duration_seconds,
                                    f"single-test:{request_id}", started_at, target)
                try:
                    submit = broker if callable(broker) else broker.submit
                    response = submit(order, AMOUNT)  # The only broker invocation in this runner.
                    if not isinstance(response, dict):
                        raise ValueError("Unrecognized broker response")
                    status = str(response.get("status", "unknown")).lower()
                    if status not in {"submitted", "failed", "unknown"}:
                        status = "unknown"
                    receipt = safe_receipt(response.get("receipt"))
                    details = safe_text(response.get("details"))
                    broker_id = response.get("broker_order_id")
                    if isinstance(broker_id, int) and not isinstance(broker_id, bool):
                        broker_id = str(broker_id)
                    valid_id = isinstance(broker_id, str) and re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", broker_id)
                    if status == "submitted" and not valid_id:
                        status, broker_id = "unknown", None
                        details = "接口回复未含可核验订单号；不推定成功、不重试，请结合回执到记录标记的目标平台核对。"
                    elif status != "submitted":
                        broker_id = None
                except Exception as exc:
                    status, broker_id = "unknown", None
                    details = f"本次请求结果不确定（{type(exc).__name__}）；不会重试或自动提交另一方向。"
                    receipt = {"stage": "runner_exception", "exception_type": type(exc).__name__}
                return self._finish(request_id, status, details, plan.duration_seconds, broker_id, receipt)
            finally:
                closer = getattr(broker, "close", None) or getattr(getattr(broker, "__self__", None), "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
        finally:
            self._run_lock.release()

    def mark_reviewed(self, request_id: str, confirmed: bool = False) -> dict:
        if confirmed is not True:
            raise ValueError("需要用户手动核对记录标记的目标平台结果后确认。")
        with self._db_lock, self.db:
            row = self.db.execute("SELECT status FROM single_tests WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("未找到本次独立测试。")
            if row["status"] in {"running", "submitting"}:
                raise ValueError("请求仍在进行，不能标记核对完成。")
            now = self._now()
            self.db.execute("UPDATE single_tests SET reviewed_at=?,updated_at=? WHERE request_id=?", (now, now, request_id))
        # Review does not assert success, clear active exposure, or change a broker receipt.
        return self.get(request_id)

    def recover_interrupted(self, exclusive: bool = False) -> list[dict]:
        if exclusive is not True:
            raise ValueError("需持应用单实例锁且无测试运行时才能恢复。")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("当前请求仍在运行，不能恢复。")
        try:
            with self._db_lock:
                ids = [row[0] for row in self.db.execute(
                    "SELECT request_id FROM single_tests WHERE status IN ('running','submitting')")]
            results = []
            for request_id in ids:
                result = self.get(request_id)
                sent_maybe = result["status"] == "submitting"
                results.append(self._finish(
                    request_id, "unknown" if sent_maybe else "failed",
                    "应用在提交期间中断；需在记录标记的目标平台核对，不会重试。" if sent_maybe else "应用在发送前中断，本次未发送。",
                    result["duration_seconds"], receipt={"stage": "interrupted", "request_sent": None if sent_maybe else False}))
            return results
        finally:
            self._run_lock.release()
