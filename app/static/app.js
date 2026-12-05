/* NUMA 准入演练台前端：状态轮询 + 渲染 + 手动操作 + 页面内自动演练。
   纯原生 JS，无外部依赖。所有数据来自 /api/*，状态以服务端为准。 */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const TERMINAL = new Set(["receipt_rejected", "failed", "reclaimed"]);

const STATUS_META = {
  waiting_receipt: ["badge-wait", "等待回执"],
  admitted: ["badge-ok", "已准入"],
  receipt_rejected: ["badge-bad", "回执被拒·已归还"],
  failed: ["badge-bad", "分配失败·已归还"],
  unbinding: ["badge-wait", "已停机·等待VF解绑"],
  unbind_failed: ["badge-bad", "解绑失败·VF仍占用"],
  reclaimed: ["badge-ok", "回收完成"],
};
const RECEIPT_META = {
  held: ["badge-receipt-held", "扣住中"],
  approved: ["badge-receipt-ok", "已放行"],
  rejected: ["badge-receipt-bad", "已拒绝"],
  stale: ["badge-receipt-bad", "已作废"],
};
const RECLAIM_STYLE_META = {
  stop_first: "停机即还核/大页",
  with_unbind: "解绑成功后一起归还",
};
const ACTION_META = {
  claim: ["act-claim", "领取"],
  return: ["act-return", "归还"],
  return_skip: ["act-return", "跳过归还"],
  confirm: ["act-confirm", "确认"],
  release: ["act-release", "放行回执"],
  reject: ["act-reject", "拒绝回执"],
  receipt_created: ["act-other", "回执生成"],
  receipt_release: ["act-release", "放行"],
  receipt_reject: ["act-reject", "拒绝"],
  receipt_stale: ["act-reject", "过期回执"],
  submit: ["act-other", "提交"],
  admit: ["act-confirm", "准入"],
  rollback: ["act-return", "回滚"],
  capacity_denied: ["act-reject", "容量拒绝"],
  waiting_receipt: ["act-other", "等待"],
  downtime_ack: ["act-other", "确认停机"],
  cpu_hp_release: ["act-return", "归还核/页"],
  reclaim_wait: ["act-other", "等待解绑"],
  waiting_unbind: ["act-other", "等待解绑"],
  vf_release: ["act-return", "归还VF"],
  unbind_failed: ["act-reject", "解绑失败"],
  unbind_retry: ["act-other", "重试解绑"],
  reclaim_done: ["act-confirm", "回收完成"],
  node_reset: ["act-other", "重置节点"],
};

const PRESETS = {
  o1: { cores: 2, hugepages: 2, vf: true, policy: "reserve_first", hold_receipt: true },
  o2: { cores: 2, hugepages: 2, vf: false, policy: "reserve_first", hold_receipt: false },
  zone: { cores: 3, hugepages: 0, vf: false, policy: "reserve_first", hold_receipt: false },
  after: { cores: 2, hugepages: 2, vf: true, policy: "after_receipt", hold_receipt: true },
};

let state = null;
let refreshTimer = null;
let drillRunning = false;

/* ------------------------------------------------------------------ API */
async function apiGet(path) {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  const data = await resp.json().catch(() => null);
  if (!resp.ok) throw new Error(data?.error || `HTTP ${resp.status}`);
  return data;
}
async function apiPost(path, body) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await resp.json().catch(() => null);
  if (!resp.ok || (data && data.ok === false)) {
    throw new Error(data?.error || `HTTP ${resp.status}`);
  }
  return data;
}

/* -------------------------------------------------------------- 工具函数 */
function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}
function shortResId(id) {
  if (!id) return "—";
  const m = /^numa(\d+)-(core|hp|vf)(\d+)$/.exec(id);
  if (!m) return id;
  const label = { core: "核", hp: "页", vf: "VF" }[m[2]];
  return `${label}${m[3]}`;
}
function hhmmss(ts) {
  return ts ? String(ts).slice(11, 19) : "";
}
function toast(message, type = "info") {
  const box = $("#toast");
  box.textContent = message;
  box.className = `toast show ${type}`;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { box.className = "toast"; }, 3800);
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* -------------------------------------------------------------- 渲染：拓扑 */
function buildPhaseMap(snapshot) {
  const map = {};
  for (const order of snapshot.orders) {
    for (const res of order.resources) {
      map[res.id] = { order: order.id, phase: res.phase };
    }
  }
  return map;
}

function resourceChip(res, phaseMap) {
  if (!res.owner) {
    return `<span class="chip chip-free" title="${esc(res.id)}：空闲">${esc(shortResId(res.id))}</span>`;
  }
  const info = phaseMap[res.id] || {};
  const cls = info.phase === "allocated" ? "chip-alloc" : "chip-reserved";
  const phaseText = info.phase === "allocated" ? "正式分配" : "预留";
  return `<span class="chip ${cls}" title="${esc(res.id)}｜owner ${esc(res.owner)}｜${phaseText}">`
    + `${esc(res.owner)}·${esc(shortResId(res.id))}</span>`;
}

