"""磁盘余量告警演练台 —— 核心领域逻辑与 SQLite 持久层。

本模块不依赖 Flask，HTTP 层（app.py）和自动化核对脚本（tests/）都调用
``DrillService``，因此切换规则、连续计时、告警轮次沿用/触发/解除等关键
语义可以在没有 Web 框架的情况下直接核对。

核心语义（与页面文案、README 保持一致）：

* 样例只有一块盘；每追加一条采样，演练时钟推进 1 分钟（seq 即分钟序号）。
* 采样成功且 ``剩余空间 < 门限`` 时，连续低余量计数 +1；
  采样失败、或剩余空间 >= 门限（含等于）时，连续计数立即归零，
  即“采样失败会打断计时”。
* 只有 ``连续分钟数 >= 等待时长`` 时告警状态才为“告警中”。
* 规则切换走“读取历史 -> 暂停（会话挂起）-> 新规则生效”流程；
  挂起期间新采样一律按旧规则判定。
* 新规则生效时，用全部历史样本按新门限重算连续计数，算到生效前最后
  一次采样（即当前最新样本）。
* 切换前后都在告警则沿用同一个告警轮次（episodes 行不关闭、不新建，
  也不产生 trigger/resolve 事件）；只有告警状态发生变化才写
  alert_events（触发/解除）。所有历史记录只追加、不删除。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import Any, Optional

#: 演练固定的单盘样例
DISK_ID = "data-disk-01"
DISK_NAME = "数据盘 /data（单盘演练）"
DISK_TOTAL_GB = 200.0

#: 演练时钟起点（与任务日期一致）；第 n 条采样对应起点 + n 分钟
BASE_TIME = datetime(2026, 12, 1, 9, 0, 0)

DEFAULT_THRESHOLD_GB = 50.0
DEFAULT_WAIT_MINUTES = 3

REASON_TRIGGER_LOW = "continuous_low"
REASON_RESOLVE_RECOVERED = "recovered"
REASON_RESOLVE_FAILED = "sample_failed"
REASON_RESOLVE_RULE_SWITCH = "rule_switch_cleared"
REASON_TRIGGER_RULE_SWITCH = "rule_switch_recompute"


class ServiceError(Exception):
    """业务校验/状态错误，HTTP 层映射为 400/409。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def minute_label(seq: int) -> str:
    """第 seq 分钟的模拟时刻文本（seq=0 为演练起点）。"""
    return (BASE_TIME + timedelta(minutes=int(seq))).strftime("%Y-%m-%d %H:%M")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def evaluate_streak(samples: list[dict[str, Any]], threshold_gb: float) -> int:
    """按给定门限重放样本，返回截至最后一条样本的连续低于门限分钟数。

    规则：成功样本且 free_gb < threshold 记 1 分钟连续；
    失败样本、free 为空、free >= threshold 都把计数打断为 0。
    """
    streak = 0
    for sample in samples:
        if (
            sample.get("status") == "ok"
            and sample.get("free_gb") is not None
            and float(sample["free_gb"]) < float(threshold_gb)
        ):
            streak += 1
        else:
            streak = 0
    return streak


def validate_rule(threshold_gb: Any, wait_minutes: Any) -> tuple[float, int]:
    """校验门限与等待时长，返回规整后的 (threshold_gb, wait_minutes)。"""
    try:
        threshold = float(threshold_gb)
    except (TypeError, ValueError):
        raise ServiceError("门限必须是数字（单位 GB）")
    if not math.isfinite(threshold) or threshold <= 0:
        raise ServiceError("门限必须是大于 0 的数字（GB）")
    if threshold > 1_000_000:
        raise ServiceError("门限数值过大（≤ 1,000,000 GB）")

    try:
        wait_f = float(wait_minutes)
    except (TypeError, ValueError):
        raise ServiceError("等待时长必须是整数分钟")
    if not math.isfinite(wait_f) or wait_f < 1 or wait_f > 1440:
        raise ServiceError("等待时长需为 1–1440 分钟之间的整数")
    if abs(wait_f - round(wait_f)) > 1e-9:
        raise ServiceError("等待时长必须是整数分钟")
    return round(threshold, 2), int(round(wait_f))


def validate_sample(free_gb: Any, failed: bool) -> Optional[float]:
    if failed:
        return None
    try:
        free = float(free_gb)
    except (TypeError, ValueError):
        raise ServiceError("正常采样必须填写剩余空间（GB）；或选择“模拟采样失败”")
    if not math.isfinite(free) or free < 0:
        raise ServiceError("剩余空间必须是不小于 0 的数字（GB）")
    if free > 1_000_000:
        raise ServiceError("剩余空间数值过大（≤ 1,000,000 GB）")
    return round(free, 2)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    threshold_gb REAL NOT NULL,
    wait_minutes INTEGER NOT NULL,
    created_seq INTEGER NOT NULL DEFAULT 0,
    created_label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL UNIQUE,
    minute_label TEXT NOT NULL,
    disk_id TEXT NOT NULL,
    disk_name TEXT NOT NULL,
    total_gb REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok','failed')),
    free_gb REAL,
    rule_version_id INTEGER,
    threshold_snapshot REAL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_no INTEGER NOT NULL UNIQUE,
    triggered_seq INTEGER NOT NULL,
    triggered_minute TEXT NOT NULL,
    triggered_at TEXT NOT NULL,
    trigger_rule_id INTEGER NOT NULL,
    trigger_threshold_gb REAL NOT NULL,
    trigger_wait_minutes INTEGER NOT NULL,
    trigger_streak INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','resolved')),
    resolved_seq INTEGER,
    resolved_minute TEXT,
    resolved_at TEXT,
    resolve_reason TEXT,
    resolve_reason_text TEXT,
    resolve_streak INTEGER,
    continued_through_switch INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('trigger','resolve')),
    seq INTEGER NOT NULL,
    minute_label TEXT NOT NULL,
    at TEXT NOT NULL,
    episode_id INTEGER NOT NULL,
    rule_version_id INTEGER NOT NULL,
    streak INTEGER NOT NULL,
    threshold_gb REAL NOT NULL,
    wait_minutes INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    reason_text TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    origin_type TEXT NOT NULL DEFAULT 'unknown'
        CHECK (origin_type IN ('sample','switch','unknown')),
    origin_id INTEGER,
    dedup_key TEXT,
    backfill_run_id INTEGER
);

