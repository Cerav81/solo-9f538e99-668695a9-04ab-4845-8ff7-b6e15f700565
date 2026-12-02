#!/usr/bin/env python3
"""磁盘余量告警演练台 —— 交付前场景核对脚本（仅用标准库）。

两种用法：

  1) 直接核对领域服务 + SQLite（不需要 Flask）：
       python3 tests/verify_flow.py --engine

  2) 核对正在运行的 HTTP 服务（Flask/gunicorn，与容器内同一路由）：
       python3 tests/verify_flow.py --http http://127.0.0.1:8011

覆盖任务要求的关键路径：
  * 连续低于门限达等待时长才触发；
  * 采样失败打断计时并解除已活跃告警；
  * 换规则先读历史并暂停，暂停期间旧规则照常判定新采样；
  * 新规则生效按历史重算连续分钟（算到生效前最后一次采样）；
  * 切换前后都告警 -> 沿用同一轮，不新增触发/解除；
  * 状态变化才记 trigger/resolve，历史记录保留；
  * 切换导致新触发 / 切换导致解除 / 取消 / 参数校验 / 边界（等于门限）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from drill.engine import DrillService, ServiceError  # noqa: E402


class CheckRunner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    def check(self, name: str, cond: bool, detail: object = "") -> None:
        if cond:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed += 1
            self.failures.append(f"{name} :: {detail}")
            print(f"  FAIL  {name}  [{detail}]")

    def summary(self) -> int:
        print(f"\n结果：{self.passed} 通过，{self.failed} 失败")
        if self.failures:
            print("失败项：")
            for f in self.failures:
                print(f"  - {f}")
            return 1
        print("全部核对通过 ✅")
        return 0


class EngineDriver:
    mode = "engine"

    def __init__(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="disk-drill-check-")
        self.db_path = os.path.join(self.tmpdir, "drill.db")
        self.svc = DrillService(self.db_path)

    def state(self) -> dict:
        return self.svc.snapshot()

    def sample(self, free=None, failed=False, note=""):
        return self.svc.add_sample(failed=failed, free_gb=free, note=note)

    def prepare(self) -> None:
        self.svc.prepare_switch()

    def apply(self, threshold, wait) -> dict:
        switch, _ = self.svc.apply_switch(threshold, wait)
        return switch

    def cancel(self) -> None:
        self.svc.cancel_switch()

    def reset(self) -> None:
        self.svc.reset()

    def preview(self) -> dict:
        return self.svc.preview_backfill()

    def backfill(self) -> dict:
        return self.svc.run_backfill()

    def reopen(self) -> None:
        """模拟进程重启：用同一个 SQLite 文件新建服务实例。"""
        self.svc = DrillService(self.db_path)

    def raw_sql(self, sql: str, args=()):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    def expect_error(self, fn):
        try:
            fn()
        except ServiceError as e:
            return f"ServiceError({e.status}): {e}"
        except Exception as e:  # noqa: BLE001
            return f"{type(e).__name__}: {e}"
        return None


class HttpDriver:
    mode = "http"

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def _request(self, method: str, path: str, body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": raw}
            payload["_http_status"] = e.code
            raise _HttpError(e.code, payload.get("error", raw), payload) from None

    def state(self) -> dict:
        _, data = self._request("GET", "/api/state")
        return data["state"]

    def sample(self, free=None, failed=False, note=""):
        body = {"failed": failed, "note": note}
        if not failed:
            body["free_gb"] = free
        _, data = self._request("POST", "/api/samples", body)
        return data["result"]

    def prepare(self) -> None:
        self._request("POST", "/api/rule-switch/prepare", {})

    def apply(self, threshold, wait) -> dict:
        _, data = self._request(
            "POST", "/api/rule-switch/apply",
            {"threshold_gb": threshold, "wait_minutes": wait},
        )
        return data["switch"]

    def cancel(self) -> None:
        self._request("POST", "/api/rule-switch/cancel", {})

    def reset(self) -> None:
        self._request("POST", "/api/reset", {})

    def preview(self) -> dict:
        _, data = self._request("GET", "/api/backfill/preview")
        return data["preview"]

    def backfill(self) -> dict:
        _, data = self._request("POST", "/api/backfill/run", {})
        return data["result"]

    def expect_error(self, fn):
        try:
            fn()
        except _HttpError as e:
            return f"HTTP {e.status}: {e.message}"
        except Exception as e:  # noqa: BLE001
            return f"{type(e).__name__}: {e}"
        return None

    def raw_get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")


class _HttpError(Exception):
    def __init__(self, status: int, message: str, payload: dict) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload


def run_main_scenario(driver, r: CheckRunner) -> None:
    print(f"\n== 主场景（driver={driver.mode}）：触发 → 暂停换规则 → 暂停中追加采样 → 生效重算沿用同一轮 → 中断 ==")

    driver.reset()
    s = driver.state()
    r.check("初始规则为 50 GB / 3 分钟",
            s["active_rule"]["threshold_gb"] == 50 and s["active_rule"]["wait_minutes"] == 3,
            s["active_rule"])
    r.check("初始无样本/无轮次", s["counts"]["samples"] == 0 and s["counts"]["episodes"] == 0)

    # 三条低余量（45/40/35 均 < 50）
    for free in (45, 40, 35):
        driver.sample(free=free)
    s = driver.state()
    r.check("三次采样后 seq=3（推进 3 分钟）", s["clock"]["latest_seq"] == 3, s["clock"])
    r.check("连续低于 50 门限 = 3 分钟", s["streak"] == 3, s["streak"])
    r.check("达到等待时长 → 告警中", s["alert_active"] is True)
    r.check("恰好 1 个告警轮次且为 active",
            len(s["episodes"]) == 1 and s["episodes"][0]["status"] == "active"
            and s["episodes"][0]["episode_no"] == 1, s["episodes"])
    ep1_id = s["episodes"][0]["id"]
    triggers = [e for e in s["events"] if e["kind"] == "trigger"]
    r.check("恰好 1 条 trigger 事件", len(triggers) == 1, s["events"])
    r.check("trigger 归属第 1 轮", triggers[0]["episode_id"] == ep1_id if triggers else False)

    # 读取历史并暂停
    driver.prepare()
    s = driver.state()
    r.check("prepare 后存在 pending 会话", s["pending"] is not None)
    r.check("pending 记录已读历史 3 条", s["pending"] and s["pending"]["history_count"] == 3, s["pending"])
    r.check("暂停期间生效规则仍是旧规则 #1(50/3)",
            s["active_rule"]["id"] == 1 and s["active_rule"]["threshold_gb"] == 50,
            s["active_rule"])

    # 暂停期间追加一次采样 —— 必须按旧规则判定
    result = driver.sample(free=30, note="换规则暂停期间的采样")
    s = driver.state()
    r.check("暂停中追加采样后 seq=4", s["clock"]["latest_seq"] == 4)
    r.check("旧规则下连续计数 = 4", s["streak"] == 4, s["streak"])
    r.check("旧规则下告警持续且仍是第 1 轮",
            s["alert_active"] and s["active_episode"] is not None
            and s["active_episode"]["id"] == ep1_id, s["active_episode"])
    r.check("暂停中采样不产生状态事件（仍只有 1 条 trigger）",
            len(s["events"]) == 1 and s["events"][0]["kind"] == "trigger", s["events"])
    r.check("该次采样 result.transition 为空", result.get("transition") is None, result)

    # 新规则 42 GB / 2 分钟生效：
    # 历史 [45,40,35,30] 对 <42 重放：45 不低于→0；40→1；35→2；30→3
    switch = driver.apply(42, 2)
    s = driver.state()
    r.check("生效后 pending 清除", s["pending"] is None)
    r.check("新规则为 #2 = 42 GB / 2 分钟",
            s["active_rule"]["id"] == 2
            and s["active_rule"]["threshold_gb"] == 42
            and s["active_rule"]["wait_minutes"] == 2, s["active_rule"])
    r.check("按新门限重算连续 = 3（算到第 4 分钟最后采样）", s["streak"] == 3, s["streak"])
    r.check("新规则下仍告警（3 >= 2）", s["alert_active"] is True)
    r.check("切换前后都告警 → 沿用同一轮 ep1",
            s["active_episode"] is not None and s["active_episode"]["id"] == ep1_id,
            s["active_episode"])
    r.check("ep1 跨切换延续计数 = 1",
            s["active_episode"] and s["active_episode"]["continued_through_switch"] == 1,
            s["active_episode"])
    r.check("沿用同一轮时不新增任何事件（仍 1 条 trigger）",
            len(s["events"]) == 1, s["events"])
    r.check("切换台账 outcome=continued 且关联 ep1",
            switch["outcome"] == "continued" and switch["episode_id"] == ep1_id, switch)
    r.check("切换台账保留 old_streak=4 / new_streak=3",
            switch["old_streak"] == 4 and switch["new_streak"] == 3, switch)
    r.check("切换台账记录 old_alert=1 / new_alert=1",
            switch["old_alert"] == 1 and switch["new_alert"] == 1, switch)
    r.check("规则切换记录共 1 条", s["counts"]["switches"] == 1)

    # 一次采样中断：模拟失败
    result = driver.sample(failed=True, note="演练：Agent 超时")
    s = driver.state()
    r.check("失败采样后 seq=5（时钟仍推进）", s["clock"]["latest_seq"] == 5)
    r.check("失败打断计时 → streak=0", s["streak"] == 0, s["streak"])
    r.check("失败后告警状态变为正常", s["alert_active"] is False)
    ep1_after = [e for e in s["episodes"] if e["id"] == ep1_id][0]
    r.check("第 1 轮以 sample_failed 原因解除",
            ep1_after["status"] == "resolved" and ep1_after["resolve_reason"] == "sample_failed",
            ep1_after)
    r.check("事件流水追加 resolve（共 2 条）",
            len(s["events"]) == 2 and s["events"][-1]["kind"] == "resolve"
            and s["events"][-1]["reason_code"] == "sample_failed", s["events"])
    r.check("采样返回 transition=resolve",
            result.get("transition") and result["transition"]["kind"] == "resolve", result)
    r.check("失败样本 free_gb 为空且 status=failed",
            s["latest_sample"]["status"] == "failed" and s["latest_sample"]["free_gb"] is None,
            s["latest_sample"])
    r.check("已有记录全部保留（1 轮 + 2 事件 + 1 切换）",
            s["counts"]["episodes"] == 1 and s["counts"]["triggers"] == 1
            and s["counts"]["resolves"] == 1 and s["counts"]["switches"] == 1,
            s["counts"])

    # 恢复到高余量采样：不应再产生事件
    driver.sample(free=90)
    s = driver.state()
    r.check("高余量采样后 streak=0、无活跃轮、事件仍 2 条",
            s["streak"] == 0 and s["active_episode"] is None and len(s["events"]) == 2)

    # 新规则 42/2 下重新累积：40(+1) 不触发，38(+2) 触发第 2 轮
    driver.sample(free=40)
    s = driver.state()
    r.check("40 < 42 连续 1 分钟，未达 2 不触发",
            s["streak"] == 1 and s["active_episode"] is None and s["counts"]["triggers"] == 1,
            (s["streak"], s["active_episode"]))
    driver.sample(free=38)
    s = driver.state()
    r.check("再采 38 后连续 2 分钟 → 触发第 2 轮",
            s["streak"] == 2 and s["alert_active"]
            and s["active_episode"] and s["active_episode"]["episode_no"] == 2,
            s["active_episode"])
    ep2_id = s["active_episode"]["id"]
    r.check("新增 trigger 事件归属 ep2（共 3 事件）",
            len(s["events"]) == 3 and s["events"][-1]["kind"] == "trigger"
            and s["events"][-1]["episode_id"] == ep2_id, s["events"])

    # 第二次换规则：门限降到 10/等待 1 → 历史中没有 <10 的样本 → 重算 0 → 切换即解除
    driver.prepare()
    sw2 = driver.apply(10, 1)
    s = driver.state()
    r.check("降门限生效后重算 streak=0", s["streak"] == 0, s["streak"])
    r.check("切换后不再告警", s["alert_active"] is False)
    ep2_after = [e for e in s["episodes"] if e["id"] == ep2_id][0]
    r.check("第 2 轮因 rule_switch_cleared 解除",
            ep2_after["status"] == "resolved"
            and ep2_after["resolve_reason"] == "rule_switch_cleared", ep2_after)
    r.check("追加 resolve 事件（共 4 条）",
            len(s["events"]) == 4 and s["events"][-1]["kind"] == "resolve", s["events"])
    r.check("第二次切换 outcome=resolved 且关联 ep2",
            sw2["outcome"] == "resolved" and sw2["episode_id"] == ep2_id, sw2)
    r.check("台账累计 2 轮 / 4 事件 / 2 切换，旧记录保留",
            s["counts"]["episodes"] == 2 and len(s["events"]) == 4
            and s["counts"]["switches"] == 2, s["counts"])

    # 取消换规则
    driver.prepare()
    s = driver.state()
    r.check("再次 prepare 出现 pending", s["pending"] is not None)
    driver.cancel()
    s = driver.state()
    r.check("cancel 后 pending 清除且规则保持 #3(10/1)",
            s["pending"] is None and s["active_rule"]["id"] == 3
            and s["active_rule"]["threshold_gb"] == 10, s["active_rule"])

    # 错误路径
    err = driver.expect_error(lambda: driver.apply(50, 3))
    r.check("无 pending 时 apply 被拒绝（409）", err is not None and "409" in err, err)

    driver.prepare()
    err = driver.expect_error(lambda: driver.apply(0, 3))
    r.check("门限 0 被拒绝", err is not None and "门限" in err, err)
    err = driver.expect_error(lambda: driver.apply(50, 0))
    r.check("等待 0 被拒绝", err is not None and "等待时长" in err, err)
    err = driver.expect_error(lambda: driver.apply(50, 2.5))
    r.check("等待小数被拒绝", err is not None and "整数" in err, err)
    driver.cancel()

    err = driver.expect_error(lambda: driver.sample(free=None, failed=False))
    r.check("正常采样不填剩余空间被拒绝", err is not None and "剩余空间" in err, err)


def run_boundary_scenario(driver, r: CheckRunner) -> None:
    print(f"\n== 边界与打断场景（driver={driver.mode}）：等于门限 / 未告警时失败打断 ==")
    driver.reset()

    driver.sample(free=50)  # 默认门限正好 50：严格低于才算
    s = driver.state()
    r.check("剩余 == 门限不计连续（严格 <）", s["streak"] == 0 and not s["alert_active"], s["streak"])

    driver.sample(free=49.9)
    s = driver.state()
    r.check("49.9 < 50 计 1 分钟", s["streak"] == 1)

    driver.sample(failed=True)  # 尚未触发就失败：打断计时
    s = driver.state()
    r.check("未告警时失败也把计数清零", s["streak"] == 0 and s["active_episode"] is None)

    driver.sample(free=40)
    driver.sample(free=40)
    s = driver.state()
    r.check("打断后重新累计 2 分钟仍未到默认等待 3",
            s["streak"] == 2 and s["counts"]["episodes"] == 0, s["streak"])

    driver.sample(free=40)
    s = driver.state()
    r.check("第 3 分钟才触发（等待时长语义）",
            s["streak"] == 3 and s["alert_active"] and s["counts"]["triggers"] == 1)

    # 恢复高于门限 -> 解除，原因 recovered
    driver.sample(free=80)
    s = driver.state()
    r.check("回升至门限以上 → 解除且原因为 recovered",
            not s["alert_active"]
            and s["episodes"][0]["status"] == "resolved"
            and s["episodes"][0]["resolve_reason"] == "recovered",
            s["episodes"][0])

    # 快照必须可 JSON 序列化（HTTP 层依赖）
    try:
        json.dumps(s, ensure_ascii=False)
        r.check("snapshot 可 JSON 序列化", True)
    except Exception as e:  # noqa: BLE001
        r.check("snapshot 可 JSON 序列化", False, e)


def run_backfill_engine_scenario(driver: EngineDriver, r: CheckRunner) -> None:
    print("\n== 补账场景（仅 engine 直连）：停机丢流水 → 重建 → 同分钟顺序 → 中断重试 ==")
    driver.reset()

    # 造一份含四种事件来源的台账：
    #  ep1: 采样触发(seq3) → 切换沿用(seq4, continued, 无事件) → 采样失败解除(seq5)
    #  ep2: 采样触发(seq8) → 同分钟切换解除(seq8, switch)
    for free in (45, 40, 35):
        driver.sample(free=free)
    driver.prepare()
    driver.sample(free=30)
    sw_continue = driver.apply(42, 2)
    driver.sample(failed=True)
    driver.sample(free=90)
    driver.sample(free=40)
    driver.sample(free=38)
    ep2 = driver.state()["active_episode"]
    driver.prepare()
    sw_resolve = driver.apply(10, 1)

    s = driver.state()
    r.check("补账前置：共 2 轮 / 4 事件 / 2 切换",
            s["counts"]["episodes"] == 2 and len(s["events"]) == 4
            and s["counts"]["switches"] == 2, s["counts"])
    r.check("continued 切换不产生事件（seq4 无事件）",
            not any(e["seq"] == 4 for e in s["events"]))
    r.check("实时事件带来源标记（sample/switch）",
            {e["origin_type"] for e in s["events"]} == {"sample", "switch"},
            [(e["kind"], e["origin_type"]) for e in s["events"]])
    r.check("实时事件不是补账事件（backfilled=false）",
            all(e["backfilled"] is False for e in s["events"]))

    # 模拟停机：alert_events 整表丢失，其余四张台账完好
    driver.raw_sql("DELETE FROM alert_events")
    driver.reopen()  # 重启进程：init_db 迁移 + interrupted 恢复

    pv = driver.preview()
    r.check("丢流水后 preview 合格且计划补 4 条",
            pv["eligible"] and pv["planned_count"] == 4
            and pv["existing_events"] == 0, pv)
    r.check("补账计划按当时原因还原（continuous_low/sample_failed/rule_switch_cleared）",
            sorted(p["reason_code"] for p in pv["planned"])
            == sorted(["continuous_low", "sample_failed", "continuous_low",
                       "rule_switch_cleared"]),
            [p["reason_code"] for p in pv["planned"]])
    r.check("补账计划带确定性 dedup_key",
            all(p["dedup_key"] for p in pv["planned"]))

    run = driver.backfill()
    r.check("补账一次公布 4 条",
            run["status"] == "published" and run["inserted_count"] == 4, run)
    s = driver.state()
    r.check("补后事件总数恢复为 4 且全部带 backfilled 标记",
            len(s["events"]) == 4 and s["counts"]["backfilled_events"] == 4,
            s["counts"])
    r.check("补账运行留痕（backfill_runs=1，状态 published）",
            s["counts"]["backfill_runs"] == 1
            and s["backfill"]["last_run"]["status"] == "published",
            s["backfill"])

    # 同分钟（seq8）实际发生顺序：采样 trigger 在前，切换 resolve 在后
    seq8 = [e for e in s["events"] if e["seq"] == 8]
    r.check("同分钟事件按实际顺序：采样触发 → 切换解除",
            len(seq8) == 2 and seq8[0]["kind"] == "trigger"
            and seq8[0]["origin_type"] == "sample"
            and seq8[1]["kind"] == "resolve"
            and seq8[1]["origin_type"] == "switch",
            [(e["kind"], e["origin_type"]) for e in seq8])
    r.check("切换解除事件关联到切换台账 id",
            seq8[1]["origin_id"] == sw_resolve["id"], seq8[1])
    r.check("切换前后状态相同的沿用切换不补事件（仍无 seq4 事件）",
            not any(e["seq"] == 4 for e in s["events"]))
    r.check("补账事件规则取自当时规则版本（threshold/wait 非空且为数值）",
            all(e["threshold_gb"] and e["wait_minutes"] for e in s["events"]))

    # 幂等：再补一次为空，不新增
    run2 = driver.backfill()
    r.check("重复补账返回 empty 且 0 新增",
            run2["status"] == "empty" and run2["inserted_count"] == 0, run2)
    r.check("重试后事件仍为 4 条（每条只补一次）",
            len(driver.state()["events"]) == 4)

    # 补账期间采样/换规则照常，新流水与旧流水都可查
    sample_res = driver.sample(5)   # 规则 10/1 下 5<10，采样触发新一轮
    driver.prepare()
    sw3 = driver.apply(60, 1)       # 已告警 → continued，不产生新事件
    s = driver.state()
    r.check("补账后仍可采样、换规则（样本 9 条、切换 3 次）",
            s["counts"]["samples"] == 9 and s["counts"]["switches"] == 3,
            s["counts"])
    r.check("补账后采样返回的实时 transition 正常",
            sample_res["transition"] is not None
            and sample_res["transition"]["kind"] == "trigger", sample_res)
    new_events = [e for e in s["events"] if not e["backfilled"]]
    r.check("补账后新写流水不带补账标记且与补账流水在同一快照可查",
            len(new_events) >= 1
            and any(e["origin_type"] == "sample" for e in new_events)
            and sw3["outcome"] == "continued",
            [(e["kind"], e["backfilled"], e["origin_type"]) for e in new_events])

    # 部分缺口：只删一条，补账只补缺的那一条
    driver.raw_sql(
        "DELETE FROM alert_events WHERE kind='resolve' AND seq=? AND origin_type='switch'",
        (sw_resolve["seq"],),
    )
    pv = driver.preview()
    r.check("部分缺口 preview 只剩 1 条计划",
            pv["eligible"] and pv["planned_count"] == 1
            and pv["planned"][0]["dedup_key"].startswith("switch:resolve:"),
            pv)
    run3 = driver.backfill()
    r.check("部分缺口只补 1 条，其余不动",
            run3["inserted_count"] == 1 and run3["skipped_count"] == 0, run3)

    # 中断恢复：造一笔停机时未完成的 running，重启后应变 interrupted 且可重试
    driver.raw_sql("DELETE FROM alert_events WHERE backfill_run_id IS NOT NULL")
    driver.raw_sql(
        "INSERT INTO backfill_runs(started_at,status,planned_count) "
        "VALUES('2026-12-02T00:00:00','running',4)"
    )
    driver.reopen()
    last = driver.state()["backfill"]["last_run"]
    r.check("重启后未完成的补账被标记为 interrupted",
            last["status"] == "interrupted", last)
    run4 = driver.backfill()
    r.check("中断后可重试且一次公布全部缺口",
            run4["status"] == "published" and run4["inserted_count"] == 4, run4)
    r.check("中断重试后再补仍为 empty（不重复）",
            driver.backfill()["status"] == "empty")

    # 规则归属：轮次中途 continued 切换后，采样解除须按“解除当时的新规则”补记
    driver.reset()
    for free in (45, 40, 35):
        driver.sample(free=free)
    driver.prepare()
    driver.apply(42, 2)                 # continued：ep1 沿用，规则升到 #2(42/2)
    driver.sample(80)                   # >=42 采样解除，实时事件规则应为 #2
    s = driver.state()
    live_resolve = next(e for e in s["events"] if e["kind"] == "resolve")
    r.check("实时采样解除按当时新规则（#2 42/2，recovered）",
            live_resolve["rule_version_id"] == 2
            and live_resolve["threshold_gb"] == 42
            and live_resolve["reason_code"] == "recovered", live_resolve)
    driver.raw_sql("DELETE FROM alert_events")
    driver.reopen()
    driver.backfill()
    evs = driver.state()["events"]
    bf_trigger = next(e for e in evs if e["kind"] == "trigger")
    bf_resolve = next(e for e in evs if e["kind"] == "resolve")
    r.check("补账触发事件按触发当时规则（#1 50/3）",
            bf_trigger["rule_version_id"] == 1 and bf_trigger["threshold_gb"] == 50,
            bf_trigger)
    r.check("补账解除事件按解除当时规则（#2 42/2），与实时路径一致",
            bf_resolve["rule_version_id"] == 2 and bf_resolve["threshold_gb"] == 42
            and bf_resolve["wait_minutes"] == 2 and bf_resolve["reason_code"] == "recovered",
            bf_resolve)

    # 不合格数据：引用的规则版本缺失 -> 拒绝（409），preview 不合格
    driver.raw_sql("DELETE FROM rule_versions")
    driver.reopen()
    pv = driver.preview()
    r.check("规则版本缺失时 preview 不合格并给出原因",
            pv["eligible"] is False and "规则版本" in (pv["reason"] or ""), pv)
    err = driver.expect_error(lambda: driver.backfill())
    r.check("引用不完整时补账被拒绝（409）", err and "409" in err, err)

    # reset 清掉补账痕迹
    driver.reset()
    s = driver.state()
    r.check("reset 清空补账运行与补账事件计数",
            s["counts"]["backfill_runs"] == 0
            and s["counts"]["backfilled_events"] == 0, s["counts"])
    r.check("干净库 preview 不合格原因为无轮次，run 返回 empty",
            driver.preview()["eligible"] is False
            and driver.backfill()["status"] == "empty")


def run_backfill_http_scenario(driver, r: CheckRunner) -> None:
    print(f"\n== 补账场景（driver={driver.mode}，HTTP 路由级）：接口、同分钟顺序、幂等 ==")
    driver.reset()
    for free in (45, 40, 35):
        driver.sample(free=free)
    driver.prepare()
    driver.sample(free=30)
    driver.apply(42, 2)
    driver.sample(failed=True)
    driver.sample(free=90)
    driver.sample(free=40)
    driver.sample(free=38)
    driver.prepare()
    driver.apply(10, 1)
    before = len(driver.state()["events"])
    r.check("HTTP 前置：4 条事件", before == 4, before)

    # 通过 HTTP 无法直接删表，这里验证接口契约：无缺口时 preview/run 的行为
    pv = driver.preview()
    r.check("GET /api/backfill/preview 返回合格且无缺口",
            pv["eligible"] and pv["planned_count"] == 0, pv)
    run = driver.backfill()
    r.check("POST /api/backfill/run 无缺口时返回 empty",
            run["status"] == "empty" and run["inserted_count"] == 0, run)
    s = driver.state()
    r.check("空补账也在 backfill_runs 留痕",
            s["counts"]["backfill_runs"] == 1
            and s["backfill"]["last_run"]["status"] == "empty")
    r.check("快照事件包含 backfilled/origin_type 字段",
            all("backfilled" in e and "origin_type" in e for e in s["events"]))
    # 同分钟顺序在实时路径同样成立（seq8：采样 trigger → 切换 resolve）
    seq8 = [e for e in s["events"] if e["seq"] == 8]
    r.check("HTTP 快照同分钟顺序正确",
            [(e["kind"], e["origin_type"]) for e in seq8]
            == [("trigger", "sample"), ("resolve", "switch")], seq8)


def run_http_assets(driver: HttpDriver, r: CheckRunner) -> None:
    print("\n== HTTP 页面与静态资源 ==")
    try:
        status, html = driver.raw_get("/")
        r.check("GET / 返回 200 且含页面标题",
                status == 200 and "磁盘余量告警演练台" in html and "/static/app.js" in html,
                f"status={status}")
        status, js = driver.raw_get("/static/app.js")
        r.check("GET /static/app.js 可访问且含交互逻辑",
                status == 200 and "rule-switch/apply" in js and "addEventListener" in js,
                f"status={status}")
        status, css = driver.raw_get("/static/styles.css")
        r.check("GET /static/styles.css 可访问", status == 200 and "--primary" in css, f"status={status}")
        status, hz = driver.raw_get("/healthz")
        try:
            hz_json = json.loads(hz)
            hz_ok = status == 200 and hz_json.get("ok") is True
        except json.JSONDecodeError:
            hz_ok = False
        r.check("GET /healthz 健康检查正常", hz_ok, hz[:120])
    except Exception as e:  # noqa: BLE001
        r.check("HTTP 资源检查", False, repr(e))


def main() -> int:
    parser = argparse.ArgumentParser(description="磁盘余量告警演练台场景核对")
    parser.add_argument("--engine", action="store_true", help="直连服务层 + 临时 SQLite（默认）")
    parser.add_argument("--http", metavar="BASE_URL", help="核对运行中的 HTTP 服务，如 http://127.0.0.1:8011")
    args = parser.parse_args()

    r = CheckRunner()
    if args.http:
        driver = HttpDriver(args.http)
        run_http_assets(driver, r)
        run_main_scenario(driver, r)
        run_boundary_scenario(driver, r)
        run_backfill_http_scenario(driver, r)
    else:
        driver = EngineDriver()
        run_main_scenario(driver, r)
        run_boundary_scenario(driver, r)
        run_backfill_engine_scenario(driver, r)
    return r.summary()


if __name__ == "__main__":
    raise SystemExit(main())