function resourceRow(label, total, free, resources, phaseMap) {
  const zero = free === 0 ? " zero" : "";
  return `
    <div class="res-row">
      <div class="res-row-label">
        <span>${label}</span>
        <span class="free-count${zero}">空闲 ${free}/${total}</span>
      </div>
      <div class="chips">${resources.map((r) => resourceChip(r, phaseMap)).join("")}</div>
    </div>`;
}

function renderZones(snapshot) {
  const phaseMap = buildPhaseMap(snapshot);
  $("#zones").innerHTML = snapshot.zones.map((z) => `
    <div class="zone-card zone-${z.index}">
      <div class="zone-head">
        <span class="zone-name">${esc(z.name)}</span>
        <span class="zone-total">核 ${z.totals.cores} · 大页 ${z.totals.hugepages} · VF ${z.totals.vf}</span>
      </div>
      <div class="zone-body">
        ${resourceRow("独占 CPU 核", z.totals.cores, z.free.cores, z.resources.cores, phaseMap)}
        ${resourceRow("大页 HugePages", z.totals.hugepages, z.free.hugepages, z.resources.hugepages, phaseMap)}
        ${resourceRow("网卡 VF", z.totals.vf, z.free.vf, z.resources.vf, phaseMap)}
      </div>
    </div>`).join("");
}

/* -------------------------------------------------------------- 渲染：订单 */
function receiptHtmlFor(receipt) {
  if (!receipt) return `<span class="muted">无回执</span>`;
  const [cls, text] = RECEIPT_META[receipt.status] || ["badge-wait", receipt.status_text];
  return `<div class="receipt-cell">${esc(receipt.id)}<small class="mono"> · ${esc(receipt.kind_text || "回执")}</small></div>
          <span class="badge ${cls}">${esc(text)}</span>`;
}

function holdsHtml(order) {
  const chips = [];
  const h = order.holds || {};
  if (h.cores) chips.push(`<span class="hold-chip">核 ×${h.cores}</span>`);
  if (h.hugepages) chips.push(`<span class="hold-chip">大页 ×${h.hugepages}</span>`);
  if (h.vf) chips.push(`<span class="hold-chip hold-vf">VF ×${h.vf}</span>`);
  if (!chips.length) return `<span class="hold-none">无（已全部归还）</span>`;
  return `<div class="hold-tags">${chips.join("")}</div>`;
}

function reclaimActionsHtml(order) {
  const rec = order.reclaim;
  if (!rec) return "";
  const styleOptions = Object.entries(RECLAIM_STYLE_META)
    .map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  let html = "";
  if (order.status === "admitted") {
    html = `
      <div class="reclaim-box">
        <div class="reclaim-title">压测结束 · 确认 Pod 已停机后回收</div>
        <div class="reclaim-controls">
          <select data-role="reclaim-style" class="select-sm">${styleOptions}</select>
          <button class="btn btn-sm btn-primary" data-action="downtime" data-oid="${esc(order.id)}">确认停机并回收</button>
        </div>
      </div>`;
  } else if (order.status === "unbinding" || order.status === "unbind_failed") {
    const att = rec.last_attempt;
    const cur = att ? `${att.receipt_id}（第 ${att.attempt} 次）` : "—";
    html = `
      <div class="reclaim-box">
        <div class="reclaim-title">回收进度：${esc(RECLAIM_STYLE_META[rec.reclaim_style] || rec.reclaim_style || "")}
          ｜解绑尝试 ${rec.attempts} 次｜当前回执 ${esc(cur)}</div>
        ${rec.last_error ? `<div class="reclaim-error">✗ ${esc(rec.last_error)}（VF 仍归本单，可重试）</div>` : ""}
        <div class="reclaim-controls">
          ${order.status === "unbind_failed" ? `<button class="btn btn-sm btn-ghost" data-action="unbind-retry" data-oid="${esc(order.id)}">重试解绑</button>` : ""}
          <button class="btn btn-sm btn-success" data-action="unbind-ok" data-oid="${esc(order.id)}">模拟解绑成功</button>
          <button class="btn btn-sm btn-danger" data-action="unbind-fail" data-oid="${esc(order.id)}">模拟解绑失败</button>
        </div>
      </div>`;
  } else if (order.status === "reclaimed") {
    html = `<div class="reclaim-box reclaim-done">✓ 回收完成：核/大页/VF 已全部归还
      <small>（已归还 核 ${rec.released.cores} / 大页 ${rec.released.hugepages} / VF ${rec.released.vf}）</small></div>`;
  }
  return html;
}

