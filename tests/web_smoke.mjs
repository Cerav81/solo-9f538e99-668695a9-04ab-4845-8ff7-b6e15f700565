// 网页端 DOM 冒烟测试：用 jsdom 加载真实 index.html + static/app.js，
// 按“推荐演练路径”模拟点击与填表，验证前端接线与渲染。
//
// 依赖（仅测试用，不属于运行时交付依赖）：
//   npm install jsdom
// 运行：
//   BASE_URL=http://127.0.0.1:8011 node tests/web_smoke.mjs
// 也可通过 JSDOM_PATH 指定 jsdom 的 api.js 绝对路径（例如装在 /tmp 下）。

import { pathToFileURL } from "node:url";
import process from "node:process";

const BASE = process.env.BASE_URL || "http://127.0.0.1:8011";
const JSDOM_PATH =
  process.env.JSDOM_PATH || "jsdom"; // 默认走正常 node_modules 解析

const { JSDOM, VirtualConsole } = await import(
  JSDOM_PATH === "jsdom" ? "jsdom" : pathToFileURL(JSDOM_PATH).href
);

const failures = [];
let passes = 0;
function check(name, cond, detail = "") {
  if (cond) {
    passes += 1;
    console.log(`  PASS  ${name}`);
  } else {
    failures.push(`${name} :: ${detail}`);
    console.log(`  FAIL  ${name}  [${detail}]`);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(predicate, timeoutMs = 8000, label = "condition") {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      if (predicate()) return true;
    } catch {
      /* 渲染中途元素可能暂不可用 */
    }
    await sleep(60);
  }
  console.log(`  (wait timeout: ${label})`);
  return false;
}

// 先把后端数据重置为干净状态（用 Node 自带 fetch）
const resetRes = await fetch(`${BASE}/api/reset`, { method: "POST", body: "{}" });
check("测试前置：POST /api/reset 成功", resetRes.ok, `status=${resetRes.status}`);

const html = await (await fetch(`${BASE}/`)).text();
const virtualConsole = new VirtualConsole();
const pageErrors = [];
virtualConsole.on("jsdomError", (e) => pageErrors.push(`jsdomError: ${e.message}`));
virtualConsole.on("error", (...args) => pageErrors.push(`console.error: ${args.join(" ")}`));

const dom = new JSDOM(html, {
  url: `${BASE}/`,
  runScripts: "outside-only",
  pretendToBeVisual: true,
  virtualConsole,
});
const { window } = dom;

// 注入 fetch（jsdom 不带），指向真实后端
window.fetch = (url, opts = {}) =>
  fetch(new URL(url, `${BASE}/`).href, opts);
window.confirm = () => true;

// 加载并执行真实的 static/app.js
const jsSource = await (await fetch(`${BASE}/static/app.js`)).text();
window.eval(jsSource);
window.document.dispatchEvent(new window.Event("DOMContentLoaded", { bubbles: true }));

const $ = (id) => window.document.getElementById(id);
const text = (id) => ($(id)?.textContent || "").trim();

// 初始状态加载
await waitFor(() => text("health-text") === "服务正常", 8000, "health");
check("页面初始加载并连上后端", text("health-text") === "服务正常", text("health-text"));
check("初始规则卡片显示 50 GB / 3 分钟",
  text("stat-rule").includes("50") && text("stat-rule").includes("3"), text("stat-rule"));

async function submitSample(freeValue, { failed = false } = {}) {
  const radio = window.document.querySelector(
    `input[name="mode"][value="${failed ? "failed" : "ok"}"]`
  );
  radio.checked = true;
  radio.dispatchEvent(new window.Event("change", { bubbles: true }));
  if (!failed) {
    $("free-gb").value = String(freeValue);
  }
  const form = $("sample-form");
  form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
}

// 1) 三次低余量触发第 1 轮
await submitSample(45);
await waitFor(() => text("stat-seq") === "第 1 分钟", 5000, "seq1");
await submitSample(40);
await waitFor(() => text("stat-seq") === "第 2 分钟", 5000, "seq2");
await submitSample(35);
await waitFor(() => text("stat-seq") === "第 3 分钟", 5000, "seq3");
check("三次采样后进度为第 3 分钟", text("stat-seq") === "第 3 分钟", text("stat-seq"));
check("连续计数显示 3", text("stat-streak") === "3", text("stat-streak"));
await waitFor(() => text("stat-alert").includes("第 1 轮"), 5000, "alert ep1");
check("页面显示告警中·第 1 轮", text("stat-alert").includes("告警中") && text("stat-alert").includes("第 1 轮"), text("stat-alert"));
check("事件流水出现 1 条 trigger", text("events-count") === "1", text("events-count"));
check("轮次卡片渲染第 1 轮且为告警中",
  $("episodes-box").textContent.includes("第 1 轮") && $("episodes-box").textContent.includes("告警中"),
  $("episodes-box").textContent.slice(0, 200));

// 2) 读取历史并暂停换规则
$("btn-prepare").click();
await waitFor(() => !$("rule-pending").hidden && text("pending-count") === "3", 5000, "pending");
check("点击 prepare 后出现暂停面板且历史数=3",
  !$("rule-pending").hidden && text("pending-count") === "3",
  `hidden=${$("rule-pending").hidden} count=${text("pending-count")}`);
