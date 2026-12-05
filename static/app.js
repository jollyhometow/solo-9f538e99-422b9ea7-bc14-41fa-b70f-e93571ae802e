"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const el = (tag, attrs = {}, children = []) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "html") node.innerHTML = v;
    else node.setAttribute(k, v);
  }
  for (const child of children) {
    if (typeof child === "string") node.appendChild(document.createTextNode(child));
    else if (child) node.appendChild(child);
  }
  return node;
};

const fmtTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString("zh-CN", { hour12: false }) + "." +
         String(d.getMilliseconds()).padStart(3, "0");
};
const fmtDate = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
};
const fmtBytes = (n) => {
  if (n === null || n === undefined) return "—";
  if (n < 1024) return `${n} B`;
  return `${(n / 1024).toFixed(1)} KiB`;
};
const fmtMs = (n) => n === null || n === undefined ? "—" : `${Number(n).toFixed(1)} ms`;

let latest = null;
let pollTimer = null;
let busy = false;

async function api(path, body) {
  busy = true;
  try {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({ ok: false, error: "响应不是 JSON" }));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  } finally {
    busy = false;
    refresh();
  }
}

async function refresh() {
  if (busy && latest) return; // avoid clobbering an in-flight action's result
  const res = await fetch("/api/state", { cache: "no-store" });
  if (!res.ok) return;
  latest = await res.json();
  render(latest);
}

/* ---------------- rendering ---------------- */

function render(state) {
  const pill = $("#status-pill");
  const active = state.active_save;
  const inFlight = state.save_in_flight;
  if (state.paused) {
    pill.className = "pill pill-paused";
    pill.textContent = "已停写 · 只收不写";
  } else {
    pill.className = "pill pill-live";
    pill.textContent = "写入正常";
  }
  if (inFlight) {
    pill.textContent += " · 保存中";
    pill.classList.add("pill-saving");
  }
  $("#write-mode-hint").textContent = state.paused
    ? "停写中：新记录继续受理并暂存，不入账"
    : "写入正常：记录到齐即配对入账";
  $("#btn-pause").disabled = state.paused || busy;
  $("#btn-resume").disabled = !state.paused || busy;
  $("#btn-save").disabled = inFlight || busy;

  $("#pause-kv").textContent = `台账 ${state.counts.ledger} · 待写 ${state.counts.staged} · 上游 ${state.counts.upstream}`;

  renderSave(state, active, inFlight);
  renderLedger(state.ledger);
  renderPending(state.pending);
  renderUpstream(state.upstream);
  renderCheckpoints(state.checkpoints, state.checkpoint);
  renderAttempts(state.attempts);
  renderAudit(state.audit);
}