function renderOrders(snapshot) {
  const tbody = $("#orders-tbody");
  $("#orders-count").textContent = `共 ${snapshot.orders.length} 单`;
  if (!snapshot.orders.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty">暂无申请 —— 在左侧填写表单提交，或点击「一键剧本参数」。</td></tr>`;
    return;
  }
  const receiptById = new Map(snapshot.receipts.map((r) => [r.id, r]));
  tbody.innerHTML = [...snapshot.orders].reverse().map((o) => {
    const [badgeCls, badgeText] = STATUS_META[o.status] || ["badge-wait", o.status];
    const receipt = o.receipt_id ? receiptById.get(o.receipt_id) : null;
    const unbindRid = o.reclaim && o.reclaim.last_attempt ? o.reclaim.last_attempt.receipt_id : null;
    const unbindReceipt = unbindRid ? receiptById.get(unbindRid) : null;
    const resHtml = o.resources.length
      ? `<div class="res-tags">${o.resources.map((r) => `
           <span class="res-tag ${r.phase}" title="${esc(r.id)}（${esc(r.kind_text)}，${r.phase === "allocated" ? "正式分配" : "预留"}）">
             ${esc(shortResId(r.id))}<small>${esc(r.kind_text)}</small>
           </span>`).join("")}</div>`
      : `<span class="muted">无（未领取）</span>`;
    let actionsHtml = `<span class="muted">—</span>`;
    if (o.status === "waiting_receipt" && receipt && receipt.status === "held") {
      actionsHtml = `
        <div class="row-actions">
          <button class="btn btn-sm btn-success" data-action="release" data-rid="${esc(o.receipt_id)}">放行回执</button>
          <button class="btn btn-sm btn-danger" data-action="reject" data-rid="${esc(o.receipt_id)}">拒绝回执</button>
        </div>`;
    } else if (o.status === "waiting_receipt") {
      actionsHtml = `<span class="muted">回执处理中…</span>`;
    }
    return `
      <tr>
        <td><strong>${esc(o.id)}</strong><br><span class="muted mono" style="font-family:var(--mono);font-size:11px">${hhmmss(o.created_at)}</span></td>
        <td class="demand-cell">核 ×${o.demand.cores}<br>大页 ×${o.demand.hugepages}<br>${o.demand.vf ? "VF ×1" : "无 VF"}</td>
        <td><span title="${esc(o.policy_text)}">${o.policy === "reserve_first" ? "先预留" : "回执后分配"}</span></td>
        <td>${receiptHtmlFor(receipt)}
            ${unbindReceipt ? `<div class="unbind-receipt">解绑：${receiptHtmlFor(unbindReceipt)}</div>` : ""}</td>
        <td>
          <span class="badge ${badgeCls}">${esc(badgeText)}</span><br>
          <span class="zone-tag">分配区：${o.zone === null ? "—" : `NUMA${o.zone}`}</span>
        </td>
        <td>${resHtml}
          <div class="holds-label">仍占用：</div>${holdsHtml(o)}</td>
        <td><div class="reason">${esc(o.reason || "")}</div>${actionsHtml}${reclaimActionsHtml(o)}</td>
      </tr>`;
  }).join("");
}

/* -------------------------------------------------------------- 渲染：台账 */
function actionBadge(action) {
  const [cls, text] = ACTION_META[action] || ["act-other", action];
  return `<span class="act ${cls}">${esc(text)}</span>`;
}

function renderVfLedger(snapshot) {
  const tbody = $("#vf-tbody");
  const events = [...snapshot.vf_ledger].reverse();
  if (!events.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">尚无 VF 领还记录（提交带 VF 的申请后出现）。</td></tr>`;
    return;
  }
  tbody.innerHTML = events.map((e) => `
    <tr>
      <td class="mono">${esc(hhmmss(e.ts))}</td>
      <td><strong>${esc(e.order_id || "—")}</strong></td>
      <td class="mono">${esc(e.resource_id || "—")}</td>
      <td>${e.zone === null || e.zone === undefined ? "—" : `NUMA${e.zone}`}</td>
      <td>${actionBadge(e.action)}</td>
      <td class="reason">${esc(e.detail || "")}</td>
    </tr>`).join("");
}

function renderFullLedger(snapshot) {
  const tbody = $("#ledger-tbody");
  const events = [...snapshot.ledger].reverse();
  tbody.innerHTML = events.map((e) => `
    <tr>
      <td class="mono">${e.seq}</td>
      <td class="mono">${esc(hhmmss(e.ts))}</td>
      <td>${esc(e.order_id || "—")}</td>
      <td>${esc(e.kind_text || e.kind)}</td>
      <td class="mono">${esc(e.resource_id || "—")}</td>
      <td>${e.zone === null || e.zone === undefined ? "—" : `NUMA${e.zone}`}</td>
      <td>${actionBadge(e.action)}</td>
      <td class="reason">${esc(e.detail || "")}</td>
    </tr>`).join("");
}

