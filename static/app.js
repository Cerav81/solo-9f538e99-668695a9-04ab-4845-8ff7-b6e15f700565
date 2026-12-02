/* 磁盘余量告警演练台 —— 原生 JS，无构建步骤、无外部依赖。 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  data: null,
  pendingDraftKey: null, // 仅当换规则会话变化时才用服务端草稿回填输入框
  toastTimer: null,
};

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtNum(v) {
  if (v === null || v === undefined) return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, "");
}

function toast(message, type = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast show ${type}`.trim();
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => {
    el.className = "toast";
  }, 4200);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    /* 非 JSON 响应 */
  }
  if (!res.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `请求失败（HTTP ${res.status}）`);
  }
  return data;
}

function scrollToBottomIfNear(el) {
  if (!el) return;
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  if (nearBottom) el.scrollTop = el.scrollHeight;
}

/* 与后端 evaluate_streak 同语义的前端预览 */
function replayStreak(samples, threshold) {
  let streak = 0;
  for (const s of samples) {
    if (s.status === "ok" && s.free_gb !== null && s.free_gb !== undefined &&
        Number(s.free_gb) < Number(threshold)) {
      streak += 1;
    } else {
      streak = 0;
    }
  }
  return streak;
}

/* ---------------------------------------------------------------- render */

function render() {
  const s = state.data;
  if (!s) return;
  const rule = s.active_rule;
  const c = s.clock;

  /* 顶部状态卡 */
  $("stat-seq").textContent = `第 ${c.latest_seq} 分钟`;
  $("stat-clock").textContent = `当前模拟时刻 ${c.latest_label}（起点 ${c.base_label}）`;

  $("stat-rule").textContent = `${fmtNum(rule.threshold_gb)} GB / ${rule.wait_minutes} 分钟`;
  $("stat-rule-sub").textContent =
    `规则 #${rule.id} · 自第 ${rule.created_seq} 分钟（${rule.created_label}）生效` +
    (rule.note ? ` · ${rule.note}` : "");

  $("stat-streak").textContent = String(s.streak);
  $("stat-wait").textContent = String(rule.wait_minutes);
  const ratio = Math.max(0, Math.min(1, s.streak / Math.max(1, rule.wait_minutes)));
  const bar = $("streak-bar");
  bar.style.width = `${ratio * 100}%`;
  bar.classList.toggle("ready", s.streak >= rule.wait_minutes);

  if (s.latest_sample) {
    const ls = s.latest_sample;
    $("stat-streak-sub").textContent = ls.status === "failed"
      ? `最新第 ${ls.seq} 分钟采样失败，计时已打断`
      : `最新第 ${ls.seq} 分钟剩余 ${fmtNum(ls.free_gb)} GB`;
  } else {
    $("stat-streak-sub").textContent = "尚无采样，每点一次推进 1 分钟";
  }

  const alertCard = $("card-alert");
  alertCard.classList.toggle("alert-active", !!s.alert_active);
  alertCard.classList.toggle("alert-ok", !s.alert_active);
  if (s.alert_active && s.active_episode) {
    const ep = s.active_episode;
    $("stat-alert").textContent = `告警中 · 第 ${ep.episode_no} 轮`;
    $("stat-episode").textContent = `触发于第 ${ep.triggered_seq} 分钟（${ep.triggered_minute}）`;
  } else {
    $("stat-alert").textContent = "正常";
    const resolved = [...s.episodes].reverse().find((e) => e.status === "resolved");
    $("stat-episode").textContent = resolved
      ? `上一轮 #${resolved.episode_no} 已于第 ${resolved.resolved_seq} 分钟解除`
      : "暂无告警轮次";
  }

  const pendingCard = $("card-pending");
  pendingCard.classList.toggle("pending-on", !!s.pending);
  if (s.pending) {
    $("stat-pending").textContent = "暂停待生效";
    $("stat-pending-sub").textContent =
      `已读 ${s.pending.history_count} 条历史 · 旧规则仍在判定新采样`;
  } else {
    $("stat-pending").textContent = "未开始";
    $("stat-pending-sub").textContent = "采样按当前规则执行";
  }

  renderRulePanel(s);
  renderSamples(s);
  renderEpisodes(s);
  renderEvents(s);
  renderSwitches(s);
  renderBackfill(s);

  $("health-dot").classList.add("ok");
  $("health-text").textContent = "服务正常";
}

