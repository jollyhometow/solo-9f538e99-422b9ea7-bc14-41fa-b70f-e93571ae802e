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

/* ---------------- process-interruption experiment ---------------- */

const EXP_VERDICT = {
  match: ["符合预期", "badge-ok"],
  mismatch: ["结果不符", "badge-bad"],
  missed_point: ["未到达指定中断点", "badge-warn"],
  error: ["试验异常", "badge-bad"],
};

let expState = null;
let expPolling = false;
let expSelectedRunId = null;

async function expApi(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await res.json().catch(() => ({ ok: false, error: "响应不是 JSON" }));
  if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function refreshExperiment() {
  if (expPolling) return;
  expPolling = true;
  try {
    const res = await fetch("/api/experiment/state", { cache: "no-store" });
    if (!res.ok) return;
    expState = await res.json();
    renderExperiment(expState);
  } catch (e) {
    console.error("experiment state failed", e);
  } finally {
    expPolling = false;
  }
}

function expFmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  return `${Number(ms).toFixed(0)} ms`;
}

function expFmtSeconds(ms) {
  if (ms === null || ms === undefined) return "—";
  return `${(Number(ms) / 1000).toFixed(2)} s`;
}

function expMiniTable(columns, rows, emptyText, rowClass) {
  const wrap = el("div", { class: "table-wrap exp-mini-table" });
  const table = el("table", { class: "exp-table" });
  table.appendChild(el("thead", {}, [
    el("tr", {}, columns.map((c) => el("th", { text: c.title }))),
  ]));
  const tbody = el("tbody");
  if (!rows || rows.length === 0) {
    tbody.appendChild(el("tr", {}, [
      el("td", { colspan: String(columns.length), class: "empty-cell", text: emptyText || "无" }),
    ]));
  } else {
    for (const row of rows) {
      const tr = el("tr");
      if (rowClass) tr.className = rowClass(row);
      for (const c of columns) {
        const value = c.render ? c.render(row) : row[c.key];
        const td = el("td", { class: c.cls || "" });
        if (value instanceof Node) td.appendChild(value);
        else td.textContent = value === null || value === undefined ? "—" : String(value);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  return wrap;
}

function renderExperimentBaseline(s) {
  const box = $("#exp-baseline");
  box.innerHTML = "";
  const p = s.baseline;
  if (!p) {
    box.appendChild(el("p", { class: "empty", text: "尚未检查现场基线：可直接一键准备标准现场，或先用上方演练控制台造出「成功检查点 + 未入账双原件包裹」。" }));
    return;
  }
  const ready = p.ready;
  const head = el("div", { class: `exp-baseline-head ${ready ? "is-ready" : "is-notready"}` }, [
    el("strong", { text: ready ? "基线现场满足试验条件" : "基线现场尚不满足条件" }),
    el("span", { class: "muted", text:
      `最新成功检查点 ${p.latest_checkpoint_id ? "#" + p.latest_checkpoint_id : "无"}` +
      `（共 ${p.checkpoint_count} 个）· 台账 ${p.ledger_count} 条 · 上游原件 ${p.upstream_count} 条 · 合格目标包裹 ${p.targets.length} 个` }),
  ]);
  box.appendChild(head);
  if (!ready && p.missing && p.missing.length) {
    box.appendChild(el("ul", { class: "exp-reasons" },
      p.missing.map((m) => el("li", { text: m }))));
  }
  for (const t of p.targets || []) {
    box.appendChild(el("div", { class: "exp-target-chip mono" }, [
      el("span", { class: "badge badge-ok", text: "目标包裹" }),
      document.createTextNode(` ${t.parcel_id} ｜ 扫码原件 #${t.scan_input_id} ＋ 称重原件 #${t.weight_input_id}`),
    ]));
  }
}

function renderExperimentMetrics(s, run) {
  const box = $("#exp-metrics");
  box.innerHTML = "";
  const m = (run && run.metrics) || {};
  const items = [
    ["整轮耗时", m.round_duration_ms != null ? expFmtSeconds(m.round_duration_ms) : "—"],
    ["本轮峰值同时保留试验库", m.peak_dbs_in_round != null ? `${m.peak_dbs_in_round} 份（基线 1 + 案例 2）` : "—"],
    ["本轮目录内试验库", m.retained_dbs_in_run != null ? `${m.retained_dbs_in_run} 份` : "—"],
    ["实验目录当前保留", `${s.retained_dbs_now ?? 0} 份`],
    ["历史最多同时保留", `${s.metrics.max_retained_dbs ?? 0} 份`],
    ["已完成轮次", `${s.metrics.rounds ?? 0} 轮`],
  ];
  for (const [label, value] of items) {
    box.appendChild(el("div", { class: "stat" }, [
      el("span", { class: "stat-label", text: label }),
      el("span", { class: "stat-value", text: value }),
    ]));
  }
}

function renderExperimentTraffic(s) {
  const t = s.traffic || {};
  const kv = $("#exp-traffic-kv");
  const btn = $("#btn-exp-traffic");
  btn.textContent = t.running ? "停止现场收件" : "开始现场收件";
  btn.classList.toggle("btn-ok", !!t.running);
  if (t.running) {
    kv.textContent = `现场收件进行中：已提交完整扫码+称重对 ${t.submitted_pairs} 对，错误 ${t.errors} 次` +
      `（间隔 ${t.interval_seconds}s）；最近包裹 ${t.last_parcel || "—"}${t.last_error ? "；最近错误：" + t.last_error : ""}`;
  } else if (t.started_at) {
    kv.textContent = `现场收件已停止：本轮累计提交 ${t.submitted_pairs} 对，错误 ${t.errors} 次` +
      (t.last_error ? `；最近错误：${t.last_error}` : "");
  } else {
    kv.textContent = "现场收件未启动：运行试验时勾选「试验期间持续现场收件」即可边中断边收件；也可手动开始。";
  }
}

function renderCaseRecovery(c, targetPid) {
  const rec = c.recovery;
  const block = el("div", { class: "case-recovery" });
  if (c.recovery_process_error) {
    block.appendChild(el("div", { class: "exp-error-box", text:
      `恢复进程失败：${c.recovery_process_error.output_tail || c.recovery_process_error.returncode}` }));
    return block;
  }
  if (!rec) {
    block.appendChild(el("p", { class: "empty", text: "恢复进程未返回报告" }));
    return block;
  }
  const cp = rec.checkpoint;
  const r = rec.recovery || {};
  const cpLine = el("div", { class: "exp-cp-line" }, [
    el("span", { class: "exp-cp-label", text: "恢复后的检查点" }),
    cp
      ? el("span", { class: "mono" }, [
          el("strong", { text: `#${cp.id}` }),
          document.createTextNode(`（${cp.mode} · ${fmtBytes(cp.byte_size)} · 台账 ${cp.ledger_count} · 待写 ${cp.staged_count} · ${fmtDate(cp.created_at)}）`),
        ])
      : el("span", { class: "missing", text: "无成功检查点（空域恢复）" }),
  ]);
  block.appendChild(cpLine);
  block.appendChild(el("div", { class: "exp-recovery-kv mono", text:
    `启动恢复：${r.source || "—"} ｜ 标记中断尝试 ${r.interrupted_attempts ?? 0} 个 ｜ ` +
    `续跑配对 ${Array.isArray(r.continued_pairs) ? r.continued_pairs.length : (r.continued_pairs ?? 0)} 个 ｜ ` +
    `上游重新可送 ${r.reoffered_inputs ?? 0} 条 ｜ 恢复后台账 ${rec.counts?.ledger ?? 0} 条 / 上游 ${rec.counts?.upstream ?? 0} 条` }));

  const grid = el("div", { class: "exp-cols" });

  const upCard = el("div", { class: "exp-col" }, [
    el("h4", { text: `可重送原件（上游剩余 ${(rec.upstream || []).length} 条）` }),
    expMiniTable([
      { title: "#", key: "id", cls: "mono", render: (u) => `#${u.id}` },
      { title: "类型", render: (u) => (u.kind === "scan" ? "扫码" : "称重") },
      { title: "包裹号", key: "parcel_id", cls: "mono" },
      { title: "内容", render: (u) => u.kind === "scan"
        ? `条码 ${u.payload.barcode}` : `毛重 ${Number(u.payload.gross_grams).toFixed(1)} g` },
      { title: "状态", render: (u) => u.staged ? "已暂存" : (u.ingested_at ? "已接收（待恢复判定）" : "未被受理·可重送") },
    ], rec.upstream, "上游已空（确认原件已删除）",
      (u) => (targetPid && u.parcel_id === targetPid ? "row-target" : "")),
  ]);

  const ledgerCard = el("div", { class: "exp-col" }, [
    el("h4", { text: `恢复后台账（${(rec.ledger || []).length} 条）` }),
    expMiniTable([
      { title: "包裹号", key: "parcel_id", cls: "mono" },
      { title: "条码", key: "barcode", cls: "mono" },
      { title: "毛重(g)", render: (r) => Number(r.gross_grams).toFixed(1) },
      { title: "入账时间", render: (r) => fmtTime(r.written_at) },
    ], rec.ledger, "台账为空",
      (row) => (targetPid && row.parcel_id === targetPid ? "row-target" : "")),
  ]);
  grid.append(upCard, ledgerCard);
  block.appendChild(grid);
  return block;
}

function renderResend(c) {
  const rs = c.resend || {};
  const ev = rs.evaluation || {};
  const [text, cls] = EXP_VERDICT[ev.verdict] || [ev.verdict, ""];
  const box = el("div", { class: "exp-resend" });
  box.appendChild(el("div", { class: "exp-resend-head" }, [
    el("strong", { text: "重送验证（新进程跑现有 wait 保存 + 再次新进程恢复）：" }),
    el("span", { class: `badge ${cls}`, text }),
    el("span", { class: "muted", text:
      ` 重送后检查点 #${ev.checkpoint_id_after ?? "—"} ｜ 目标包裹台账 ${ev.target_ledger_count ?? "—"} 行 ｜ 目标上游剩余 ${ev.target_upstream_count ?? "—"} 条` +
      ` ｜ 保存进程退出码 ${rs.save_returncode}${rs.save_signal ? `（信号 ${rs.save_signal}）` : ""}` }),
  ]));
  if (ev.reasons && ev.reasons.length) {
    box.appendChild(el("ul", { class: "exp-reasons" },
      ev.reasons.map((r) => el("li", { text: r }))));
  }
  return box;
}

function renderCaseCard(c, targetPid) {
  const ev = c.evaluation || {};
  const [vText, vCls] = EXP_VERDICT[ev.verdict] || [ev.verdict || "未知", ""];
  const kill = c.kill || {};
  const card = el("article", { class: `case-card verdict-${ev.verdict || "unknown"}` });

  const head = el("div", { class: "case-head" }, [
    el("h3", { text: `试验 ${c.index} · ${c.title}` }),
    el("span", { class: `badge ${vCls} verdict-badge`, text: vText }),
    el("span", { class: "muted mono", text: `案例耗时 ${expFmtMs(c.duration_ms)}` }),
  ]);
  card.appendChild(head);
  card.appendChild(el("p", { class: "muted case-expect", text: `预期：${c.expectation}` }));

  const killBits = [];
  if (kill.marker) {
    killBits.push(`中断点已到达（marker: ${kill.marker.point} @ pid ${kill.marker.pid}）`);
  } else {
    killBits.push("中断点 marker 未生成");
  }
  if (kill.signal === 9) killBits.push(`试验进程被 SIGKILL 强制终止（returncode=${kill.returncode}，${expFmtMs(kill.elapsed_ms)}）`);
  else if (kill.timed_out) killBits.push(`等待超时后被 kill（returncode=${kill.returncode}）`);
  else killBits.push(`试验进程退出 returncode=${kill.returncode} signal=${kill.signal || "—"}`);
  card.appendChild(el("div", { class: "exp-kill-line mono", text: killBits.join(" ｜ ") }));

  if (ev.reasons && ev.reasons.length) {
    card.appendChild(el("ul", { class: "exp-reasons exp-reasons-bad" },
      ev.reasons.map((r) => el("li", { text: r }))));
  }
  if (c.worker_log_tail && ev.verdict === "error") {
    card.appendChild(el("pre", { class: "exp-log", text: c.worker_log_tail }));
  }

  card.appendChild(renderCaseRecovery(c, targetPid));
  card.appendChild(renderResend(c));
  card.appendChild(el("div", { class: "exp-artifacts mono muted", text:
    `库：${c.artifacts?.db || "—"} ｜ 恢复报告：${c.artifacts?.recovery || "—"}` }));
  return card;
}

function renderExperimentCases(s) {
  const box = $("#exp-cases");
  box.innerHTML = "";
  const runs = s.runs || [];
  const selected = expSelectedRunId
    ? runs.find((r) => r.run_id === expSelectedRunId)
    : null;
  const run = selected || s.current_run || runs[0] || null;

  const live = $("#exp-run-live");
  $("#btn-exp-run").disabled = !!s.running;
  if (s.running && s.current_run) {
    const done = (s.current_run.cases || []).length;
    live.className = "live live-wait";
    live.textContent = `轮次 ${s.current_run.run_id} 运行中：案例 ${done}/2 …`;
  } else if (run && run.status === "failed") {
    live.className = "live live-bad";
    live.textContent = `轮次失败：${run.error || "未知错误"}`;
  } else if (run && run.status === "completed") {
    const vc = run.verdict_counts || {};
    live.className = "live live-ok";
    live.textContent = `最近轮次 ${run.run_id} 完成：符合 ${vc.match || 0} · 不符 ${vc.mismatch || 0} · 未到达中断点 ${vc.missed_point || 0}`;
  } else {
    live.className = "live";
    live.textContent = "";
  }

  renderExperimentMetrics(s, run);

  if (!run) {
    box.appendChild(el("p", { class: "empty", text: "尚未运行中断试验：先准备现场基线，再点击「运行两轮中断试验」。" }));
    return;
  }
  if (expSelectedRunId && selected) {
    box.appendChild(el("div", { class: "exp-viewing" }, [
      el("span", { class: "muted", text: `正在查看历史轮次 ${run.run_id}` }),
      (() => { const b = el("button", { class: "btn btn-ghost btn-sm", text: "返回最新轮次" });
        b.addEventListener("click", () => { expSelectedRunId = null; renderExperiment(expState); });
        return b; })(),
    ]));
  }
  if (run.error) {
    box.appendChild(el("div", { class: "exp-error-box", text: `轮次级错误：${run.error}` }));
  }
  if (!run.cases || run.cases.length === 0) {
    box.appendChild(el("p", { class: "empty", text: "该轮次还没有案例结果（可能仍在运行或在基线检查阶段中止）。" }));
    return;
  }
  for (const c of run.cases) box.appendChild(renderCaseCard(c, run.target_parcel));
}

function renderExperimentRuns(s) {
  const tbody = $("#exp-runs-table tbody");
  tbody.innerHTML = "";
  const runs = s.runs || [];
  if (runs.length === 0) {
    tbody.appendChild(el("tr", {}, [el("td", { colspan: "7", class: "empty-cell", text: "暂无轮次记录" })]));
    return;
  }
  for (const r of runs) {
    const vc = r.verdict_counts || {};
    const verdictText = `符合 ${vc.match || 0} / 不符 ${vc.mismatch || 0} / 未到达 ${vc.missed_point || 0}` +
      (vc.error ? ` / 异常 ${vc.error}` : "");
    const traffic = r.live_traffic
      ? `${r.live_traffic.submitted_pairs || 0} 对（台账 +${r.live_traffic.live_ledger_delta ?? 0}）`
      : (r.with_traffic ? "运行中/未统计" : "未启用");
    const viewBtn = el("button", { class: "btn btn-ghost btn-sm", text: "查看" });
    viewBtn.addEventListener("click", () => {
      expSelectedRunId = r.run_id;
      renderExperiment(expState);
      const casesBox = $("#exp-cases");
      if (typeof casesBox.scrollIntoView === "function") {
        casesBox.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
    tbody.appendChild(el("tr", { class: expSelectedRunId === r.run_id ? "row-current" : "" }, [
      el("td", { class: "mono", text: r.run_id }),
      el("td", { class: "mono", text: fmtDate(r.started_at) }),
      el("td", { text: r.metrics?.round_duration_ms != null ? expFmtSeconds(r.metrics.round_duration_ms) : "—" }),
      el("td", { text: r.metrics?.peak_dbs_in_round != null ? `${r.metrics.peak_dbs_in_round} 份` : "—" }),
      el("td", { text: verdictText }),
      el("td", { text: traffic }),
      el("td", {}, [viewBtn]),
    ]));
  }
}

function renderExperiment(s) {
  if (!s) return;
  renderExperimentBaseline(s);
  renderExperimentTraffic(s);
  renderExperimentCases(s);
  renderExperimentRuns(s);
}

function initExperiment() {
  $("#btn-exp-prepare").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    $("#exp-run-live").className = "live live-wait";
    $("#exp-run-live").textContent = "正在当前现场库准备标准场景（提交基准包裹并走一次 wait 保存）…";
    try {
      const data = await expApi("/api/experiment/prepare-scene", {});
      $("#exp-run-live").className = "live live-ok";
      $("#exp-run-live").textContent =
        `标准现场已就绪：标记 ${data.prepared_marker}，基准检查点 #${data.base_checkpoint_id}，` +
        `目标包裹 ${data.targets?.at(-1)?.parcel_id || ""}（双原件 #${data.targets?.at(-1)?.scan_input_id}/#${data.targets?.at(-1)?.weight_input_id}）`;
      await refreshExperiment();
      refresh();
    } catch (e) {
      $("#exp-run-live").className = "live live-bad";
      $("#exp-run-live").textContent = `准备失败：${e.message}`;
      alert(e.message);
    } finally {
      btn.disabled = false;
    }
  });

  $("#btn-exp-inspect").addEventListener("click", async () => {
    try {
      await expApi("/api/experiment/inspect", {});
      await refreshExperiment();
      const p = expState && expState.baseline;
      if (p) alert(p.ready
        ? `基线满足条件：检查点 #${p.latest_checkpoint_id}，合格目标包裹 ${p.targets.length} 个`
        : `基线不满足条件：${p.missing.join("；")}`);
    } catch (e) { alert(e.message); }
  });

  $("#btn-exp-run").addEventListener("click", async () => {
    const btn = $("#btn-exp-run");
    btn.disabled = true;
    expSelectedRunId = null;
    try {
      const data = await expApi("/api/experiment/run", {
        live_traffic: $("#exp-traffic-run").checked,
        traffic_interval: 0.2,
      });
      $("#exp-run-live").className = "live live-wait";
      $("#exp-run-live").textContent = `试验轮次已受理：${data.run_id}`;
      await refreshExperiment();
    } catch (e) {
      btn.disabled = false;
      alert(e.message);
    }
  });

  $("#btn-exp-traffic").addEventListener("click", async () => {
    const enable = !(expState && expState.traffic && expState.traffic.running);
    try {
      await expApi("/api/experiment/traffic", { enabled: enable, interval_seconds: 0.2 });
      await refreshExperiment();
    } catch (e) { alert(e.message); }
  });

  refreshExperiment();
  setInterval(() => { if (!expPolling) refreshExperiment(); }, 1200);
}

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
  initExperiment();
}

document.addEventListener("DOMContentLoaded", boot);
