"""Persistent mutually selected strategy execution; no network or credentials here."""
from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

BEIJING = timezone(timedelta(hours=8))
SUPPORTED_SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT"})
ATTEMPT_STATUSES = ("paper", "submitting", "submitted", "failed", "unknown")
ACTIVE_STATUSES = ("paper", "submitting", "submitted", "unknown")
SOURCE_KINDS = frozenset({"hibt", "factor7"})
TARGET_EXCHANGES = frozenset({"binance", "hibt"})
FACTOR7_MODEL_VERSION = "btc-regime-factor-mix-30m-v1"
FACTOR7_MODEL_SHA256 = "be4fb3fb47eb3a5695cfcf757b5f9c724a187c15d55220d4b32afce49cdebafa"


class SnapshotError(ValueError):
    """An untrusted source snapshot did not pass structural checks."""


@dataclass(frozen=True)
class Order:
    source_id: str
    symbol: str
    direction: str
    opened_at: float
    expires_at: float
    duration_seconds: int
    source_status: str
    source_amount: str | None = None
    payout_ratio: str | None = None
    source_result: str | None = None
    source_pnl: str | None = None
    source_kind: str = "hibt"
    model_version: str | None = None
    model_sha256: str | None = None

    @property
    def period_minutes(self) -> float:
        return self.duration_seconds / 60

    @property
    def semantic_key(self) -> str:
        return f"{self.source_kind}:{self.symbol}:{self.direction}:{round(self.opened_at * 1000)}"

    @property
    def ledger_key(self) -> str:
        return f"{self.source_kind}:{self.source_id}"


@dataclass(frozen=True)
class Settings:
    amount: Any = "5"
    mode: str = "paper"
    freshness_seconds: int = 60
    max_daily_orders: int = 20
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
    max_open_orders: int = 1
    target_exchange: str = "binance"

    def validate(self, enabled: bool = True) -> Decimal:
        if self.mode not in {"paper", "live"}:
            raise ValueError("跟单模式必须是 paper 或 live。")
        if not isinstance(self.target_exchange, str) or self.target_exchange not in TARGET_EXCHANGES:
            raise ValueError("目标平台必须是 binance 或 hibt。")
        if (not self.symbols or not set(self.symbols) <= SUPPORTED_SYMBOLS):
            raise ValueError("仅支持 BTCUSDT / ETHUSDT。")
        for value, label in ((self.freshness_seconds, "新单时效"),
                             (self.max_daily_orders, "每日笔数"),
                             (self.max_open_orders, "同时持仓数")):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{label}必须是正整数。")
        if self.freshness_seconds > 300:
            raise ValueError("新单时效最多为 300 秒。")
        try:
            amount = Decimal(str(self.amount))
        except (InvalidOperation, ValueError):
            amount = Decimal("NaN")
        if not amount.is_finite() or amount <= 0:
            if enabled:
                raise ValueError("跟单金额必须是有限正数。")
            return Decimal("0")
        return amount