function renderRulePanel(s) {
  const rule = s.active_rule;
  $("rule-current-box").innerHTML = `
    <div class="rc-item">
      <div class="rc-k">门限（剩余空间低于）</div>
      <div class="rc-v">${fmtNum(rule.threshold_gb)} GB</div>
    </div>
    <div class="rc-item">
      <div class="rc-k">连续等待时长</div>
      <div class="rc-v">${rule.wait_minutes} 分钟</div>
    </div>`;

  const pending = s.pending;
  $("rule-normal").hidden = !!pending;
  $("rule-pending").hidden = !pending;

  if (pending) {
    $("pending-count").textContent = String(pending.history_count);
    $("pending-seq").textContent = String(pending.prepared_seq);
    $("pending-label").textContent = pending.prepared_label;
    $("pending-old-rule").textContent =
      `${fmtNum(rule.threshold_gb)} GB / ${rule.wait_minutes} 分钟（规则 #${rule.id}）`;

    const key = pending.prepared_at + "#" + pending.prepared_seq;
    if (state.pendingDraftKey !== key) {
      state.pendingDraftKey = key;
      $("new-threshold").value = pending.draft_threshold_gb;
      $("new-wait").value = pending.draft_wait_minutes;
    }
    updateApplyHint();
  } else {
    state.pendingDraftKey = null;
  }
}

function updateApplyHint() {
  const s = state.data;
  if (!s || !s.pending) return;
  const th = parseFloat($("new-threshold").value);
  const w = parseInt($("new-wait").value, 10);
  const hint = $("apply-hint");
  if (!Number.isFinite(th) || th <= 0 || !Number.isFinite(w) || w < 1) {
    hint.textContent = "请填写有效的新门限（>0 GB）与等待时长（≥1 分钟整数）。";
    return;
  }
  const streak = replayStreak(s.samples, th);
  const willAlert = streak >= w;
  hint.innerHTML =
    `生效预览：按新门限 <b>${fmtNum(th)} GB</b> 重放全部 ${s.samples.length} 条历史，` +
    `截至第 ${s.clock.latest_seq} 分钟连续 <b>${streak}</b> 分钟；` +
    `新等待 ${w} 分钟 → ` +
    (willAlert
      ? `<span class="badge badge-active">生效后为告警中</span>`
      : `<span class="badge badge-done">生效后不告警</span>`) +
    `（切换前后告警状态决定沿用同一轮还是记触发/解除）。`;
}

function renderSamples(s) {
  const tbody = $("samples-tbody");
  $("samples-count-tag").textContent = `${s.counts.samples} 条`;
  if (!s.samples.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">暂无样本</td></tr>`;
    return;
  }
  tbody.innerHTML = s.samples
    .map((sm) => {
      let resultBadge;
      let verdict;
      let rowClass = "";
      if (sm.status === "failed") {
        resultBadge = `<span class="badge badge-fail">采样失败</span>`;
        verdict = `<span class="badge badge-fail">失败打断 · 归零</span>`;
        rowClass = "row-failed";
      } else {
        resultBadge = `<span class="badge badge-ok">成功</span>`;
        const low = Number(sm.free_gb) < Number(sm.threshold_snapshot);
        if (low) {
          verdict = `<span class="badge badge-low">低于 ${fmtNum(sm.threshold_snapshot)} · 连续 +1</span>`;
          rowClass = "row-low";
        } else {
          verdict = `<span class="badge badge-high">≥ 门限 · 计时归零</span>`;
        }
      }
      const noteTitle = sm.note ? ` title="${escapeHtml(sm.note)}"` : "";
      return `<tr class="${rowClass}"${noteTitle}>
        <td class="num">#${sm.seq}</td>
        <td class="num small">${escapeHtml(sm.minute_label)}</td>
        <td>${resultBadge}</td>
        <td class="num">${sm.status === "failed" ? "—" : `${fmtNum(sm.free_gb)}`}</td>
        <td class="num muted">${fmtNum(sm.threshold_snapshot)} GB</td>
        <td>${verdict}</td>
      </tr>`;
    })
    .join("");
  scrollToBottomIfNear(document.querySelector("#samples-tbody").closest(".table-scroll"));
}