function renderConfig(snapshot) {
  const grid = $("#config-grid");
  grid.innerHTML = snapshot.config.map((z) => `
    <div class="config-zone">
      <div class="config-zone-title">NUMA${z.index}</div>
      <label>独占核 <input type="number" min="0" max="128" data-z="${z.index}" data-k="cores" value="${z.cores}"></label>
      <label>大页 <input type="number" min="0" max="4096" data-z="${z.index}" data-k="hugepages" value="${z.hugepages}"></label>
      <label>网卡 VF <input type="number" min="0" max="64" data-z="${z.index}" data-k="vf" value="${z.vf}"></label>
    </div>`).join("");
}

function renderAll(snapshot) {
  renderZones(snapshot);
  renderOrders(snapshot);
  renderVfLedger(snapshot);
  renderFullLedger(snapshot);
  $("#server-time").textContent = snapshot.server_time ? snapshot.server_time.slice(11, 19) : "";
  $("#poll-dot").classList.remove("err");
}

async function refresh() {
  try {
    state = await apiGet("/api/state");
    renderAll(state);
  } catch (err) {
    $("#poll-dot").classList.add("err");
  }
}

/* -------------------------------------------------------------- 表单操作 */
function readForm() {
  return {
    cores: Number($("#in-cores").value),
    hugepages: Number($("#in-hp").value),
    vf: $("#in-vf").checked,
    policy: $("#in-policy").value,
    hold_receipt: $("#in-hold").checked,
  };
}

async function submitPayload(payload, { silent = false } = {}) {
  const errBox = $("#form-error");
  errBox.hidden = true;
  try {
    const data = await apiPost("/api/orders", payload);
    state = data.state || (await apiGet("/api/state"));
    renderAll(state);
    if (!silent) toast(`已提交 ${data.order.id}：${data.order.status_text}`, "ok");
    return data.order;
  } catch (err) {
    errBox.textContent = `提交被拒绝（参数校验）：${err.message}`;
    errBox.hidden = false;
    if (!silent) toast(err.message, "err");
    throw err;
  }
}

$("#in-vf").addEventListener("change", () => {
  const vfOn = $("#in-vf").checked;
  $("#in-hold").disabled = !vfOn;
  if (!vfOn) $("#in-hold").checked = false;
});

$("#order-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  await submitPayload(readForm());
});

$$(".btn-preset").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const preset = PRESETS[btn.dataset.preset];
    if (!preset) return;
    // 同步表单，便于随后手动微调
    $("#in-cores").value = preset.cores;
    $("#in-hp").value = preset.hugepages;
    $("#in-vf").checked = preset.vf;
    $("#in-policy").value = preset.policy;
    $("#in-hold").checked = preset.hold_receipt;
    $("#in-hold").disabled = !preset.vf;
    btn.disabled = true;
    try {
      const order = await submitPayload(preset, { silent: true });
      toast(`剧本单 ${order.id} 已提交：${order.status_text}`, order.status === "failed" ? "err" : "ok");
    } catch {
      // submitPayload 已展示表单错误与 toast
    } finally {
      btn.disabled = false;
    }
  });
});

$("#btn-reset").addEventListener("click", async () => {
  if (!window.confirm("重置将清空全部申请、回执与台账，并恢复样例节点（两区各 2 核；NUMA0 有 2 大页、1 VF）。确定？")) return;
  try {
    const data = await apiPost("/api/reset", {});
    state = data.state;
    renderConfig(state);
    renderAll(state);
    toast("节点已重置为样例配置", "ok");
  } catch (err) {
    toast(`重置失败：${err.message}`, "err");
  }
});

$("#btn-apply-config").addEventListener("click", async () => {
  const zones = [0, 1].map((z) => {
    const get = (k) => Number($(`input[data-z="${z}"][data-k="${k}"]`).value);
    return { cores: get("cores"), hugepages: get("hugepages"), vf: get("vf") };
  });
  try {
    const data = await apiPost("/api/reset", { zones });
    state = data.state;
    renderConfig(state);
    renderAll(state);
    toast("已按自定义配置重置节点", "ok");
  } catch (err) {
    toast(`配置无效：${err.message}`, "err");
  }
});