CREATE TABLE IF NOT EXISTS rule_switches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,
    minute_label TEXT NOT NULL,
    at TEXT NOT NULL,
    old_rule_id INTEGER NOT NULL,
    new_rule_id INTEGER NOT NULL,
    old_threshold_gb REAL NOT NULL,
    old_wait_minutes INTEGER NOT NULL,
    new_threshold_gb REAL NOT NULL,
    new_wait_minutes INTEGER NOT NULL,
    old_streak INTEGER NOT NULL,
    new_streak INTEGER NOT NULL,
    old_alert INTEGER NOT NULL,
    new_alert INTEGER NOT NULL,
    episode_id INTEGER,
    outcome TEXT NOT NULL,
    outcome_text TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_switch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    draft_threshold_gb REAL NOT NULL,
    draft_wait_minutes INTEGER NOT NULL,
    prepared_seq INTEGER NOT NULL,
    prepared_label TEXT NOT NULL,
    prepared_at TEXT NOT NULL,
    history_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS backfill_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running','published','interrupted','empty','failed')),
    planned_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    planned_keys TEXT NOT NULL DEFAULT '[]',
    fingerprint TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

#: 去重索引在 _migrate 中创建（老库需要先 ALTER 补列，不能放进上面的建表脚本）
#: 当前数据库结构版本（meta.schema_version）
SCHEMA_VERSION = "2"