def _optional_decimal(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return format(number, "f") if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def parse_snapshot(payload: dict, now: float, source_kind: str = "hibt") -> tuple[int, list[Order]]:
    if not isinstance(source_kind, str) or source_kind not in SOURCE_KINDS:
        raise SnapshotError("未知策略来源。")
    expected_source, expected_basis = (("executed_dual_ledger", "ledger_exact_v1") if source_kind == "hibt"
                                       else ("factor7_live_signal", "closed_candle_v1"))
    if (not isinstance(payload, dict) or type(payload.get("schema")) is not int
            or payload["schema"] != 1
            or payload.get("source") != expected_source
            or payload.get("time_basis") != expected_basis
            or type(payload.get("generated_at")) is not int
            or payload["generated_at"] <= 0
            or not isinstance(payload.get("orders"), list)):
        raise SnapshotError("执行账本结构不匹配；本次快照未用于跟单。")
    if source_kind == "factor7" and (
            payload.get("model_version") != FACTOR7_MODEL_VERSION
            or payload.get("model_sha256") != FACTOR7_MODEL_SHA256):
        raise SnapshotError("七因子模型版本或校验值不匹配；拒绝此信号快照。")
    generated = payload["generated_at"]
    if generated > int((now + 15) * 1000):
        raise SnapshotError("来源快照时间超前，请检查本机时钟。")
    orders = []
    seen_ids = set()
    for row in payload["orders"]:
        if not isinstance(row, dict):
            raise SnapshotError("执行账本含非对象订单。")
        source_id = row.get("id")
        if (not isinstance(source_id, str) or not source_id.strip()
                or len(source_id) > 256
                or any(ord(char) < 32 for char in source_id)):
            raise SnapshotError("执行账本存在无效订单 ID。")
        if source_id in seen_ids:
            raise SnapshotError("执行账本内出现重复 ID；拒绝整个快照。")
        seen_ids.add(source_id)
        if (not isinstance(row.get("symbol"), str) or row["symbol"] not in SUPPORTED_SYMBOLS
                or not isinstance(row.get("direction"), str) or row["direction"] not in {"up", "down"}
                or not isinstance(row.get("status"), str) or row["status"] not in {"open", "settled"}
                or type(row.get("entryTime")) is not int
                or row["entryTime"] <= 0
                or type(row.get("durationSec")) is not int
                or not 0 < row["durationSec"] <= 86400
                or type(row.get("expireTime")) is not int
                or row["expireTime"] != row["entryTime"] + row["durationSec"] * 1000
                or row["entryTime"] > generated):
            raise SnapshotError("执行账本订单字段不匹配；拒绝整个快照。")
        if source_kind == "factor7" and (not source_id.startswith("F7:")
                or row["symbol"] != "BTCUSDT" or row["durationSec"] != 1800):
            raise SnapshotError("七因子仅接受 F7 前缀的 BTC 30 分钟信号。")
        result = row.get("result")
        orders.append(Order(
            source_id, row["symbol"], "LONG" if row["direction"] == "up" else "SHORT",
            row["entryTime"] / 1000, row["expireTime"] / 1000,
            row["durationSec"], row["status"],
            _optional_decimal(row.get("amount")), _optional_decimal(row.get("rate")),
            result if isinstance(result, str) and result in {"win", "lose", "draw", "tie"} else None,
            _optional_decimal(row.get("pnl")),
            source_kind,
            FACTOR7_MODEL_VERSION if source_kind == "factor7" else None,
            FACTOR7_MODEL_SHA256 if source_kind == "factor7" else None,
        ))
    return generated, sorted(orders, key=lambda order: (order.opened_at, order.source_id))


def _safe_details(value: Any) -> str:
    text = str(value or "")[:400]
    if re.search(r"csrftoken|p20t|authorization|cookie|x-token", text, re.I):
        return "接口返回的信息含登录字段，详情已隐藏。"
    return text


class Engine:
    """One engine per GUI worker. SQLite also protects claims across processes."""

    def __init__(self, db_path: str | Path, broker: Callable | None = None,
                 clock: Callable[[], float] = time.time):
        self.clock = clock
        self.broker = broker
        self._lock = threading.RLock()
        self._needs_baseline = True
        self._generation: int | None = None
        self._current_source: str | None = None
        self._current_target: str | None = None
        self._source_activated_at: float | None = None
        self.last_snapshot: dict[str, Any] = {}
        self.db = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self._init_schema()
        with self.db:
            recovered_at = self.clock()
            self.db.execute(
                """UPDATE ledger SET status='unknown', details=?, updated_at=?,execution_completed_at=?,
                   target_expires_at=MAX(COALESCE(target_expires_at,0),?+1800) WHERE status='submitting'""",
                ("上次应用在提交期间中断；请到记录标记的目标平台核对，不会自动重试。",
                 recovered_at, recovered_at, recovered_at))

    def _init_schema(self) -> None:
        """Atomically retain legacy HiBT history while introducing source namespaces."""
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(ledger)")}
        migrated = bool(columns and "ledger_key" not in columns)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if migrated:
                self.db.execute("ALTER TABLE ledger RENAME TO ledger_before_sources")
            self.db.execute("""CREATE TABLE IF NOT EXISTS ledger (
                ledger_key TEXT PRIMARY KEY, source_kind TEXT NOT NULL DEFAULT 'hibt',
                source_id TEXT NOT NULL, model_version TEXT, model_sha256 TEXT,
                symbol TEXT NOT NULL, direction TEXT NOT NULL, opened_at REAL NOT NULL,
                expires_at REAL NOT NULL, source_status TEXT NOT NULL, source_amount TEXT,
                source_rate TEXT, source_result TEXT, source_pnl TEXT, observed_at REAL NOT NULL,
                updated_at REAL NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
                mode TEXT NOT NULL, amount TEXT NOT NULL, details TEXT NOT NULL,
                broker_order_id TEXT, target_expires_at REAL, execution_completed_at REAL,
                target_exchange TEXT NOT NULL DEFAULT 'binance',
                UNIQUE(source_kind,source_id)
            )""")
            if migrated:
                common = ["source_id", "symbol", "direction", "opened_at", "expires_at", "source_status",
                          "source_amount", "source_rate", "source_result", "source_pnl", "observed_at",
                          "updated_at", "day", "status", "mode", "amount", "details", "broker_order_id",
                          "target_expires_at"]
                source_expr = "COALESCE(source_kind,'hibt')" if "source_kind" in columns else "'hibt'"
                version_expr = "model_version" if "model_version" in columns else "NULL"
                hash_expr = "model_sha256" if "model_sha256" in columns else "NULL"
                completed_expr = ("execution_completed_at" if "execution_completed_at" in columns
                                  else "CASE WHEN status IN ('paper','submitting','submitted','failed','unknown') THEN updated_at ELSE NULL END")
                self.db.execute(f"""INSERT INTO ledger
                    (ledger_key,source_kind,model_version,model_sha256,execution_completed_at,{','.join(common)})
                    SELECT {source_expr}||':'||source_id,{source_expr},{version_expr},{hash_expr},
                    {completed_expr},{','.join(common)} FROM ledger_before_sources""")
                self.db.execute("DROP TABLE ledger_before_sources")
                self.db.execute("DROP TABLE IF EXISTS semantic_keys")
            current = {row["name"] for row in self.db.execute("PRAGMA table_info(ledger)")}
            for name, declaration in (("source_kind", "TEXT NOT NULL DEFAULT 'hibt'"),
                                      ("model_version", "TEXT"), ("model_sha256", "TEXT"),
                                      ("execution_completed_at", "REAL"),
                                      ("target_exchange", "TEXT NOT NULL DEFAULT 'binance'")):
                if name not in current:
                    self.db.execute(f"ALTER TABLE ledger ADD COLUMN {name} {declaration}")
            self.db.execute("""CREATE TABLE IF NOT EXISTS semantic_keys (
                semantic_key TEXT PRIMARY KEY, source_id TEXT NOT NULL)""")
            if migrated:
                for row in self.db.execute("SELECT ledger_key,source_kind,symbol,direction,opened_at FROM ledger"):
                    key = f"{row['source_kind']}:{row['symbol']}:{row['direction']}:{round(row['opened_at']*1000)}"
                    self.db.execute("INSERT OR IGNORE INTO semantic_keys VALUES (?,?)", (key, row["ledger_key"]))
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_ledger_day ON ledger(day,mode,status)")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_ledger_source ON ledger(source_kind,mode,status)")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def reset_baseline(self) -> None:
        """Call after a stop/start or a network outage; missed orders are never replayed."""
        with self._lock:
            self._needs_baseline = True
            self._generation = None

    def _insert(self, order: Order, now: float, status: str, mode: str,
                amount: Decimal, details: str, target_expires_at: float | None = None,
                target_exchange: str = "binance") -> None:
        self.db.execute("""INSERT INTO ledger (
            ledger_key,source_kind,model_version,model_sha256,source_id,symbol,direction,opened_at,expires_at,source_status,source_amount,
            source_rate,source_result,source_pnl,observed_at,updated_at,day,status,mode,
            amount,details,target_expires_at,execution_completed_at,target_exchange) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order.ledger_key, order.source_kind, order.model_version, order.model_sha256,
             order.source_id, order.symbol, order.direction, order.opened_at, order.expires_at,
             order.source_status, order.source_amount, order.payout_ratio, order.source_result,
             order.source_pnl, now, now, datetime.fromtimestamp(now, BEIJING).date().isoformat(),
             status, mode, format(amount, "f"), details, target_expires_at, now if status == "paper" else None,
             target_exchange))
        self.db.execute("INSERT OR IGNORE INTO semantic_keys VALUES (?,?)",
                        (order.semantic_key, order.ledger_key))

    def _record(self, ledger_key: str) -> dict:
        return dict(self.db.execute("SELECT * FROM ledger WHERE ledger_key=?", (ledger_key,)).fetchone())

    def _usage(self, mode: str, now: float) -> tuple[int, int]:
        day = datetime.fromtimestamp(now, BEIJING).date().isoformat()
        daily = self.db.execute("""SELECT COUNT(*) FROM ledger WHERE day=? AND mode=?
            AND status IN ('paper','submitting','submitted','failed','unknown')""", (day, mode)).fetchone()[0]
        active = self.db.execute("""SELECT COUNT(*) FROM ledger WHERE mode=?
            AND status IN ('paper','submitting','submitted','unknown') AND target_expires_at>?""",
                                 (mode, now)).fetchone()[0]
        return daily, active

    def poll(self, payload: dict, settings: Settings, enabled: bool = True,
             source_kind: str = "hibt") -> list[dict]:
        amount = settings.validate(enabled)
        now = self.clock()
        if not math.isfinite(now):
            raise ValueError("本机时间无效。")
        generated, orders = parse_snapshot(payload, now, source_kind)
        events: list[dict] = []
        with self._lock:
            source_changed = source_kind != self._current_source
            target_changed = settings.target_exchange != self._current_target
            if not source_changed and not target_changed and self._generation is not None and generated < self._generation:
                raise SnapshotError("来源快照时间倒退；本次未用于跟单。")
            self.last_snapshot = {
                "generated_at": generated, "orders": len(orders),
                "open_orders": sum(order.source_status == "open" for order in orders),
                "age_seconds": max(0, now - generated / 1000), "baseline_added": 0,
                "source_kind": source_kind,
                "target_exchange": settings.target_exchange,
                "model_version": FACTOR7_MODEL_VERSION if source_kind == "factor7" else None,
                "model_sha256": FACTOR7_MODEL_SHA256 if source_kind == "factor7" else None,
            }
            baseline = self._needs_baseline or source_changed or target_changed
            # Refresh only changed settlement fields, in one transaction. Historical
            # full snapshots must not cause thousands of durable commits every poll.
            known_ids = {row[0] for row in self.db.execute("SELECT ledger_key FROM ledger WHERE source_kind=?", (source_kind,))}
            update_sql = """UPDATE ledger SET source_status=?, source_result=?,source_pnl=?,updated_at=?
                WHERE ledger_key=? AND (source_status IS NOT ? OR source_result IS NOT ? OR source_pnl IS NOT ?)"""
            with self.db:
                self.db.executemany(update_sql, [
                    (order.source_status, order.source_result, order.source_pnl, now, order.ledger_key,
                     order.source_status, order.source_result, order.source_pnl)
                    for order in orders if order.ledger_key in known_ids])
            if baseline:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    for order in orders:
                        if self.db.execute("SELECT 1 FROM ledger WHERE ledger_key=?", (order.ledger_key,)).fetchone():
                            continue
                        self._insert(order, now, "baseline", "none", Decimal("0"),
                                     "启动基线：仅登记历史订单，不补跟。", target_exchange=settings.target_exchange)
                        self.last_snapshot["baseline_added"] += 1
                    self.db.commit()
                except BaseException:
                    self.db.rollback()
                    raise
                self._generation = generated
                self._needs_baseline = False
                self._current_source = source_kind
                self._current_target = settings.target_exchange
                self._source_activated_at = now
                return [{"source_id": "", "symbol": "", "direction": "", "opened_at": now,
                         "status": "baseline_ready", "amount": "0", "mode": "none",
                         "source_kind": source_kind,
                         "target_exchange": settings.target_exchange,
                         "model_version": FACTOR7_MODEL_VERSION if source_kind == "factor7" else None,
                         "model_sha256": FACTOR7_MODEL_SHA256 if source_kind == "factor7" else None,
                         "details": f"已建立 {len(orders)} 笔历史基线；等待之后的新鲜开仓。",
                         "baseline_added": self.last_snapshot["baseline_added"]}]
            for order in orders:
                if order.ledger_key in known_ids:
                    continue
                # A prior broker call may have taken seconds. Never reuse the
                # snapshot-start time to admit later orders or estimate expiry.
                now = self.clock()
                if not math.isfinite(now):
                    raise ValueError("本机时间无效。")
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    existing = self.db.execute("SELECT ledger_key FROM ledger WHERE ledger_key=?",
                                               (order.ledger_key,)).fetchone()
                    if existing:
                        self.db.execute("""UPDATE ledger SET source_status=?, source_result=?,
                            source_pnl=?, updated_at=? WHERE ledger_key=?""",
                            (order.source_status, order.source_result, order.source_pnl, now, order.ledger_key))
                        self.db.commit()
                        continue
                    status, details = self._eligibility(order, settings, now, enabled)
                    if status == "deferred":
                        # This slot has never been submitted. Do not claim it or
                        # its semantic key until the preceding F7 position clears.
                        self.db.commit()
                        events.append({"source_id": order.source_id, "ledger_key": order.ledger_key,
                                       "source_kind": order.source_kind, "model_version": order.model_version,
                                       "model_sha256": order.model_sha256, "symbol": order.symbol,
                                       "direction": order.direction, "opened_at": order.opened_at,
                                       "status": status, "mode": settings.mode,
                                       "target_exchange": settings.target_exchange,
                                       "amount": format(amount, "f"), "details": details})
                        continue
                    target_expiry = now + order.duration_seconds if status in {"paper", "submitting"} else None
                    self._insert(order, now, status, settings.mode, amount, details, target_expiry,
                                 settings.target_exchange)
                    self.db.commit()  # Persist claim BEFORE a broker request can leave this process.
                except BaseException:
                    self.db.rollback()
                    raise
                if status == "submitting":
                    self._submit(order, amount)
                events.append(self._record(order.ledger_key))
            self._generation = generated
            self._needs_baseline = False
            self._current_source = source_kind
            self._current_target = settings.target_exchange
        return events

    def _eligibility(self, order: Order, settings: Settings, now: float, enabled: bool) -> tuple[str, str]:
        if not enabled:
            return "observed", "仅观察：跟单未开启，不会在之后补单。"
        duplicate = self.db.execute("SELECT source_id FROM semantic_keys WHERE semantic_key=?",
                                    (order.semantic_key,)).fetchone()
        if duplicate:
            return "skipped_duplicate", "相同币对、方向、开仓时间已登记，避免来源改 ID 后重复跟单。"
        if order.duration_seconds != 1800:
            return "skipped_period", "仅跟随 30 分钟事件订单。"
        if order.symbol not in settings.symbols:
            return "skipped_symbol", "币对未启用。"
        if order.source_status != "open":
            return "skipped_settled", "首次发现时已结算，不补跟。"
        if order.expires_at <= now:
            return "skipped_expired", "来源订单已到期，不补跟。"
        age = now - order.opened_at
        if age < (0 if order.source_kind == "factor7" else -15):
            return "skipped_future", "来源开仓时间超前，请检查时钟。"
        freshness = min(settings.freshness_seconds, 45) if order.source_kind == "factor7" else settings.freshness_seconds
        too_old = age >= freshness if order.source_kind == "factor7" else age > freshness
        if too_old:
            return "skipped_stale", "发现时已超过新单时效，不追单。"
        if (order.source_kind == "factor7" and self._source_activated_at is not None
                and order.opened_at <= self._source_activated_at):
            return "skipped_startup_slot", "七因子不补启动、重连或切换来源时已经开始的信号槽。"
        daily, active = self._usage(settings.mode, now)
        if daily >= settings.max_daily_orders:
            return "skipped_daily_limit", "已达每日跟单笔数限制。"
        active_rows = self.db.execute("""SELECT source_kind,target_expires_at FROM ledger WHERE mode=?
            AND status IN ('paper','submitting','submitted','unknown') AND target_expires_at>?""",
                                      (settings.mode, now)).fetchall()
        if order.source_kind == "factor7":
            previous = self.db.execute("""SELECT MAX(COALESCE(execution_completed_at,observed_at))
                FROM ledger WHERE source_kind='factor7' AND mode=?
                AND status IN ('paper','submitting','submitted','unknown')""", (settings.mode,)).fetchone()[0]
            previous_expiry = self.db.execute("""SELECT MAX(target_expires_at) FROM ledger
                WHERE source_kind='factor7' AND mode=? AND status IN ('paper','submitting','submitted','unknown')""",
                                             (settings.mode,)).fetchone()[0]
            cooldown_ready = previous + 1800 if previous is not None else 0
            expiry_ready = previous_expiry + 1 if previous_expiry is not None else 0
            ready_at = max(cooldown_ready, expiry_ready)
            if active_rows:
                ready_at = max(ready_at, max(row["target_expires_at"] + 1 for row in active_rows))
            if (ready_at > now and all(row["source_kind"] == "factor7" for row in active_rows)
                    and ready_at < order.opened_at + freshness):
                return "deferred", f"七因子等待前仓到期和冷却，约 {ready_at-now:.1f} 秒后在当前窗口重评；尚未登记或发送此槽。"
            if cooldown_ready > now:
                return "skipped_cooldown", "七因子距离上次模拟、受理或未知尝试完成尚不足 30 分钟，不补跟。"
            if expiry_ready > now:
                return "skipped_open_limit", "七因子前仓到期缓冲超出本槽可开仓窗口，不补跟。"
        factor7_active = any(row["source_kind"] == "factor7" for row in active_rows)
        max_open = 1 if order.source_kind == "factor7" or factor7_active else settings.max_open_orders
        if active >= max_open:
            return "skipped_open_limit", "已达同时持仓数限制，不排队补单。"
        if settings.mode == "paper":
            return "paper", "模拟跟单已记录；未向目标平台发送交易请求。"
        if self.broker is None:
            return "failed", "未配置目标平台交易连接，未发送请求。"
        return "submitting", "请求前已持久登记；等待目标平台响应。"

    def _submit(self, order: Order, amount: Decimal) -> None:
        try:
            result = self.broker(order, amount)
            if not isinstance(result, dict):
                raise ValueError("Invalid broker response")
            status = str(result.get("status", "unknown")).lower()
            if status not in {"submitted", "failed", "unknown"}:
                status = "unknown"
            details = _safe_details(result.get("details"))
            broker_id = result.get("broker_order_id", result.get("exchange_order_id"))
            broker_id = str(broker_id)[:256] if broker_id is not None else None
        except Exception as exc:
            status, broker_id = "unknown", None
            details = f"请求结果不确定（{type(exc).__name__}）；请到记录标记的目标平台核对，不会自动重试。"
        completed_at = self.clock()
        # The exchange may accept near the end of a slow request. Start the
        # local holding estimate at response completion so it cannot free a
        # position early merely because the HTTP call took time.
        target_expiry = completed_at + order.duration_seconds if status in {"submitted", "unknown"} else None
        with self.db:
            self.db.execute("""UPDATE ledger SET status=?,details=?,broker_order_id=?,updated_at=?,
                            target_expires_at=?,execution_completed_at=? WHERE ledger_key=?""",
                            (status, details, broker_id, completed_at, target_expiry, completed_at, order.ledger_key))

    def ledger(self, limit: int = 200, include_baseline: bool = False,
               source_kind: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 10000))
        conditions = [] if include_baseline else ["status != 'baseline'"]
        params: list = []
        if source_kind is not None:
            if source_kind not in SOURCE_KINDS:
                raise ValueError("未知策略来源。")
            conditions.append("source_kind=?")
            params.append(source_kind)
        clause = "WHERE " + " AND ".join(conditions) if conditions else ""
        params.append(limit)
        with self._lock:
            return [dict(row) for row in self.db.execute(
                f"SELECT * FROM ledger {clause} ORDER BY observed_at DESC,rowid DESC LIMIT ?", params)]

    def counts(self, mode: str | None = None) -> dict:
        """Counts are local ledger activity, never claimed actual account PnL."""
        now = self.clock()
        day = datetime.fromtimestamp(now, BEIJING).date().isoformat()
        clause, params = ("WHERE mode=?", (mode,)) if mode else ("", ())
        with self._lock:
            rows = self.db.execute(f"SELECT status,COUNT(*) AS n FROM ledger {clause} GROUP BY status", params)
            by_status = {row["status"]: row["n"] for row in rows}
            conditions = "day=? AND status IN ('paper','submitting','submitted','failed','unknown')"
            today_params: tuple = (day,)
            if mode:
                conditions += " AND mode=?"
                today_params += (mode,)
            today_rows = self.db.execute(f"SELECT amount FROM ledger WHERE {conditions}", today_params).fetchall()
            active_clause = "status IN ('paper','submitting','submitted','unknown') AND target_expires_at>?"
            active_params: tuple = (now,)
            if mode:
                active_clause += " AND mode=?"
                active_params += (mode,)
            active = self.db.execute(f"SELECT COUNT(*) FROM ledger WHERE {active_clause}", active_params).fetchone()[0]
        return {
            "total": sum(by_status.values()), "baseline": by_status.get("baseline", 0),
            "paper": by_status.get("paper", 0), "submitted": by_status.get("submitted", 0),
            "failed": by_status.get("failed", 0), "unknown": by_status.get("unknown", 0),
            "skipped": sum(value for key, value in by_status.items() if key.startswith("skipped_")),
            "active": active, "today_orders": len(today_rows),
            "today_amount": format(sum((Decimal(row["amount"]) for row in today_rows), Decimal("0")), "f"),
            "by_status": by_status,
        }