/* 订单表里的操作按钮（事件委托，轮询重渲染不丢监听） */
$("#orders-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn || btn.disabled) return;
  const action = btn.dataset.action;
  btn.disabled = true;
  try {
    let data;
    if (action === "release" || action === "reject") {
      const rid = btn.dataset.rid;
      data = await apiPost(`/api/receipts/${encodeURIComponent(rid)}/${action}`, {});
      const label = action === "release" ? "放行" : "拒绝";
      toast(`回执 ${rid} 已${label} → ${data.order.id}：${data.order.status_text}`,
        data.order.status === "admitted" ? "ok" : "err");
    } else if (action === "downtime") {
      const styleSel = btn.closest(".reclaim-box").querySelector("select[data-role='reclaim-style']");
      const reclaimStyle = styleSel ? styleSel.value : "stop_first";
      if (!window.confirm(`确认 ${btn.dataset.oid} 的 Pod 已停机，并按「${RECLAIM_STYLE_META[reclaimStyle]}」回收资源？`)) {
        btn.disabled = false;
        return;
      }
      data = await apiPost(`/api/orders/${encodeURIComponent(btn.dataset.oid)}/downtime`,
        { reclaim_style: reclaimStyle });
      toast(`${data.order.id} 已确认停机：${data.order.status_text}`, "ok");
    } else if (action === "unbind-retry") {
      data = await apiPost(`/api/orders/${encodeURIComponent(btn.dataset.oid)}/unbind-retry`, {});
      toast(`${data.order.id} 已重试解绑，新回执 ${data.order.reclaim.last_attempt.receipt_id}`, "ok");
    } else if (action === "unbind-ok" || action === "unbind-fail") {
      const oid = btn.dataset.oid;
      const current = (state?.orders || []).find((o) => o.id === oid);
      const rid = current?.reclaim?.last_attempt?.receipt_id;
      if (!rid) throw new Error("找不到当前解绑回执");
      const act = action === "unbind-ok" ? "release" : "reject";
      data = await apiPost(`/api/receipts/${encodeURIComponent(rid)}/${act}`, {});
      toast(`解绑回执 ${rid} ${action === "unbind-ok" ? "成功" : "失败"} → ${data.order.id}：${data.order.status_text}`,
        data.order.status === "reclaimed" ? "ok" : "err");
    } else {
      btn.disabled = false;
      return;
    }
    state = data.state || await apiGet("/api/state");
    renderAll(state);
  } catch (err) {
    toast(`操作失败：${err.message}`, "err");
    btn.disabled = false;
    refresh();
  }
});

/* ----------------------------------------------------- 页面内自动演练 */
function drillLog(message, cls = "info") {
  const box = $("#drill-log");
  const line = document.createElement("div");
  line.className = `log-line log-${cls}`;
  const t = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  line.textContent = `[${t}] ${message}`;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}
function drillCheck(cond, message) {
  drillLog(`${cond ? "✓" : "✗"} ${message}`, cond ? "ok" : "bad");
  return Boolean(cond);
}
async function waitOrderTerminal(id, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const snap = await apiGet("/api/state");
    const order = snap.orders.find((o) => o.id === id);
    if (order && TERMINAL.has(order.status)) return { snap, order };
    await sleep(200);
  }
  throw new Error(`等待订单 ${id} 办结超时`);
}
function freeOf(snap, z) {
  const zone = snap.zones.find((x) => x.index === z);
  return { cores: zone.free.cores, hp: zone.free.hugepages, vf: zone.free.vf };
}