class DrillService:
    """演练台服务：所有状态变更都在锁内、单连接事务中完成。"""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.environ.get("DRILL_DB") or os.path.join(
            os.getcwd(), "data", "drill.db"
        )
        parent = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self.init_db()

    # ------------------------------------------------------------------ db
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                self._migrate(conn)
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                seeded = conn.execute(
                    "SELECT value FROM meta WHERE key='seeded'"
                ).fetchone()
                if seeded is None:
                    self._seed_default_rule(conn)
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('seeded', ?)",
                        (now_iso(),),
                    )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """老版本结构升级，并把上次进程停机时未完成的补账标记为 interrupted。"""
        ver_row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        try:
            ver = int(ver_row["value"]) if ver_row else 1
        except (TypeError, ValueError):
            ver = 1
        if ver < 2:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(alert_events)")}
            if "origin_type" not in cols:
                conn.execute(
                    "ALTER TABLE alert_events ADD COLUMN origin_type TEXT NOT NULL "
                    "DEFAULT 'unknown' CHECK (origin_type IN ('sample','switch','unknown'))"
                )
            if "origin_id" not in cols:
                conn.execute("ALTER TABLE alert_events ADD COLUMN origin_id INTEGER")
            if "dedup_key" not in cols:
                conn.execute("ALTER TABLE alert_events ADD COLUMN dedup_key TEXT")
            if "backfill_run_id" not in cols:
                conn.execute(
                    "ALTER TABLE alert_events ADD COLUMN backfill_run_id INTEGER"
                )
        # 新库由 _SCHEMA 直接带列；老库在上面补列。统一在这里建去重索引
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_events_dedup "
            "ON alert_events(dedup_key) WHERE dedup_key IS NOT NULL"
        )
        # 上次进程停机时仍停在 running 的补账：发布事务未提交（或未跑完），
        # 一律按“中断、可重试”处理；已提交的事件由 dedup_key 保证不重复。
        conn.execute(
            "UPDATE backfill_runs SET status='interrupted', "
            "note = COALESCE(NULLIF(note,''), '') || ? "
            "WHERE status='running'",
            ("；进程重启，自动标记为中断可重试",),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    @staticmethod
    def _seed_default_rule(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            """INSERT INTO rule_versions
               (threshold_gb, wait_minutes, created_seq, created_label, created_at, note)
               VALUES (?, ?, 0, ?, ?, '初始规则')""",
            (
                DEFAULT_THRESHOLD_GB,
                DEFAULT_WAIT_MINUTES,
                minute_label(0),
                now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def reset(self) -> dict[str, Any]:
        """清空全部演练数据并恢复默认规则（保留表结构）。"""
        with self._lock:
            conn = self._connect()
            try:
                for table in (
                    "alert_events",
                    "rule_switches",
                    "episodes",
                    "samples",
                    "pending_switch",
                    "backfill_runs",
                    "rule_versions",
                    "meta",
                ):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.executescript(_SCHEMA)
                self._seed_default_rule(conn)
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('seeded', ?)", (now_iso(),)
                )
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                conn.commit()
            finally:
                conn.close()
            return self.snapshot()

    # ------------------------------------------------------------- queries
    @staticmethod
    def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def _active_rule(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM rule_versions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:  # 理论上不会发生（init/reset 都会播种）
            raise ServiceError("规则尚未初始化", status=500)
        return dict(row)

    def _samples(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        return self._rows(conn, "SELECT * FROM samples ORDER BY seq ASC, id ASC")

    def _active_episode(self, conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
        row = conn.execute(
            "SELECT * FROM episodes WHERE status='active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                rule = self._active_rule(conn)
                samples = self._samples(conn)
                episodes = self._rows(conn, "SELECT * FROM episodes ORDER BY id ASC")
                events = self._rows(
                    conn,
                    """SELECT * FROM alert_events
                       ORDER BY seq ASC,
                                CASE origin_type
                                    WHEN 'sample' THEN 0
                                    WHEN 'switch' THEN 1
                                    ELSE 2 END,
                                COALESCE(origin_id, 0) ASC,
                                id ASC""",
                )
                switches = self._rows(
                    conn, "SELECT * FROM rule_switches ORDER BY id ASC"
                )
                backfill_runs = self._rows(
                    conn, "SELECT * FROM backfill_runs ORDER BY id ASC"
                )
                pending_row = conn.execute(
                    "SELECT * FROM pending_switch WHERE id=1"
                ).fetchone()
            finally:
                conn.close()

        streak = evaluate_streak(samples, rule["threshold_gb"])
        alert_active = streak >= int(rule["wait_minutes"])
        latest = samples[-1] if samples else None
        episode_by_id = {e["id"]: e for e in episodes}
        episode_no_by_id = {e["id"]: e["episode_no"] for e in episodes}

        active_episode = next(
            (e for e in reversed(episodes) if e["status"] == "active"), None
        )

        for ev in events:
            ev["episode_no"] = episode_no_by_id.get(ev["episode_id"])
            ev["backfilled"] = ev.get("backfill_run_id") is not None
        for sw in switches:
            sw["episode_no"] = episode_no_by_id.get(sw["episode_id"])

        pending = None
        if pending_row is not None:
            p = dict(pending_row)
            pending = {
                "draft_threshold_gb": p["draft_threshold_gb"],
                "draft_wait_minutes": p["draft_wait_minutes"],
                "prepared_seq": p["prepared_seq"],
                "prepared_label": p["prepared_label"],
                "prepared_at": p["prepared_at"],
                "history_count": p["history_count"],
            }

        ok_count = sum(1 for s in samples if s["status"] == "ok")
        last_run = backfill_runs[-1] if backfill_runs else None
        return {
            "server_time": now_iso(),
            "clock": {
                "base_label": minute_label(0),
                "latest_seq": latest["seq"] if latest else 0,
                "latest_label": latest["minute_label"] if latest else minute_label(0),
                "next_seq": (latest["seq"] + 1) if latest else 1,
            },
            "disk": {
                "id": DISK_ID,
                "name": DISK_NAME,
                "total_gb": DISK_TOTAL_GB,
            },
            "active_rule": rule,
            "pending": pending,
            "streak": streak,
            "alert_active": bool(alert_active),
            "active_episode": active_episode,
            "latest_sample": latest,
            "samples": samples,
            "episodes": episodes,
            "events": events,
            "switches": switches,
            "backfill": {
                "runs": backfill_runs,
                "last_run": last_run,
                "backfilled_events": sum(
                    1 for e in events if e.get("backfill_run_id") is not None
                ),
            },
            "counts": {
                "samples": len(samples),
                "ok": ok_count,
                "failed": len(samples) - ok_count,
                "episodes": len(episodes),
                "active_episodes": sum(1 for e in episodes if e["status"] == "active"),
                "triggers": sum(1 for e in events if e["kind"] == "trigger"),
                "resolves": sum(1 for e in events if e["kind"] == "resolve"),
                "backfilled_events": sum(
                    1 for e in events if e.get("backfill_run_id") is not None
                ),
                "switches": len(switches),
                "backfill_runs": len(backfill_runs),
            },
        }

    # ------------------------------------------------------------- samples
    def add_sample(
        self,
        *,
        failed: bool = False,
        free_gb: Any = None,
        note: str = "",
    ) -> dict[str, Any]:
        """追加一次采样（推进一分钟），按当前生效规则更新计时与告警轮次。"""
        free = validate_sample(free_gb, bool(failed))
        note = (note or "").strip()[:200]

        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rule = self._active_rule(conn)
                    prev = conn.execute(
                        "SELECT COALESCE(MAX(seq),0) AS m FROM samples"
                    ).fetchone()
                    seq = int(prev["m"]) + 1
                    label = minute_label(seq)
                    at = now_iso()

                    cur = conn.execute(
                        """INSERT INTO samples
                           (seq, minute_label, disk_id, disk_name, total_gb,
                            status, free_gb, rule_version_id, threshold_snapshot,
                            note, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            seq,
                            label,
                            DISK_ID,
                            DISK_NAME,
                            DISK_TOTAL_GB,
                            "failed" if failed else "ok",
                            free,
                            rule["id"],
                            rule["threshold_gb"],
                            note,
                            at,
                        ),
                    )
                    sample_id = int(cur.lastrowid)
                    samples = self._samples(conn)
                    streak = evaluate_streak(samples, rule["threshold_gb"])
                    alert_now = streak >= int(rule["wait_minutes"])
                    episode = self._active_episode(conn)

                    transition: Optional[dict[str, Any]] = None

                    if alert_now and episode is None:
                        episode = self._open_episode(
                            conn,
                            triggered_seq=seq,
                            triggered_label=label,
                            at=at,
                            rule=rule,
                            streak=streak,
                            reason_code=REASON_TRIGGER_LOW,
                            reason_text=(
                                f"连续 {streak} 分钟剩余空间低于门限 "
                                f"{rule['threshold_gb']:g} GB，达到等待时长 "
                                f"{rule['wait_minutes']} 分钟"
                            ),
                            detail=f"第 {seq} 分钟采样判定满足报警条件",
                            origin_type="sample",
                            origin_id=sample_id,
                        )
                        transition = {
                            "kind": "trigger",
                            "episode_id": episode["id"],
                            "episode_no": episode["episode_no"],
                            "message": (
                                f"第 {episode['episode_no']} 轮告警触发："
                                f"连续 {streak} 分钟低于 {rule['threshold_gb']:g} GB"
                            ),
                        }
                    elif not alert_now and episode is not None:
                        reason_code, reason_text, detail = self._resolve_reason(
                            samples[-1], rule
                        )
                        self._close_episode(
                            conn,
                            episode=episode,
                            seq=seq,
                            label=label,
                            at=at,
                            streak=streak,
                            reason_code=reason_code,
                            reason_text=reason_text,
                            detail=detail,
                            rule_id=rule["id"],
                            origin_type="sample",
                            origin_id=sample_id,
                        )
                        transition = {
                            "kind": "resolve",
                            "episode_id": episode["id"],
                            "episode_no": episode["episode_no"],
                            "message": f"第 {episode['episode_no']} 轮告警解除：{reason_text}",
                        }

                    sample_row = conn.execute(
                        "SELECT * FROM samples WHERE id=?", (sample_id,)
                    ).fetchone()
                    result = {
                        "sample": dict(sample_row),
                        "streak": streak,
                        "alert_active": bool(alert_now),
                        "transition": transition,
                        "message": self._sample_message(
                            failed=bool(failed),
                            free=free,
                            seq=seq,
                            streak=streak,
                            rule=rule,
                            alert_now=alert_now,
                            transition=transition,
                        ),
                    }
            finally:
                conn.close()
            return result

    @staticmethod
    def _sample_message(
        *,
        failed: bool,
        free: Optional[float],
        seq: int,
        streak: int,
        rule: dict,
        alert_now: bool,
        transition: Optional[dict],
    ) -> str:
        if failed:
            base = f"第 {seq} 分钟模拟采样失败，连续计时打断并归零"
        else:
            verdict = "低于" if free < rule["threshold_gb"] else "不低于"
            base = (
                f"第 {seq} 分钟采样成功：剩余 {free:g} GB，"
                f"{verdict}门限 {rule['threshold_gb']:g} GB；"
                f"当前连续 {streak} 分钟"
            )
        if transition is not None:
            return f"{base}。{transition['message']}"
        if alert_now:
            return f"{base}；告警持续中"
        return f"{base}；未达等待时长 {rule['wait_minutes']} 分钟，暂不报警"

    @staticmethod
    def _resolve_reason(
        latest_sample: dict[str, Any], rule: dict[str, Any]
    ) -> tuple[str, str, str]:
        if latest_sample["status"] == "failed":
            return (
                REASON_RESOLVE_FAILED,
                "采样失败打断连续计时，告警条件不再成立",
                "最新一次采样失败，连续低于门限计数归零",
            )
        free = latest_sample.get("free_gb")
        if free is not None and float(free) >= float(rule["threshold_gb"]):
            return (
                REASON_RESOLVE_RECOVERED,
                f"剩余空间回升至门限 {rule['threshold_gb']:g} GB（含）以上",
                f"最新采样剩余 {float(free):g} GB，不再低于门限",
            )
        return (
            "streak_below_wait",
            "连续低余量时长低于等待门限，告警解除",
            "重算后连续分钟数未达到等待时长",
        )

    # ------------------------------------------------------------- episodes
    def _open_episode(
        self,
        conn: sqlite3.Connection,
        *,
        triggered_seq: int,
        triggered_label: str,
        at: str,
        rule: dict[str, Any],
        streak: int,
        reason_code: str,
        reason_text: str,
        detail: str,
        origin_type: str = "unknown",
        origin_id: Optional[int] = None,
        dedup_key: Optional[str] = None,
        backfill_run_id: Optional[int] = None,
    ) -> dict[str, Any]:
        no_row = conn.execute("SELECT COALESCE(MAX(episode_no),0)+1 AS n FROM episodes")
        episode_no = int(no_row.fetchone()["n"])
        cur = conn.execute(
            """INSERT INTO episodes
               (episode_no, triggered_seq, triggered_minute, triggered_at,
                trigger_rule_id, trigger_threshold_gb, trigger_wait_minutes,
                trigger_streak, status)
               VALUES (?,?,?,?,?,?,?,?,'active')""",
            (
                episode_no,
                triggered_seq,
                triggered_label,
                at,
                rule["id"],
                rule["threshold_gb"],
                rule["wait_minutes"],
                streak,
            ),
        )
        episode_id = int(cur.lastrowid)
        conn.execute(
            """INSERT INTO alert_events
               (kind, seq, minute_label, at, episode_id, rule_version_id,
                streak, threshold_gb, wait_minutes, reason_code, reason_text,
                detail, origin_type, origin_id, dedup_key, backfill_run_id)
               VALUES ('trigger',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                triggered_seq,
                triggered_label,
                at,
                episode_id,
                rule["id"],
                streak,
                rule["threshold_gb"],
                rule["wait_minutes"],
                reason_code,
                reason_text,
                detail,
                origin_type,
                origin_id,
                dedup_key,
                backfill_run_id,
            ),
        )
        row = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
        return dict(row)

    def _close_episode(
        self,
        conn: sqlite3.Connection,
        *,
        episode: dict[str, Any],
        seq: int,
        label: str,
        at: str,
        streak: int,
        reason_code: str,
        reason_text: str,
        detail: str,
        rule_id: int,
        origin_type: str = "unknown",
        origin_id: Optional[int] = None,
        dedup_key: Optional[str] = None,
        backfill_run_id: Optional[int] = None,
    ) -> None:
        conn.execute(
            """UPDATE episodes SET status='resolved', resolved_seq=?, resolved_minute=?,
               resolved_at=?, resolve_reason=?, resolve_reason_text=?, resolve_streak=?
               WHERE id=?""",
            (seq, label, at, reason_code, reason_text, streak, episode["id"]),
        )
        rule = conn.execute(
            "SELECT * FROM rule_versions WHERE id=?", (rule_id,)
        ).fetchone()
        threshold = rule["threshold_gb"] if rule else episode["trigger_threshold_gb"]
        wait = rule["wait_minutes"] if rule else episode["trigger_wait_minutes"]
        conn.execute(
            """INSERT INTO alert_events
               (kind, seq, minute_label, at, episode_id, rule_version_id,
                streak, threshold_gb, wait_minutes, reason_code, reason_text,
                detail, origin_type, origin_id, dedup_key, backfill_run_id)
               VALUES ('resolve',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                seq,
                label,
                at,
                episode["id"],
                rule_id,
                streak,
                threshold,
                wait,
                reason_code,
                reason_text,
                detail,
                origin_type,
                origin_id,
                dedup_key,
                backfill_run_id,
            ),
        )

    # ------------------------------------------------------- rule switching
    def prepare_switch(self, draft: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """读取历史样本并进入“换规则暂停”会话。

        暂停只挂起“新规则生效”这个动作；采样接口仍使用当前生效的旧规则。
        草稿默认取当前规则，也可由调用方带入。
        """
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rule = self._active_rule(conn)
                    samples = self._samples(conn)
                    if draft is not None:
                        threshold, wait = validate_rule(
                            draft.get("threshold_gb", rule["threshold_gb"]),
                            draft.get("wait_minutes", rule["wait_minutes"]),
                        )
                    else:
                        threshold, wait = float(rule["threshold_gb"]), int(
                            rule["wait_minutes"]
                        )
                    last_seq = samples[-1]["seq"] if samples else 0
                    last_label = samples[-1]["minute_label"] if samples else minute_label(0)
                    at = now_iso()
                    conn.execute("DELETE FROM pending_switch WHERE id=1")
                    conn.execute(
                        """INSERT INTO pending_switch
                           (id, draft_threshold_gb, draft_wait_minutes,
                            prepared_seq, prepared_label, prepared_at, history_count)
                           VALUES (1,?,?,?,?,?,?)""",
                        (threshold, wait, last_seq, last_label, at, len(samples)),
                    )
            finally:
                conn.close()
            return self.snapshot()

    def cancel_switch(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM pending_switch WHERE id=1")
            finally:
                conn.close()
            return self.snapshot()

    def apply_switch(
        self, threshold_gb: Any, wait_minutes: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """让新规则生效：按全部历史重算连续计数，并做告警轮次对账。

        返回 (switch_record, snapshot)。
        """
        threshold, wait = validate_rule(threshold_gb, wait_minutes)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    pending = conn.execute(
                        "SELECT * FROM pending_switch WHERE id=1"
                    ).fetchone()
                    if pending is None:
                        raise ServiceError(
                            "没有待生效的换规则会话：请先“读取历史并暂停换规则”",
                            status=409,
                        )
                    old_rule = self._active_rule(conn)
                    samples = self._samples(conn)
                    last_seq = samples[-1]["seq"] if samples else 0
                    last_label = (
                        samples[-1]["minute_label"] if samples else minute_label(0)
                    )
                    at = now_iso()

                    old_streak = evaluate_streak(samples, old_rule["threshold_gb"])
                    new_streak = evaluate_streak(samples, threshold)
                    episode = self._active_episode(conn)
                    old_alert = episode is not None  # 与告警轮次台账保持一致

                    cur = conn.execute(
                        """INSERT INTO rule_versions
                           (threshold_gb, wait_minutes, created_seq, created_label,
                            created_at, note)
                           VALUES (?,?,?,?,?,?)""",
                        (
                            threshold,
                            wait,
                            last_seq,
                            last_label,
                            at,
                            "换规则生效",
                        ),
                    )
                    new_rule_id = int(cur.lastrowid)

                    outcome: str
                    outcome_text: str
                    detail: str
                    episode_id: Optional[int] = None

                    # 先写切换台账（episode_id 先留空，事件落账后回填），
                    # 这样触发/解除事件可以用切换台账 id 作为 origin_id，
                    # 补账重建时也能把事件与这次切换精确对应。
                    switch_cur = conn.execute(
                        """INSERT INTO rule_switches
                           (seq, minute_label, at, old_rule_id, new_rule_id,
                            old_threshold_gb, old_wait_minutes,
                            new_threshold_gb, new_wait_minutes,
                            old_streak, new_streak, old_alert, new_alert,
                            episode_id, outcome, outcome_text, detail)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            last_seq,
                            last_label,
                            at,
                            old_rule["id"],
                            new_rule_id,
                            float(old_rule["threshold_gb"]),
                            int(old_rule["wait_minutes"]),
                            threshold,
                            wait,
                            old_streak,
                            new_streak,
                            int(old_alert),
                            int(new_streak >= wait),
                            None,
                            "",
                            "",
                            "",
                        ),
                    )
                    switch_id = int(switch_cur.lastrowid)

                    if episode is not None and new_streak >= wait:
                        # 切换前后都在报警：沿用当时那一轮，不记触发/解除
                        outcome = "continued"
                        outcome_text = "告警持续：沿用同一轮"
                        episode_id = episode["id"]
                        conn.execute(
                            """UPDATE episodes
                               SET continued_through_switch =
                                   continued_through_switch + 1
                               WHERE id=?""",
                            (episode["id"],),
                        )
                        detail = (
                            f"切换前（旧规则 {old_rule['threshold_gb']:g}GB/"
                            f"{old_rule['wait_minutes']}min）连续 {old_streak} 分钟、"
                            f"告警中（第 {episode['episode_no']} 轮）；"
                            f"新规则 {threshold:g}GB/{wait}min 重算截至第 {last_seq} "
                            f"分钟样本为连续 {new_streak} 分钟，仍满足告警条件；"
                            f"沿用第 {episode['episode_no']} 轮，不新增触发/解除记录"
                        )
                    elif episode is None and new_streak >= wait:
                        # 切换后新进入告警：在生效点补记一次触发（算到生效前最后采样）
                        new_rule = {
                            "id": new_rule_id,
                            "threshold_gb": threshold,
                            "wait_minutes": wait,
                        }
                        ep = self._open_episode(
                            conn,
                            triggered_seq=last_seq,
                            triggered_label=last_label,
                            at=at,
                            rule=new_rule,
                            streak=new_streak,
                            reason_code=REASON_TRIGGER_RULE_SWITCH,
                            reason_text=(
                                f"新规则 {threshold:g} GB / 等待 {wait} 分钟生效后，"
                                f"按历史重算已连续 {new_streak} 分钟低于新门限"
                            ),
                            detail=(
                                f"生效前最后一次采样为第 {last_seq} 分钟"
                                f"（{last_label}）；旧规则下连续 {old_streak} 分钟、"
                                f"未告警，新规则重算满足条件"
                            ),
                            origin_type="switch",
                            origin_id=switch_id,
                        )
                        episode_id = ep["id"]
                        outcome = "triggered"
                        outcome_text = "切换后新触发：开启新一轮"
                        detail = (
                            f"旧规则连续 {old_streak} 分钟未告警；新规则重算 "
                            f"{new_streak} 分钟 ≥ {wait}，于生效时触发第 "
                            f"{ep['episode_no']} 轮"
                        )
                    elif episode is not None and new_streak < wait:
                        # 切换后不再满足：状态变化，记解除
                        self._close_episode(
                            conn,
                            episode=episode,
                            seq=last_seq,
                            label=last_label,
                            at=at,
                            streak=new_streak,
                            reason_code=REASON_RESOLVE_RULE_SWITCH,
                            reason_text=(
                                f"新规则 {threshold:g} GB / 等待 {wait} 分钟生效后，"
                                f"重算连续 {new_streak} 分钟，不再满足告警条件"
                            ),
                            detail=(
                                f"算到生效前最后一次采样（第 {last_seq} 分钟）："
                                f"旧规则连续 {old_streak} 分钟且告警中；"
                                f"新门限下连续 {new_streak} 分钟 < {wait}，"
                                f"第 {episode['episode_no']} 轮解除，历史记录保留"
                            ),
                            rule_id=new_rule_id,
                            origin_type="switch",
                            origin_id=switch_id,
                        )
                        episode_id = episode["id"]
                        outcome = "resolved"
                        outcome_text = "切换后解除：关闭当前轮"
                        detail = (
                            f"第 {episode['episode_no']} 轮因新规则重算不再满足而解除；"
                            f"旧连续 {old_streak} → 新连续 {new_streak}"
                        )
                    else:
                        outcome = "no_change"
                        outcome_text = "切换前后均未告警"
                        detail = (
                            f"旧规则连续 {old_streak} 分钟（等待 "
                            f"{old_rule['wait_minutes']}）；新规则重算 "
                            f"{new_streak} 分钟（等待 {wait}），均未达门限"
                        )

                    conn.execute(
                        "UPDATE rule_switches SET episode_id=?, outcome=?, "
                        "outcome_text=?, detail=? WHERE id=?",
                        (episode_id, outcome, outcome_text, detail, switch_id),
                    )
                    conn.execute("DELETE FROM pending_switch WHERE id=1")
                    switch_row = conn.execute(
                        "SELECT * FROM rule_switches WHERE id=?", (switch_id,)
                    ).fetchone()
                    switch_record = dict(switch_row)
            finally:
                conn.close()
            snapshot = self.snapshot()
            return switch_record, snapshot

    # --------------------------------------------------------------- backfill
    #: 补账事件的去重键前缀，保证同一缺口无论重试多少次只补一次
    DEDUP_SAMPLE = "sample"
    DEDUP_SWITCH = "switch"

    def _backfill_tables_ready(self, conn: sqlite3.Connection) -> bool:
        need = {
            "samples",
            "episodes",
            "rule_versions",
            "rule_switches",
            "alert_events",
            "backfill_runs",
        }
        have = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        return need.issubset(have)

    def preview_backfill(self) -> dict[str, Any]:
        """只读预演：在不写库的前提下算出需要补记的事件清单与不可补账原因。"""
        conn = self._connect()
        try:
            if not self._backfill_tables_ready(conn):
                return {
                    "eligible": False,
                    "reason": "SQLite 卷缺少必要台账（采样/轮次/规则版本/切换台账），无法补账",
                    "planned": [],
                    "planned_count": 0,
                    "existing_events": 0,
                }
            plan, reason = self._build_backfill_plan(conn)
            return {
                "eligible": reason is None,
                "reason": reason,
                "planned": plan,
                "planned_count": len(plan),
                "existing_events": conn.execute(
                    "SELECT COUNT(*) AS c FROM alert_events"
                ).fetchone()["c"],
            }
        finally:
            conn.close()

    def _build_backfill_plan(
        self, conn: sqlite3.Connection
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        """依据轮次/切换/采样/规则台账重建“应当存在”的事件，剔除已存在的。

        纯只读、确定性：同样的台账输入永远得到同样的补账计划，
        因此中断重试不会重复（事件还带 dedup_key 唯一约束兜底）。
        """
        episodes = self._rows(conn, "SELECT * FROM episodes ORDER BY id ASC")
        if not episodes:
            return [], "没有告警轮次台账（episodes 为空），不存在需要补记的触发/解除事件"

        rules = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT * FROM rule_versions").fetchall()
        }
        samples = {
            s["seq"]: dict(s)
            for s in conn.execute("SELECT * FROM samples").fetchall()
        }
        switches = self._rows(conn, "SELECT * FROM rule_switches ORDER BY id ASC")
        existing_keys = {
            r["dedup_key"]
            for r in conn.execute(
                "SELECT dedup_key FROM alert_events WHERE dedup_key IS NOT NULL"
            ).fetchall()
        }
        existing_pairs = {
            (r["episode_id"], r["kind"])
            for r in conn.execute(
                "SELECT episode_id, kind FROM alert_events"
            ).fetchall()
        }

        # 引用完整性：补账必须能找到当时的规则与采样
        for ep in episodes:
            if ep["trigger_rule_id"] not in rules:
                return [], (
                    f"第 {ep['episode_no']} 轮引用的规则版本 "
                    f"#{ep['trigger_rule_id']} 已不存在，无法按当时规则补账"
                )
            if ep["triggered_seq"] not in samples:
                return [], (
                    f"第 {ep['episode_no']} 轮触发时刻（第 {ep['triggered_seq']} "
                    "分钟）的采样记录缺失，无法补账"
                )
            if ep["status"] == "resolved":
                if ep["resolved_seq"] not in samples:
                    return [], (
                        f"第 {ep['episode_no']} 轮解除时刻（第 {ep['resolved_seq']} "
                        "分钟）的采样记录缺失，无法补账"
                    )
        # 采样型事件以“该条采样当时生效的规则”为准（轮次中途可能发生过沿用切换）
        for seq, sm in samples.items():
            if sm.get("rule_version_id") is not None and sm["rule_version_id"] not in rules:
                return [], (
                    f"第 {seq} 分钟采样引用的规则版本 "
                    f"#{sm['rule_version_id']} 已不存在，无法按当时规则补账"
                )
        for sw in switches:
            if sw["old_rule_id"] not in rules or sw["new_rule_id"] not in rules:
                return [], (
                    f"切换台账 #{sw['id']} 引用的规则版本缺失，无法按当时规则补账"
                )

        # 切换台账按 (轮次, 分钟) 建索引，供区分“切换导致”与“采样导致”的事件
        switch_by_ep_seq: dict[tuple[int, int], dict[str, Any]] = {}
        for sw in switches:
            if sw["episode_id"] is not None:
                switch_by_ep_seq.setdefault(
                    (int(sw["episode_id"]), int(sw["seq"])), sw
                )

        plan: list[dict[str, Any]] = []

        def add_event(item: dict[str, Any]) -> None:
            if item["dedup_key"] in existing_keys:
                return
            if (item["episode_id"], item["kind"]) in existing_pairs:
                # 该轮这种事件已有流水（哪怕是老版本无 dedup_key 的行），不重复补
                return
            plan.append(item)

        for ep in episodes:
            trig_rule = rules[ep["trigger_rule_id"]]
            trig_sample = samples[ep["triggered_seq"]]
            trig_switch = switch_by_ep_seq.get((ep["id"], ep["triggered_seq"]))

            if trig_switch is not None and trig_switch["outcome"] == "triggered":
                sw = trig_switch
                new_rule = rules[sw["new_rule_id"]]
                add_event(
                    self._backfill_switch_event(
                        kind="trigger",
                        ep=ep,
                        sw=sw,
                        rule=new_rule,
                        sample=trig_sample,
                        streak=int(sw["new_streak"]),
                        reason_code=REASON_TRIGGER_RULE_SWITCH,
                        reason_text=(
                            f"【补账】新规则 {new_rule['threshold_gb']:g} GB / 等待 "
                            f"{new_rule['wait_minutes']} 分钟生效后，按历史重算已连续 "
                            f"{sw['new_streak']} 分钟低于新门限"
                        ),
                    )
                )
            else:
                # 采样触发：以触发采样当时记录的规则版本为准，缺失时回退到轮次触发规则
                trig_sample_rule = (
                    rules.get(trig_sample["rule_version_id"])
                    if trig_sample.get("rule_version_id") is not None
                    else None
                ) or trig_rule
                add_event(
                    self._backfill_sample_event(
                        kind="trigger",
                        ep=ep,
                        sample=trig_sample,
                        rule=trig_sample_rule,
                        streak=int(ep["trigger_streak"]),
                        reason_code=REASON_TRIGGER_LOW,
                        reason_text=(
                            f"【补账】连续 {ep['trigger_streak']} 分钟剩余空间低于门限 "
                            f"{trig_sample_rule['threshold_gb']:g} GB，达到等待时长 "
                            f"{trig_sample_rule['wait_minutes']} 分钟"
                        ),
                    )
                )

            if ep["status"] != "resolved":
                continue

            res_switch = switch_by_ep_seq.get((ep["id"], ep["resolved_seq"]))
            res_sample = samples[ep["resolved_seq"]]
            if res_switch is not None and res_switch["outcome"] == "resolved":
                sw = res_switch
                new_rule = rules[sw["new_rule_id"]]
                add_event(
                    self._backfill_switch_event(
                        kind="resolve",
                        ep=ep,
                        sw=sw,
                        rule=new_rule,
                        sample=res_sample,
                        streak=int(sw["new_streak"]),
                        reason_code=REASON_RESOLVE_RULE_SWITCH,
                        reason_text=(
                            f"【补账】新规则 {new_rule['threshold_gb']:g} GB / 等待 "
                            f"{new_rule['wait_minutes']} 分钟生效后，重算连续 "
                            f"{sw['new_streak']} 分钟，不再满足告警条件"
                        ),
                    )
                )
            else:
                # 采样解除：以解除采样当时生效的规则为准（可能已不同于触发规则）
                res_sample_rule = (
                    rules.get(res_sample["rule_version_id"])
                    if res_sample.get("rule_version_id") is not None
                    else None
                ) or trig_rule
                reason_code, reason_text, detail = self._resolve_reason(
                    res_sample, res_sample_rule
                )
                add_event(
                    self._backfill_sample_event(
                        kind="resolve",
                        ep=ep,
                        sample=res_sample,
                        rule=res_sample_rule,
                        streak=(
                            int(ep["resolve_streak"])
                            if ep["resolve_streak"] is not None
                            else 0
                        ),
                        reason_code=reason_code,
                        reason_text=f"【补账】{reason_text}",
                        detail_override=detail,
                    )
                )

        # 与快照一致的“实际发生顺序”：先分钟，再采样事件、后切换事件
        plan.sort(
            key=lambda e: (
                e["seq"],
                0 if e["origin_type"] == "sample" else 1,
                e["origin_id"],
            )
        )
        return plan, None

    def _backfill_sample_event(
        self,
        *,
        kind: str,
        ep: dict[str, Any],
        sample: dict[str, Any],
        rule: dict[str, Any],
        streak: int,
        reason_code: str,
        reason_text: str,
        detail_override: Optional[str] = None,
    ) -> dict[str, Any]:
        detail = detail_override or (
            f"补账重建：依据第 {sample['seq']} 分钟采样与规则版本 #{rule['id']} "
            f"（{rule['threshold_gb']:g}GB/{rule['wait_minutes']}min）"
        )
        return {
            "kind": kind,
            "seq": int(sample["seq"]),
            "minute_label": sample["minute_label"],
            "at": sample["created_at"],
            "episode_id": int(ep["id"]),
            "rule_version_id": int(rule["id"]),
            "streak": streak,
            "threshold_gb": float(rule["threshold_gb"]),
            "wait_minutes": int(rule["wait_minutes"]),
            "reason_code": reason_code,
            "reason_text": reason_text,
            "detail": detail,
            "origin_type": "sample",
            "origin_id": int(sample["id"]),
            "dedup_key": f"{self.DEDUP_SAMPLE}:{kind}:ep{ep['id']}:s{sample['id']}",
        }

    def _backfill_switch_event(
        self,
        *,
        kind: str,
        ep: dict[str, Any],
        sw: dict[str, Any],
        rule: dict[str, Any],
        sample: dict[str, Any],
        streak: int,
        reason_code: str,
        reason_text: str,
    ) -> dict[str, Any]:
        return {
            "kind": kind,
            "seq": int(sw["seq"]),
            "minute_label": sw["minute_label"],
            # 同一分钟内采样先于切换：事件时间锚定该分钟采样的落库时间
            "at": sample["created_at"],
            "episode_id": int(ep["id"]),
            "rule_version_id": int(rule["id"]),
            "streak": streak,
            "threshold_gb": float(rule["threshold_gb"]),
            "wait_minutes": int(rule["wait_minutes"]),
            "reason_code": reason_code,
            "reason_text": reason_text,
            "detail": (
                f"补账重建：依据规则切换台账 #{sw['id']}（{sw['old_threshold_gb']:g}GB/"
                f"{sw['old_wait_minutes']}min → {sw['new_threshold_gb']:g}GB/"
                f"{sw['new_wait_minutes']}min，结果 {sw['outcome']}）"
            ),
            "origin_type": "switch",
            "origin_id": int(sw["id"]),
            "dedup_key": f"{self.DEDUP_SWITCH}:{kind}:ep{ep['id']}:sw{sw['id']}",
        }

    def run_backfill(self) -> dict[str, Any]:
        """发起一次补账：重建缺失事件并在单个短事务内一次公布。

        并发与中断语义：
        * 重建与发布都在服务锁内串行，采样/换规则/查询只会短暂等待，
          接口全程可用，已有流水和新写流水照常可查；
        * 已有 running 补账时拒绝新请求（409）；
        * run 登记、事件插入、状态更新在同一个事务里提交，即“一次公布”：
          进程停机则整笔回滚，重启后该 run 标记 interrupted、可重试；
          事件带确定性 dedup_key 唯一约束，保证每条只补一次。
        """
        with self._lock:
            conn = self._connect()
            try:
                if not self._backfill_tables_ready(conn):
                    raise ServiceError(
                        "SQLite 卷缺少必要台账（采样/轮次/规则版本/切换台账），无法补账",
                        status=409,
                    )
                running = conn.execute(
                    "SELECT id FROM backfill_runs WHERE status='running'"
                ).fetchone()
                if running is not None:
                    raise ServiceError(
                        "已有补账任务正在执行，请等待其公布或在重启后重试",
                        status=409,
                    )
                plan, reason = self._build_backfill_plan(conn)
                # 没有轮次属于“没有缺口”而非数据损坏：记 empty 运行并正常返回
                if reason is not None and not reason.startswith("没有告警轮次台账"):
                    raise ServiceError(f"当前数据不满足补账条件：{reason}", status=409)

                run_cur = conn.execute(
                    """INSERT INTO backfill_runs
                       (started_at, status, planned_count, planned_keys, fingerprint, note)
                       VALUES (?, 'running', ?, ?, ?, '')""",
                    (
                        now_iso(),
                        len(plan),
                        json.dumps([p["dedup_key"] for p in plan], ensure_ascii=False),
                        self._plan_fingerprint(plan),
                    ),
                )
                run_id = int(run_cur.lastrowid)

                if not plan:
                    # 台账齐全但没有缺口（含“一个轮次都还没有”的干净库）：
                    # 记一笔 empty 运行，正常返回而不是当错误
                    conn.execute(
                        "UPDATE backfill_runs SET status='empty', finished_at=?, "
                        "note=? WHERE id=?",
                        (now_iso(), reason or "", run_id),
                    )
                    conn.commit()
                    return {
                        "run_id": run_id,
                        "status": "empty",
                        "inserted_count": 0,
                        "skipped_count": 0,
                        "planned_count": 0,
                        "message": "台账与事件流水一致，没有需要补记的事件",
                    }

                inserted = 0
                skipped = 0
                for item in plan:
                    # 发布前再校验一次：补账期间若并发写入了同类事件，跳过不补
                    dup = conn.execute(
                        "SELECT 1 FROM alert_events WHERE dedup_key=? "
                        "OR (episode_id=? AND kind=?) LIMIT 1",
                        (item["dedup_key"], item["episode_id"], item["kind"]),
                    ).fetchone()
                    if dup is not None:
                        skipped += 1
                        continue
                    conn.execute(
                        """INSERT INTO alert_events
                           (kind, seq, minute_label, at, episode_id, rule_version_id,
                            streak, threshold_gb, wait_minutes, reason_code, reason_text,
                            detail, origin_type, origin_id, dedup_key, backfill_run_id)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            item["kind"],
                            item["seq"],
                            item["minute_label"],
                            item["at"],
                            item["episode_id"],
                            item["rule_version_id"],
                            item["streak"],
                            item["threshold_gb"],
                            item["wait_minutes"],
                            item["reason_code"],
                            item["reason_text"],
                            item["detail"],
                            item["origin_type"],
                            item["origin_id"],
                            item["dedup_key"],
                            run_id,
                        ),
                    )
                    inserted += 1

                conn.execute(
                    "UPDATE backfill_runs SET status='published', finished_at=?, "
                    "inserted_count=?, skipped_count=? WHERE id=?",
                    (now_iso(), inserted, skipped, run_id),
                )
                conn.commit()
            finally:
                conn.close()

        return {
            "run_id": run_id,
            "status": "published",
            "inserted_count": inserted,
            "skipped_count": skipped,
            "planned_count": len(plan),
            "message": (
                f"补账完成：一次公布 {inserted} 条事件"
                + (f"，{skipped} 条因补账期间已有新流水而跳过" if skipped else "")
            ),
        }

    @staticmethod
    def _plan_fingerprint(plan: list[dict[str, Any]]) -> str:
        payload = [
            {
                "k": p["dedup_key"],
                "kind": p["kind"],
                "seq": p["seq"],
                "origin": f"{p['origin_type']}:{p['origin_id']}",
            }
            for p in plan
        ]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
