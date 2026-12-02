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
        self.svc = DrillService(os.path.join(self.tmpdir, "drill.db"))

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
    else:
        driver = EngineDriver()
        run_main_scenario(driver, r)
        run_boundary_scenario(driver, r)
    return r.summary()


if __name__ == "__main__":
    raise SystemExit(main())