async function runDrill(branch) {
  if (drillRunning) return;
  drillRunning = true;
  $("#drill-release").disabled = true;
  $("#drill-reject").disabled = true;
  const box = $("#drill-log");
  box.innerHTML = "";
  const branchCn = branch === "release" ? "放行" : "拒绝";
  let allPass = true;
  try {
    drillLog(`===== 自动演练 · ${branchCn}分支开始 =====`, "dim");
    drillLog("步骤0：重置为样例节点（NUMA0：2核/2大页/1VF；NUMA1：2核/0/0）");
    await apiPost("/api/reset", {});
    await sleep(150);
    let snap = await apiGet("/api/state");
    state = snap; renderConfig(snap); renderAll(snap);
    allPass &= drillCheck(
      JSON.stringify(freeOf(snap, 0)) === JSON.stringify({ cores: 2, hp: 2, vf: 1 })
      && JSON.stringify(freeOf(snap, 1)) === JSON.stringify({ cores: 2, hp: 0, vf: 0 }),
      "样例初始余量正确：NUMA0={2核,2页,1VF}，NUMA1={2核,0页,0VF}");

    drillLog("步骤1：提交首单 O1（2核+2大页+VF，扣住回执，策略=先预留）");
    const o1 = (await apiPost("/api/orders", PRESETS.o1)).order;
    drillLog(`  → ${o1.id} 状态=${o1.status_text}，分配区=NUMA${o1.zone}，回执=${o1.receipt_id}（扣住）`);
    snap = await apiGet("/api/state"); state = snap; renderAll(snap);
    allPass &= drillCheck(o1.status === "waiting_receipt" && o1.zone === 0, "O1 进入等待回执且计划区为 NUMA0");
    allPass &= drillCheck(
      JSON.stringify(freeOf(snap, 0)) === JSON.stringify({ cores: 0, hp: 0, vf: 0 }),
      "先预留生效：O1 已占 NUMA0 全部 2核/2大页/1VF，余量归零（不可重领）");
    allPass &= drillCheck(
      JSON.stringify(freeOf(snap, 1)) === JSON.stringify({ cores: 2, hp: 0, vf: 0 }),
      "NUMA1 余量未受影响：{2核,0页,0VF}");

    drillLog("步骤2：提交第二单 O2（2核+2大页，无VF，先预留）—— 此时 O1 回执仍扣住");
    const o2Raw = (await apiPost("/api/orders", PRESETS.o2)).order;
    const o2 = (await waitOrderTerminal(o2Raw.id)).order;
    drillLog(`  → ${o2.id} 已办结：${o2.status_text}`);
    drillLog(`  → 原因：${o2.reason}`, o2.status === "failed" ? "warn" : "info");
    allPass &= drillCheck(TERMINAL.has(o2.status), "第二单在首单等待回执期间正常办结（不被扣回执阻塞）");
    allPass &= drillCheck(o2.status === "failed" && o2.zone === null,
      "O2 因单区无法同区领齐而失败：NUMA0 被 O1 预留占满，NUMA1 有核无大页");
    allPass &= drillCheck(o2.resources.length === 0, "O2 未领取任何资源（选不出可行区，无需回滚）");

    snap = await apiGet("/api/state");
    const o1Still = snap.orders.find((o) => o.id === o1.id);
    allPass &= drillCheck(o1Still.status === "waiting_receipt", "O2 办结后 O1 仍在等待回执，状态未被干扰");
    state = snap; renderAll(snap);

    drillLog(`步骤3：对 O1 回执 ${o1.receipt_id} 执行【${branchCn}】`);
    const resolved = await apiPost(`/api/receipts/${o1.receipt_id}/${branch}`, {});
    const o1Final = resolved.order;
    snap = resolved.state || await apiGet("/api/state");
    state = snap; renderAll(snap);
    drillLog(`  → O1 终态：${o1Final.status_text}`);
    drillLog(`  → 说明：${o1Final.reason}`, o1Final.status === "admitted" ? "ok" : "warn");

    const f0 = freeOf(snap, 0), f1 = freeOf(snap, 1);
    if (branch === "release") {
      allPass &= drillCheck(o1Final.status === "admitted" && o1Final.zone === 0,
        "放行后 O1 准入，分配区 NUMA0");
      allPass &= drillCheck(
        JSON.stringify(f0) === JSON.stringify({ cores: 0, hp: 0, vf: 0 }),
        `放行分支终态 NUMA0 余量={${f0.cores}核,${f0.hp}页,${f0.vf}VF}，期望全 0`);
      allPass &= drillCheck(
        JSON.stringify(f1) === JSON.stringify({ cores: 2, hp: 0, vf: 0 }),
        `放行分支终态 NUMA1 余量={${f1.cores}核,${f1.hp}页,${f1.vf}VF}，期望 {2,0,0}`);
      const vfEvents = snap.vf_ledger.filter((e) => e.order_id === o1.id);
      const hasClaim = vfEvents.some((e) => e.action === "claim" && e.resource_id === "numa0-vf0");
      const hasReturn = vfEvents.some((e) => e.action === "return");
      allPass &= drillCheck(hasClaim && !hasReturn, "VF 台账：O1 有 numa0-vf0 领取记录、无归还记录（一直持有）");
    } else {
      allPass &= drillCheck(o1Final.status === "receipt_rejected", "拒绝后 O1 终态为「回执被拒·资源已归还」");
      allPass &= drillCheck(o1Final.resources.length === 0, "O1 名下资源已全部清空（核/大页/VF 均归还）");
      allPass &= drillCheck(
        JSON.stringify(f0) === JSON.stringify({ cores: 2, hp: 2, vf: 1 })
        && JSON.stringify(f1) === JSON.stringify({ cores: 2, hp: 0, vf: 0 }),
        `拒绝分支终态余量恢复样例：NUMA0={${f0.cores},${f0.hp},${f0.vf}}，NUMA1={${f1.cores},${f1.hp},${f1.vf}}`);
      const vfEvents = snap.vf_ledger.filter((e) => e.order_id === o1.id);
      const hasClaim = vfEvents.some((e) => e.action === "claim" && e.resource_id === "numa0-vf0");
      const hasReturn = vfEvents.some((e) => e.action === "return" && e.resource_id === "numa0-vf0");
      allPass &= drillCheck(hasClaim && hasReturn, "VF 台账：O1 对 numa0-vf0 同时有领取与归还记录");
    }
    const o2Final = snap.orders.find((o) => o.id === o2.id);
    allPass &= drillCheck(o2Final.status === "failed", "第二单 O2 终态保持「分配失败」");

    drillLog(allPass ? "===== 演练完成：全部核对项通过 ✅ =====" : "===== 演练完成：存在核对不符项，请检查上方 ✗ =====",
      allPass ? "ok" : "bad");
  } catch (err) {
    drillLog(`演练异常中断：${err.message}`, "bad");
    toast(`自动演练失败：${err.message}`, "err");
  } finally {
    drillRunning = false;
    $("#drill-release").disabled = false;
    $("#drill-reject").disabled = false;
  }
}