function renderSave(state, active, inFlight) {
  const pill = $("#save-live");
  const parts = [];
  if (active) {
    const statusMap = {
      accepted: "已受理，等待开始",
      waiting: "等待中（仍可提交新记录）",
      draining: "整理已确认输入",
      committing: "写入检查点",
      succeeded: "已保存",
      failed: "保存失败，已沿用上一检查点",
      error: "保存异常",
      interrupted: "服务重启中断",
    };
    const statusText = statusMap[active.status] || active.status;
    const tone = active.status === "succeeded" ? "ok"
      : active.status === "failed" || active.status === "error" ? "bad" : "wait";
    pill.className = `live live-${tone}`;
    const secs = state.save_elapsed_ms;
    pill.textContent = secs !== null && inFlight
      ? `#${active.attempt_id} ${statusText} · ${(secs / 1000).toFixed(1)} s`
      : `#${active.attempt_id} ${statusText}`;
  } else {
    pill.className = "live";
    pill.textContent = "";
  }

  const cp = state.checkpoint;
  $("#cp-current-hint").textContent = cp
    ? `当前检查点 #${cp.id}（${cp.mode}，${fmtBytes(cp.byte_size)}，${fmtDate(cp.created_at)}）`
    : "尚无成功检查点";

  const stats = $("#save-stats");
  stats.innerHTML = "";

  const last = state.attempt;
  const items = [
    ["写入闸门", state.paused ? "已暂停" : "正常接收"],
    ["上游剩余输入", `${state.counts.upstream} 条`],
    ["台账记录", `${state.counts.ledger} 条`],
    ["待配对/未入账", `${state.counts.staged} 条`],
    ["当前检查点", cp ? `#${cp.id}` : "无"],
    ["检查点字节数", cp ? fmtBytes(cp.byte_size) : "—"],
    ["最近保存用时", last && last.duration_ms != null ? fmtMs(last.duration_ms) : "—"],
    ["最近保存结果", last ? (last.status === "succeeded" ? "成功"
      : last.status === "failed" ? "失败（模拟）"
      : last.status === "interrupted" ? "重启中断" : last.status) : "—"],
  ];
  for (const [label, value] of items) {
    const cls = "stat" + (
      label === "最近保存结果" && last
        ? (last.status === "succeeded" ? " stat-ok"
          : last.status === "failed" ? " stat-bad" : "")
        : ""
    );
    stats.appendChild(el("div", { class: cls }, [
      el("span", { class: "stat-label", text: label }),
      el("span", { class: "stat-value", text: String(value) }),
    ]));
  }
  if (active && active.status === "succeeded") {
    stats.appendChild(el("div", { class: "stat stat-ok" }, [
      el("span", { class: "stat-label", text: "本次删除上游原件" }),
      el("span", { class: "stat-value", text: `${active.deleted_count ?? 0} 条` }),
    ]));
    if (active.paired_during_save) {
      stats.appendChild(el("div", { class: "stat stat-ok" }, [
        el("span", { class: "stat-label", text: "等待时补入账" }),
        el("span", { class: "stat-value", text: `${active.paired_during_save} 个包裹` }),
      ]));
    }
  }
  if (active && active.status === "failed") {
    stats.appendChild(el("div", { class: "stat stat-bad" }, [
      el("span", { class: "stat-label", text: "沿用检查点" }),
      el("span", { class: "stat-value", text: active.reverted_checkpoint_id ? `#${active.reverted_checkpoint_id}` : "无（空状态）" }),
    ]));
  }
  if (active && active.error) {
    stats.appendChild(el("div", { class: "stat stat-bad" }, [
      el("span", { class: "stat-label", text: "说明" }),
      el("span", { class: "stat-value", text: active.error }),
    ]));
  }
}

function renderLedger(rows) {
  const tbody = $("#ledger-table tbody");
  tbody.innerHTML = "";
  $("#ledger-count").textContent = rows.length;
  $("#ledger-empty").hidden = rows.length > 0;
  for (const r of rows) {
    tbody.appendChild(el("tr", {}, [
      el("td", { class: "mono", text: r.parcel_id }),
      el("td", { class: "mono", text: r.barcode }),
      el("td", { text: Number(r.gross_grams).toFixed(1) }),
      el("td", { text: r.scanned_by }),
      el("td", { text: r.weighed_by }),
      el("td", { class: "mono", text: fmtTime(r.written_at) }),
    ]));
  }
}

function renderPending(rows) {
  const tbody = $("#pending-table tbody");
  tbody.innerHTML = "";
  $("#pending-count").textContent = rows.length;
  $("#pending-empty").hidden = rows.length > 0;
  for (const p of rows) {
    const scanText = p.has_scan
      ? `${p.scan.barcode} · ${p.scan.operator}`
      : "缺";
    const weightText = p.has_weight
      ? `${Number(p.weight.gross_grams).toFixed(1)} g · ${p.weight.operator}`
      : "缺";
    const missing = p.has_scan && p.has_weight ? "待入账（已配对）"
      : p.has_scan ? "缺称重" : "缺扫码";
    tbody.appendChild(el("tr", {}, [
      el("td", { class: "mono", text: p.parcel_id }),
      el("td", { class: p.has_scan ? "" : "missing", text: scanText }),
      el("td", { class: p.has_weight ? "" : "missing", text: weightText }),
      el("td", { class: "badge", text: missing }),
    ]));
  }
}