function renderEpisodes(s) {
  const box = $("episodes-box");
  if (!s.episodes.length) {
    box.innerHTML = `<div class="empty" style="border:1px dashed var(--line);border-radius:12px;">还没有告警轮次——连续低于门限达到等待时长后会在这里开轮。</div>`;
    return;
  }
  const triggerEventByEp = new Map();
  for (const ev of s.events) {
    if (ev.kind === "trigger" && !triggerEventByEp.has(ev.episode_id)) {
      triggerEventByEp.set(ev.episode_id, ev);
    }
  }
  const ordered = [...s.episodes].reverse();
  box.innerHTML = ordered
    .map((ep) => {
      const active = ep.status === "active";
      const trigEv = triggerEventByEp.get(ep.id);
      const badge = active
        ? `<span class="badge badge-active">● 告警中</span>`
        : `<span class="badge badge-done">已解除</span>`;
      const resolveBlock = active
        ? ""
        : `<div class="ep-meta">
             <span class="k">解除时刻</span><span>第 ${ep.resolved_seq} 分钟 · ${escapeHtml(ep.resolved_minute || "")}</span>
             <span class="k">解除原因</span><span>${escapeHtml(ep.resolve_reason_text || "—")}（解除时连续 ${ep.resolve_streak ?? 0} 分钟）</span>
           </div>`;
      const continued = ep.continued_through_switch
        ? `<div class="ep-continued">🔁 该轮已在 ${ep.continued_through_switch} 次规则切换中被沿用（切换前后均告警，未开新轮、未重复记录）</div>`
        : "";
      return `<div class="episode-card ${active ? "active" : ""}">
        <div class="ep-top">
          <span class="ep-no">第 ${ep.episode_no} 轮 · 规则 #${ep.trigger_rule_id}</span>
          ${badge}
        </div>
        <div class="ep-meta">
          <span class="k">触发时刻</span><span>第 ${ep.triggered_seq} 分钟 · ${escapeHtml(ep.triggered_minute)}</span>
          <span class="k">触发规则</span><span class="rule-arrow"><b>${fmtNum(ep.trigger_threshold_gb)} GB</b> / ${ep.trigger_wait_minutes} 分钟</span>
          <span class="k">触发时连续</span><span>${ep.trigger_streak} 分钟</span>
          <span class="k">触发原因</span><span>${escapeHtml(trigEv ? trigEv.reason_text : "连续低余量达到等待时长")}</span>
        </div>
        ${resolveBlock}
        ${continued}
      </div>`;
    })
    .join("");
}

function renderEvents(s) {
  const tbody = $("events-tbody");
  $("events-count").textContent = String(s.events.length);
  if (!s.events.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">暂无事件（触发 / 解除只在告警状态变化时追加）</td></tr>`;
    return;
  }
  tbody.innerHTML = s.events
    .map((ev) => {
      const kindBadge = ev.kind === "trigger"
        ? `<span class="badge badge-trigger">▲ 触发</span>`
        : `<span class="badge badge-resolve">▼ 解除</span>`;
      const backfillBadge = ev.backfilled
        ? `<span class="badge badge-backfill" title="该事件由停机补账按当时台账重建">补账</span>`
        : "";
      const originLabel = ev.origin_type === "switch" ? "规则切换"
        : ev.origin_type === "sample" ? "采样" : "历史数据";
      return `<tr title="${escapeHtml(ev.detail || ev.reason_text)}">
        <td class="num">第 ${ev.seq} 分<br><span class="muted small">${escapeHtml(ev.minute_label)}</span></td>
        <td>${kindBadge}${backfillBadge}<div class="small muted" style="margin-top:4px">来源：${originLabel}</div></td>
        <td class="num">#${ev.episode_no ?? "—"}</td>
        <td class="num">${ev.streak}</td>
        <td class="num small rule-arrow">${fmtNum(ev.threshold_gb)}/${ev.wait_minutes}</td>
        <td class="small">${escapeHtml(ev.reason_text)}</td>
      </tr>`;
    })
    .join("");
  scrollToBottomIfNear(document.querySelector("#events-tbody").closest(".table-scroll"));
}