$("#drill-release").addEventListener("click", () => runDrill("release"));
$("#drill-reject").addEventListener("click", () => runDrill("reject"));

/* ----------------------------------------------------- 停机回收自动自测 */
async function runReclaimDrill() {
  if (drillRunning) return;
  drillRunning = true;
  const btn = $("#drill-reclaim");
  btn.disabled = true;
  const box = $("#drill-log");
  box.innerHTML = "";
  let allPass = true;
  const note = (msg, cls = "info") => drillLog(msg, cls);
  const orderOf = (snap, id) => snap.orders.find((o) => o.id === id);
  const hold = (o) => o.holds;
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  const tryPost = async (path, body) => {
    const resp = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await resp.json().catch(() => null);
    return { status: resp.status, data };
  };

  try {
    note("===== 停机回收自测开始 =====", "dim");

    /* ---- 场景 1：无 VF 单确认停机即归还核/大页 ---- */
    note("场景1：无 VF 单（2核+2大页）准入后确认停机");
    let snap = await apiPost("/api/reset", {}).then((d) => d.state);
    state = snap; renderConfig(snap); renderAll(snap);
    const n1 = (await apiPost("/api/orders", PRESETS.o2)).order;
    allPass &= drillCheck(n1.status === "admitted" && n1.zone === 0, "无 VF 单准入 NUMA0");
    let data = await apiPost(`/api/orders/${n1.id}/downtime`, { reclaim_style: "stop_first" });
    let o = data.order;
    state = data.state; renderAll(state);
    allPass &= drillCheck(o.status === "reclaimed", "确认停机后无 VF 单直接显示回收完成");
    allPass &= drillCheck(same(hold(o), { cores: 0, hugepages: 0, vf: 0 }), "该单已不占用任何资源");
    allPass &= drillCheck(same(o.reclaim.released, { cores: 2, hugepages: 2, vf: 0 }),
      "归还计数：2 核 / 2 大页 / 0 VF");
    const z0a = state.zones[0].free;
    allPass &= drillCheck(same(z0a, { cores: 2, hugepages: 2, vf: 1 }),
      `NUMA0 余量恢复 {${z0a.cores},${z0a.hugepages},${z0a.vf}}`);
    const rets = state.ledger.filter((e) => e.order_id === n1.id && e.action === "return");
    allPass &= drillCheck(rets.length === 4, `归还事件恰好 4 条（核2+页2），实际 ${rets.length}`);

    /* ---- 场景 2：带 VF 单解绑失败、重试、旧回执、新申请 ---- */
    note("场景2：带 VF 单回收（扩大库存：NUMA0=4核/4页/1VF），解绑失败后重试", "dim");
    snap = (await apiPost("/api/reset", { zones: [
      { cores: 4, hugepages: 4, vf: 1 }, { cores: 2, hugepages: 0, vf: 0 },
    ] })).state;
    state = snap; renderConfig(snap); renderAll(snap);
    const a = (await apiPost("/api/orders", PRESETS.o1)).order;   // 2核2页VF 扣回执
    allPass &= drillCheck(a.status === "waiting_receipt" && a.zone === 0, "带 VF 单等待分配回执");
    await apiPost(`/api/receipts/${a.receipt_id}/release`, {});
    snap = await apiGet("/api/state");
    const aAdm = orderOf(snap, a.id);
    allPass &= drillCheck(aAdm.status === "admitted", "分配回执放行后准入");

    data = await apiPost(`/api/orders/${a.id}/downtime`, { reclaim_style: "stop_first" });
    o = data.order; state = data.state; renderAll(state);
    allPass &= drillCheck(o.status === "unbinding", "确认停机后进入「等待 VF 解绑」而非回收完成");
    allPass &= drillCheck(same(hold(o), { cores: 0, hugepages: 0, vf: 1 }), "核/大页已归还，VF 仍归原单");
    const ubRid = o.reclaim.last_attempt.receipt_id;
    allPass &= drillCheck(ubRid && state.receipts.find((r) => r.id === ubRid)?.kind === "unbind",
      `生成解绑回执 ${ubRid}`);
    const z0 = state.zones[0].free;
    allPass &= drillCheck(same(z0, { cores: 4, hugepages: 4, vf: 0 }),
      `解绑前核/页已归还：NUMA0 余量 {${z0.cores},${z0.hugepages},${z0.vf}}`);

    // 解绑成功前，其他申请照常办结
    const n2 = (await apiPost("/api/orders", PRESETS.o2)).order;
    allPass &= drillCheck(n2.status === "admitted" && n2.zone === 0,
      "VF 未解绑期间无 VF 新申请照常准入 NUMA0");
    snap = await apiGet("/api/state");
    allPass &= drillCheck(same(orderOf(snap, a.id).holds, { cores: 0, hugepages: 0, vf: 1 }),
      "新申请准入未影响原单仍占用的 VF");

    // 解绑失败
    data = await apiPost(`/api/receipts/${ubRid}/reject`, {});
    o = data.order; state = data.state; renderAll(state);
    allPass &= drillCheck(o.status === "unbind_failed", "模拟解绑失败 → 状态「解绑失败·VF 仍占用」");
    allPass &= drillCheck(same(hold(o), { cores: 0, hugepages: 0, vf: 1 }), "失败后 VF 仍归原单");
    const n3 = (await apiPost("/api/orders", { cores: 1, hugepages: 0, vf: true,
      policy: "reserve_first", hold_receipt: true })).order;
    allPass &= drillCheck(n3.status === "failed", "VF 被占用期间，新 VF 申请照常办结（失败）");

    // 重试后再送旧回执
    data = await apiPost(`/api/orders/${a.id}/unbind-retry`, {});
    o = data.order; state = data.state; renderAll(state);
    const newRid = o.reclaim.last_attempt.receipt_id;
    allPass &= drillCheck(o.status === "unbinding" && newRid !== ubRid,
      `解绑重试生成新回执 ${newRid}，旧回执 ${ubRid} 作废`);
    let oldReplay = await tryPost(`/api/receipts/${ubRid}/release`, {});
    allPass &= drillCheck(oldReplay.status === 409, "旧回执（成功）重送被拒（409）");
    snap = await apiGet("/api/state");
    allPass &= drillCheck(same(orderOf(snap, a.id).holds, { cores: 0, hugepages: 0, vf: 1 })
      && state.zones[0].free.vf === 0, "旧回执没有多记归还，VF 仍归原单");
    const n2holds = orderOf(snap, n2.id).holds;
    allPass &= drillCheck(same(n2holds, { cores: 2, hugepages: 2, vf: 0 }),
      "旧回执未动到已分给新单的核/大页");

    // 新回执解绑成功：全部归还后才显示回收完成
    data = await apiPost(`/api/receipts/${newRid}/release`, {});
    o = data.order; state = data.state; renderAll(state);
    allPass &= drillCheck(o.status === "reclaimed", "新回执解绑成功后显示回收完成");
    allPass &= drillCheck(same(hold(o), { cores: 0, hugepages: 0, vf: 0 }), "该单不再占用任何资源");
    allPass &= drillCheck(same(o.reclaim.released, { cores: 2, hugepages: 2, vf: 1 }),
      "归还计数只记一次：核2/页2/VF1");
    allPass &= drillCheck(state.zones[0].free.vf === 1, "VF 已回到空闲池");
    const s2 = await tryPost(`/api/receipts/${ubRid}/release`, {});
    allPass &= drillCheck(s2.status === 409, "回收完成后旧回执重送仍被拒");
    allPass &= drillCheck(orderOf(await apiGet("/api/state"), n2.id).status === "admitted",
      "新单资源未被重送回执影响");

    // 回收后 VF 可被新单领取；旧分配回执重送也不能动新单
    const n4 = (await apiPost("/api/orders", { cores: 1, hugepages: 1, vf: true,
      policy: "reserve_first", hold_receipt: false })).order;
    allPass &= drillCheck(n4.status === "admitted" && n4.holds.vf === 1,
      "回收后新 VF 申请可正常准入并持有 VF");
    const allocReplay = await tryPost(`/api/receipts/${a.receipt_id}/reject`, {});
    allPass &= drillCheck(allocReplay.status === 409, "原单分配回执重送被拒（409）");
    snap = await apiGet("/api/state");
    allPass &= drillCheck(orderOf(snap, n4.id).status === "admitted"
      && orderOf(snap, n4.id).holds.vf === 1, "重送回执没有动到新单已领的 VF");

    drillLog(allPass ? "===== 回收自测完成：全部核对项通过 ✅ =====" : "===== 回收自测完成：存在核对不符项，请检查上方 ✗ =====",
      allPass ? "ok" : "bad");
  } catch (err) {
    drillLog(`回收自测异常中断：${err.message}`, "bad");
    toast(`回收自测失败：${err.message}`, "err");
  } finally {
    drillRunning = false;
    btn.disabled = false;
    refresh();
  }
}

$("#drill-reclaim").addEventListener("click", runReclaimDrill);

/* -------------------------------------------------------------- 启动轮询 */
renderConfig({ config: [
  { index: 0, cores: 2, hugepages: 2, vf: 1 },
  { index: 1, cores: 2, hugepages: 0, vf: 0 },
] });
refresh();
refreshTimer = setInterval(refresh, 1000);