function renderUpstream(rows) {
  const tbody = $("#upstream-table tbody");
  tbody.innerHTML = "";
  $("#upstream-count").textContent = rows.length;
  $("#upstream-empty").hidden = rows.length > 0;
  for (const u of rows) {
    const payload = u.kind === "scan"
      ? `条码 ${u.payload.barcode}`
      : `毛重 ${Number(u.payload.gross_grams).toFixed(1)} g`;
    const status = u.staged ? "已暂存（待配对）"
      : u.ingested_at ? "已接收" : "未被受理";
    const cls = u.staged ? "badge badge-staged" : u.ingested_at ? "" : "badge badge-wait";
    tbody.appendChild(el("tr", {}, [
      el("td", { class: "mono", text: `#${u.id}` }),
      el("td", { text: u.kind === "scan" ? "扫码" : "称重" }),
      el("td", { class: "mono", text: u.parcel_id }),
      el("td", { text: payload }),
      el("td", { class: "mono", text: fmtTime(u.received_at) }),
      el("td", { class: cls, text: status }),
    ]));
  }
}

function renderCheckpoints(rows, current) {
  const tbody = $("#checkpoint-table tbody");
  tbody.innerHTML = "";
  for (const c of rows) {
    const isCurrent = current && c.id === current.id;
    tbody.appendChild(el("tr", { class: isCurrent ? "row-current" : "" }, [
      el("td", { class: "mono", text: `#${c.id}${isCurrent ? " · 当前" : ""}` }),
      el("td", { class: "mono", text: fmtDate(c.created_at) }),
      el("td", { text: c.mode }),
      el("td", { text: fmtMs(c.duration_ms) }),
      el("td", { text: fmtBytes(c.byte_size) }),
      el("td", { text: `${c.confirmed_count} 条` }),
      el("td", { text: `${c.ledger_count} 条` }),
      el("td", { text: `${c.staged_count} 条` }),
    ]));
  }
  if (rows.length === 0) {
    tbody.appendChild(el("tr", {}, [el("td", { colspan: "8", class: "empty-cell", text: "尚无成功检查点" })]));
  }
}

function renderAttempts(rows) {
  const tbody = $("#attempt-table tbody");
  tbody.innerHTML = "";
  const statusMap = {
    accepted: ["已受理", ""], running: ["进行中", ""],
    succeeded: ["成功", "ok"], failed: ["失败（模拟）", "bad"],
    error: ["异常", "bad"], interrupted: ["重启中断", "bad"],
  };
  for (const a of rows) {
    const [label, tone] = statusMap[a.status] || [a.status, ""];
    const note = a.checkpoint_id ? `检查点 #${a.checkpoint_id}`
      : a.reverted_checkpoint_id ? `沿用 #${a.reverted_checkpoint_id}`
      : (a.error || "—");
    tbody.appendChild(el("tr", {}, [
      el("td", { class: "mono", text: `#${a.id}` }),
      el("td", { class: "mono", text: fmtDate(a.started_at) }),
      el("td", { text: a.mode }),
      el("td", { class: `badge ${tone ? "badge-" + tone : ""}`, text: label }),
      el("td", { text: fmtMs(a.duration_ms) }),
      el("td", { text: fmtBytes(a.byte_size) }),
      el("td", { text: a.confirmed_count == null ? "—" : `${a.confirmed_count} 条` }),
      el("td", { class: "note", text: note }),
    ]));
  }
  if (rows.length === 0) {
    tbody.appendChild(el("tr", {}, [el("td", { colspan: "8", class: "empty-cell", text: "尚无保存尝试" })]));
  }
}

function renderAudit(rows) {
  const list = $("#audit-list");
  list.innerHTML = "";
  for (const a of rows) {
    list.appendChild(el("li", {}, [
      el("span", { class: "audit-time mono", text: fmtDate(a.at) }),
      el("span", { class: `audit-event event-${a.event}`, text: a.event }),
      el("span", { class: "audit-detail", text: a.detail }),
    ]));
  }
}

/* ---------------- recovery banner ---------------- */