function renderSwitches(s) {
  const tbody = $("switches-tbody");
  $("switches-count-tag").textContent = `${s.counts.switches} 次`;
  if (!s.switches.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty">尚未切换规则</td></tr>`;
    return;
  }
  const outcomeBadge = (sw) => {
    const ep = sw.episode_no ? `（第 ${sw.episode_no} 轮）` : "";
    switch (sw.outcome) {
      case "continued":
        return `<span class="badge badge-continue">🔁 沿用同一轮${ep}</span>`;
      case "triggered":
        return `<span class="badge badge-trigger">▲ 切换后新触发${ep}</span>`;
      case "resolved":
        return `<span class="badge badge-resolve">▼ 切换后解除${ep}</span>`;
      default:
        return `<span class="badge badge-done">前后均未告警</span>`;
    }
  };
  tbody.innerHTML = s.switches
    .map((sw) => `<tr title="${escapeHtml(sw.detail)}">
      <td class="num">第 ${sw.seq} 分<br><span class="muted small">${escapeHtml(sw.minute_label)}</span></td>
      <td><span class="rule-arrow">${fmtNum(sw.old_threshold_gb)}GB/${sw.old_wait_minutes}分 <b>→</b> ${fmtNum(sw.new_threshold_gb)}GB/${sw.new_wait_minutes}分</span></td>
      <td class="num"><span class="muted">${sw.old_streak}</span> <b>→</b> ${sw.new_streak}</td>
      <td>${outcomeBadge(sw)}<div class="small muted" style="margin-top:4px">${escapeHtml(sw.outcome_text)}</div></td>
    </tr>`)
    .join("");
  scrollToBottomIfNear(document.querySelector("#switches-tbody").closest(".table-scroll"));
}

/* ---------------------------------------------------------------- backfill */

const backfillUi = { preview: null };

const RUN_STATUS_TEXT = {
  running: "进行中（一次公布）",
  published: "已公布",
  interrupted: "中途停机 · 可重试",
  empty: "无缺口",
  failed: "失败",
};

function renderBackfill(s) {
  const box = $("backfill-status");
  const runsBox = $("backfill-runs-box");
  const pv = backfillUi.preview;

  if (pv) {
    if (!pv.eligible) {
      const noEpisode = (pv.reason || "").includes("没有告警轮次台账");
      box.className = noEpisode ? "backfill-status ok" : "backfill-status bad";
      box.innerHTML = noEpisode
        ? `当前还没有告警轮次，<b>不存在需要补记的触发/解除事件</b>。`
        : `当前 SQLite 卷不满足补账条件：<b>${escapeHtml(pv.reason || "台账不完整")}</b>`;
    } else if (pv.planned_count === 0) {
      box.className = "backfill-status ok";
      box.innerHTML = `台账与事件流水一致：现有事件 <b>${pv.existing_events}</b> 条，<b>没有需要补记的缺口</b>。`;
    } else {
      box.className = "backfill-status warn";
      box.innerHTML = `预演结果：可一次补记 <b>${pv.planned_count}</b> 条缺失事件（现有流水 ${pv.existing_events} 条不受影响）。`;
    }
  } else {
    box.className = "backfill-status";
    box.textContent = `当前事件流水 ${s.events.length} 条，其中补账重建 ${s.counts.backfilled_events || 0} 条。点「预演」查看是否存在缺口。`;
  }

  const runs = s.backfill?.runs || [];
  if (!runs.length) {
    runsBox.innerHTML = `<div class="small muted" style="margin-top:10px">尚无补账运行记录。</div>`;
    return;
  }
  runsBox.innerHTML = `
    <div class="backfill-runs-title">补账运行记录（${runs.length}）</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>#</th><th>状态</th><th>计划/补入/跳过</th><th>开始</th><th>完成</th></tr></thead>
        <tbody>
          ${runs.map((rn) => `<tr>
            <td class="num">${rn.id}</td>
            <td><span class="badge badge-run-${escapeHtml(rn.status)}">${RUN_STATUS_TEXT[rn.status] || escapeHtml(rn.status)}</span></td>
            <td class="num">${rn.planned_count} / ${rn.inserted_count} / ${rn.skipped_count}</td>
            <td class="small muted">${escapeHtml(rn.started_at)}</td>
            <td class="small muted">${escapeHtml(rn.finished_at || "—")}</td>
          </tr>`).join("")}
        </tbody>
      </table>
    </div>`;
}