check("暂停横幅显示旧规则", $("pending-old-rule").textContent.includes("50"), $("pending-old-rule").textContent);
check("草稿回填当前规则 50/3", $("new-threshold").value === "50" && $("new-wait").value === "3",
  `${$("new-threshold").value}/${$("new-wait").value}`);

// 3) 暂停期间追加采样 30（旧规则判定）
await submitSample(30);
await waitFor(() => text("stat-seq") === "第 4 分钟", 5000, "seq4");
check("暂停中采样推进到第 4 分钟", text("stat-seq") === "第 4 分钟", text("stat-seq"));
check("旧规则下连续计数为 4", text("stat-streak") === "4", text("stat-streak"));
check("最近动作提示告警持续", $("last-action").textContent.includes("告警持续"), $("last-action").textContent);
check("事件仍只有 1 条（沿用前无新事件）", text("events-count") === "1", text("events-count"));

// 4) 改新规则 42/2 并生效
$("new-threshold").value = "42";
$("new-wait").value = "2";
$("new-threshold").dispatchEvent(new window.Event("input", { bubbles: true }));
$("new-wait").dispatchEvent(new window.Event("input", { bubbles: true }));
check("生效预览提示重算连续 3 分钟", $("apply-hint").textContent.includes("连续") && $("apply-hint").textContent.includes("3"),
  $("apply-hint").textContent);
$("btn-apply").click();
await waitFor(() => text("stat-rule").includes("42"), 5000, "rule42");
check("生效后当前规则显示 42 GB / 2 分钟",
  text("stat-rule").includes("42") && text("stat-rule").includes("2"), text("stat-rule"));
check("重算连续为 3", text("stat-streak") === "3", text("stat-streak"));
check("切换后仍告警且沿用第 1 轮",
  text("stat-alert").includes("第 1 轮"), text("stat-alert"));
check("轮次卡片出现“沿用/延续”说明", $("episodes-box").textContent.includes("沿用"),
  $("episodes-box").textContent.slice(0, 300));
check("事件流水仍为 1 条（沿用同一轮）", text("events-count") === "1", text("events-count"));
check("切换记录表显示“沿用同一轮”",
  $("switches-tbody").textContent.includes("沿用同一轮"), $("switches-tbody").textContent.slice(0, 200));

// 5) 模拟采样失败 → 打断、解除
await submitSample(null, { failed: true });
await waitFor(() => text("stat-seq") === "第 5 分钟", 5000, "seq5");
check("失败采样推进到第 5 分钟", text("stat-seq") === "第 5 分钟", text("stat-seq"));
check("失败后连续计数归零", text("stat-streak") === "0", text("stat-streak"));
await waitFor(() => text("stat-alert") === "正常", 5000, "alert clear");
check("页面告警状态变为正常", text("stat-alert") === "正常", text("stat-alert"));
check("轮次卡片显示解除原因：采样失败打断",
  $("episodes-box").textContent.includes("采样失败打断"), $("episodes-box").textContent.slice(0, 400));
check("事件流水变为 2 条（trigger+resolve）", text("events-count") === "2", text("events-count"));
check("采样历史包含失败徽章", $("samples-tbody").textContent.includes("采样失败"), "samples tbody");

// 5b) 停机补账面板：无缺口时的预演与一次公布
$("btn-backfill-preview").click();
await waitFor(() => $("backfill-status").textContent.includes("没有需要补记的缺口"), 5000, "backfill preview empty");
check("预演按钮可用且无缺口时给出明确提示",
  $("backfill-status").textContent.includes("没有需要补记的缺口"),
  $("backfill-status").textContent);
$("btn-backfill-run").click();
await waitFor(() => $("backfill-runs-box").textContent.includes("无缺口"), 5000, "backfill empty run");
check("发起补账后运行记录表出现一笔“无缺口”运行",
  $("backfill-runs-box").textContent.includes("无缺口")
  && $("backfill-runs-box").textContent.includes("0 / 0 / 0"),
  $("backfill-runs-box").textContent.slice(0, 200));
check("事件流水表渲染来源列（本流程事件均来自采样）",
  $("events-tbody").textContent.includes("来源：采样"),
  $("events-tbody").textContent.slice(0, 200));
check("实时事件不显示补账徽章",
  !$("events-tbody").textContent.includes("补账"),
  $("events-tbody").textContent.slice(0, 200));

// 6) 重置按钮（confirm 已桩为 true）
$("btn-reset").click();
await waitFor(() => text("stat-seq") === "第 0 分钟", 5000, "reset");
check("网页重置后回到第 0 分钟/默认规则",
  text("stat-seq") === "第 0 分钟" && text("stat-rule").includes("50"),
  `${text("stat-seq")} / ${text("stat-rule")}`);

await sleep(200);
check("整个前端过程无 jsdom/脚本错误", pageErrors.length === 0, pageErrors.join(" | "));

console.log(`\n网页冒烟结果：${passes} 通过，${failures.length} 失败`);
if (failures.length) {
  for (const f of failures) console.log(`  - ${f}`);
  process.exit(1);
}
console.log("网页端点击流程全部通过 ✅");