function showRecovery(info) {
  const banner = $("#recovery-banner");
  if (!info) { banner.hidden = true; return; }
  banner.hidden = false;
  banner.innerHTML = "";
  banner.appendChild(el("strong", { text: "启动恢复：" }));
  banner.appendChild(document.createTextNode(
    `${info.source}；续跑已确认未配对 ${info.continued_pairs?.length ?? 0} 个包裹；` +
    `上游重新可送 ${info.reoffered_inputs ?? 0} 条；` +
    `中断的保存请求 ${info.interrupted_attempts} 个；写入已恢复。`
  ));
}

/* ---------------- actions ---------------- */

function formMessage(form, text, ok = true) {
  const out = form.querySelector(".form-msg");
  out.textContent = text;
  out.className = `form-msg ${ok ? "msg-ok" : "msg-bad"}`;
}

$("#btn-pause").addEventListener("click", async () => {
  try { await api("/api/pause", { paused: true }); }
  catch (e) { alert(e.message); }
});
$("#btn-resume").addEventListener("click", async () => {
  try { await api("/api/pause", { paused: false }); }
  catch (e) { alert(e.message); }
});

$("#btn-save").addEventListener("click", async () => {
  try {
    const data = await api("/api/save", {
      mode: $("#save-mode").value,
      simulate_failure: $("#save-fail").checked,
      delay_seconds: parseFloat($("#save-delay").value || "0"),
    });
    setSaveBanner(`保存请求 #${data.attempt_id} 已受理，确认 ${data.confirmed_count} 条输入`);
  } catch (e) { alert(e.message); }
});

function setSaveBanner(text) {
  $("#save-live").textContent = text;
}

$("#btn-seed").addEventListener("click", async () => {
  try {
    const data = await api("/api/seed", { count: parseInt($("#seed-count").value || "6", 10) });
    setSaveBanner(`已在上游放入 ${data.seeded} 个包裹的输入（共 ${data.upstream_count} 条）`);
  } catch (e) { alert(e.message); }
});

$("#btn-reset").addEventListener("click", async () => {
  if (!confirm("清空台账、上游、检查点和尝试记录？")) return;
  try { await api("/api/reset"); await refresh(); }
  catch (e) { alert(e.message); }
});

$("#scan-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const fd = new FormData(form);
  try {
    const data = await api("/api/scan", Object.fromEntries(fd.entries()));
    const r = data.record;
    const state = r.staged
      ? `已受理 #${r.input_id}（暂存，等待入账）`
      : r.paused
        ? `已受理 #${r.input_id}（停写，先暂存）`
        : `已受理 #${r.input_id}${r.booked ? "，已配对入账" : ""}`;
    formMessage(form, r.duplicate ? `${state}；该包裹已有扫码记录` : state);
    form.querySelector('[name="barcode"]').value = "";
  } catch (e) { formMessage(form, e.message, false); }
});

$("#weight-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const fd = new FormData(form);
  try {
    const data = await api("/api/weight", Object.fromEntries(fd.entries()));
    const r = data.record;
    const state = r.staged
      ? `已受理 #${r.input_id}（暂存，等待入账）`
      : r.paused
        ? `已受理 #${r.input_id}（停写，先暂存）`
        : `已受理 #${r.input_id}${r.booked ? "，已配对入账" : ""}`;
    formMessage(form, r.duplicate ? `${state}；该包裹已有称重记录` : state);
    form.querySelector('[name="gross_grams"]').value = "";
  } catch (e) { formMessage(form, e.message, false); }
});

/* ---------------- boot ---------------- */

function boot() {
  const raw = $("#initial-state").textContent;
  try {
    latest = JSON.parse(raw);
    render(latest);
  } catch (e) {
    console.error("initial state parse failed", e);
  }
  try {
    const recoveryRaw = $("#initial-recovery").textContent;
    showRecovery(recoveryRaw ? JSON.parse(recoveryRaw) : null);
  } catch (e) {
    showRecovery(null);
  }
  pollTimer = setInterval(() => { if (!busy) refresh(); }, 1000);
}

document.addEventListener("DOMContentLoaded", boot);