/* ---------------------------------------------------------------- actions */

async function loadState() {
  try {
    const data = await api("/api/state");
    state.data = data.state;
    render();
  } catch (err) {
    $("health-dot").classList.remove("ok");
    $("health-dot").classList.add("bad");
    $("health-text").textContent = "服务连接失败";
    toast(`加载状态失败：${err.message}`, "error");
  }
}

function setBusy(btn, busy) {
  if (!btn) return;
  btn.disabled = busy;
  btn.dataset.busy = busy ? "1" : "";
}

function bindSampleForm() {
  const form = $("sample-form");
  const freeInput = $("free-gb");
  const radios = document.querySelectorAll('input[name="mode"]');

  const syncMode = () => {
    const failed = document.querySelector('input[name="mode"]:checked').value === "failed";
    freeInput.disabled = failed;
    if (failed) {
      $("free-field-row").style.opacity = "0.55";
    } else {
      $("free-field-row").style.opacity = "1";
      freeInput.focus();
    }
  };
  radios.forEach((r) => r.addEventListener("change", syncMode));

  const applyQuickValue = (value) => {
    document.querySelector('input[name="mode"][value="ok"]').checked = true;
    syncMode();
    freeInput.value = value;
    freeInput.focus();
  };
  $("chip-below").addEventListener("click", () => {
    const th = Number(state.data.active_rule.threshold_gb);
    applyQuickValue(Math.max(0, Math.round((th - 5) * 10) / 10));
  });
  $("chip-near").addEventListener("click", () => {
    applyQuickValue(Number(state.data.active_rule.threshold_gb));
  });
  $("chip-above").addEventListener("click", () => {
    applyQuickValue(Math.round((Number(state.data.active_rule.threshold_gb) + 20) * 10) / 10);
  });

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("btn-sample");
    const failed = document.querySelector('input[name="mode"]:checked').value === "failed";
    const note = $("sample-note").value;
    const payload = failed
      ? { failed: true, note }
      : { failed: false, free_gb: freeInput.value, note };

    setBusy(btn, true);
    try {
      const data = await api("/api/samples", { method: "POST", body: JSON.stringify(payload) });
      state.data = data.state;
      render();
      const result = data.result;
      const box = $("last-action");
      box.textContent = result.message;
      box.className = "last-action";
      if (result.transition?.kind === "trigger") {
        box.classList.add("danger");
        toast(result.transition.message, "error");
      } else if (result.transition?.kind === "resolve") {
        box.classList.add("ok");
        toast(result.transition.message, "success");
      } else if (failed) {
        box.classList.add("warn");
      } else if (result.alert_active) {
        box.classList.add("danger");
      } else {
        box.classList.add("ok");
      }
      $("sample-note").value = "";
    } catch (err) {
      toast(`采样失败：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });
}

function bindRulePanel() {
  $("btn-prepare").addEventListener("click", async () => {
    const btn = $("btn-prepare");
    setBusy(btn, true);
    try {
      const data = await api("/api/rule-switch/prepare", {
        method: "POST",
        body: JSON.stringify({}),
      });
      state.data = data.state;
      render();
      toast(`历史已读取（${data.state.pending.history_count} 条），换规则会话暂停；期间采样仍按旧规则`, "");
      $("new-threshold").focus();
    } catch (err) {
      toast(`无法开始换规则：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  $("btn-cancel").addEventListener("click", async () => {
    const btn = $("btn-cancel");
    setBusy(btn, true);
    try {
      const data = await api("/api/rule-switch/cancel", { method: "POST", body: "{}" });
      state.data = data.state;
      render();
      toast("已取消换规则，继续使用当前规则", "");
    } catch (err) {
      toast(`取消失败：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  $("btn-apply").addEventListener("click", async () => {
    const btn = $("btn-apply");
    const threshold = $("new-threshold").value;
    const wait = $("new-wait").value;
    setBusy(btn, true);
    try {
      const data = await api("/api/rule-switch/apply", {
        method: "POST",
        body: JSON.stringify({ threshold_gb: threshold, wait_minutes: wait }),
      });
      state.data = data.state;
      render();
      const sw = data.switch;
      const type = sw.outcome === "continued" ? "" : sw.outcome === "no_change" ? "" : "success";
      toast(`新规则已生效：${sw.outcome_text}（旧连续 ${sw.old_streak} → 新连续 ${sw.new_streak} 分钟）`, type);
    } catch (err) {
      toast(`新规则生效失败：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  ["new-threshold", "new-wait"].forEach((id) => {
    $(id).addEventListener("input", updateApplyHint);
  });
}

function bindReset() {
  $("btn-reset").addEventListener("click", async () => {
    const ok = window.confirm(
      "确定重置演练数据吗？\n\n将清空全部采样、告警轮次、事件与切换记录，并恢复默认规则（50 GB / 3 分钟）。"
    );
    if (!ok) return;
    const btn = $("btn-reset");
    setBusy(btn, true);
    try {
      const data = await api("/api/reset", { method: "POST", body: "{}" });
      state.data = data.state;
      state.pendingDraftKey = null;
      render();
      const box = $("last-action");
      box.className = "last-action";
      box.textContent = "演练数据已重置：默认规则 50 GB / 3 分钟，从第 0 分钟重新开始。";
      toast("演练数据已重置", "success");
    } catch (err) {
      toast(`重置失败：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });
}

function bindBackfill() {
  $("btn-backfill-preview").addEventListener("click", async () => {
    const btn = $("btn-backfill-preview");
    setBusy(btn, true);
    try {
      const data = await api("/api/backfill/preview");
      backfillUi.preview = data.preview;
      renderBackfill(state.data);
      const pv = data.preview;
      if (!pv.eligible) toast(`无法补账：${pv.reason}`, "error");
      else if (pv.planned_count === 0) toast("台账与流水一致，没有需要补记的事件", "");
      else toast(`预演完成：可补记 ${pv.planned_count} 条缺失事件（尚未写库）`, "");
    } catch (err) {
      toast(`预演失败：${err.message}`, "error");
    } finally {
      setBusy(btn, false);
    }
  });

  $("btn-backfill-run").addEventListener("click", async () => {
    const btn = $("btn-backfill-run");
    const ok = window.confirm(
      "确定发起补账吗？\n\n仅处理采样、告警轮次、规则版本、规则切换台账都还在的 SQLite 卷；\n缺失事件按当时规则与原因重建，一次公布，每条只补一次，已有流水不受影响。"
    );
    if (!ok) return;
    setBusy(btn, true);
    try {
      const data = await api("/api/backfill/run", { method: "POST", body: "{}" });
      state.data = data.state;
      backfillUi.preview = null;
      render();
      const result = data.result;
      if (result.status === "empty") toast(result.message, "");
      else toast(result.message, "success");
    } catch (err) {
      toast(`补账失败：${err.message}`, "error");
      // 失败后刷新预演状态，便于看到不合格原因
      try {
        const pv = await api("/api/backfill/preview");
        backfillUi.preview = pv.preview;
        renderBackfill(state.data);
      } catch (_) { /* 忽略预演刷新失败 */ }
    } finally {
      setBusy(btn, false);
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bindSampleForm();
  bindRulePanel();
  bindReset();
  bindBackfill();
  loadState();
});
