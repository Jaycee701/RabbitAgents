/* app-settings.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
async function renderSecurity() {
  const gen = ++renderGen;
  const [{ approvals, pending }, { audit }, { settings }, verdictData] = await Promise.all([
    api("/api/approvals"), api("/api/audit?limit=80"), api("/api/settings"),
    // 复核裁决是「为什么这次没拦」的唯一证据；接口不可用时降级为空，不影响审批主流程
    api("/api/verdicts?limit=20").catch(() => ({ verdicts: [], stats: {} })),
  ]);
  if (staleRender(gen)) return;
  STATE.approvals = approvals;
  STATE.audit = audit;
  const pendingHtml = pending.length ? pending.map((a) => `
    <div class="card" style="padding:12px 14px;margin-bottom:9px;border-color:rgba(245,165,36,.4)">
      <div class="row">
        <span class="tag warn">${esc(a.risk)}</span>
        <b style="font-size:12.5px">${esc(a.action)}</b>
        <div class="spacer"></div>
        <span class="muted" style="font-size:10.5px">${hhmmss(a.requested_at)}</span>
      </div>
      <div class="muted" style="font-size:12px;margin:6px 0">${esc(a.reason)}</div>
      <div class="row">
        <span class="mono muted" style="font-size:10.5px">task ${esc(a.task_id || "-")}</span>
        <div class="spacer"></div>
        <button class="btn small primary" ${actAttr("decideApproval", [a.id, true])}>批准执行</button>
        <button class="btn small danger" ${actAttr("decideApproval", [a.id, false])}>驳回</button>
      </div>
    </div>`).join("") : `<div class="empty">没有待审批项。越界目标或破坏性工具出现时会自动挂起。</div>`;

  const histHtml = approvals.filter((a) => a.status !== "pending").slice(0, 12).map((a) => `
    <tr><td>${hhmmss(a.requested_at)}</td><td class="mono">${esc(a.action)}</td><td>${tag(a.status)}</td>
    <td class="trunc muted">${esc(a.reason)}</td><td class="muted">${esc(a.decided_by || "-")}</td></tr>`).join("");

  const auditHtml = audit.slice(0, 40).map((a) => `
    <tr><td class="mono muted">${hhmmss(a.ts)}</td><td>${esc(a.actor)}</td><td class="mono">${esc(a.action)}</td>
    <td class="trunc muted mono">${esc(a.target)}</td></tr>`).join("");

  const verdicts = (verdictData && verdictData.verdicts) || [];
  const vStats = (verdictData && verdictData.stats) || {};
  const verdictHtml = verdicts.length ? verdicts.map((v) => `
    <tr ${actAttr("openVerdictModal", [v.id])} style="cursor:pointer">
      <td class="mono muted">${hhmmss(v.created_at)}</td>
      <td>${(() => {
        // decision: allow / ask / deny → 绿 / 黄 / 红
        const cls = v.decision === "deny" ? "err" : (v.decision === "ask" ? "warn" : "ok");
        const label = v.decision === "deny" ? "拒绝" : (v.decision === "ask" ? "询问" : "放行");
        return `<span class="tag ${cls}">${label}</span>`;
      })()}</td>
      <td class="mono trunc" style="max-width:180px">${esc(v.action || "-")}</td>
      <td class="muted">${esc(v.agent_name || v.agent_id || "-")}</td>
      <td class="trunc muted">${esc(v.comment || "-")}</td>
    </tr>`).join("") : `<tr><td colspan="5" class="empty">还没有复核裁决记录（需先在设置里开启模型复核门）</td></tr>`;

  $("#view").innerHTML = `
    <div class="grid cols-4" style="margin-bottom:14px">
      <div class="card stat warn"><span class="k">待审批</span><span class="v">${pending.length}</span><span class="d">阻塞中的高风险动作</span></div>
      <div class="card stat"><span class="k">主动探测放行</span><span class="v" style="font-size:18px">${settings["security.allow_active_scan_in_scope"] === "true" ? "范围内自动" : "逐项审批"}</span><span class="d">security.allow_active_scan_in_scope</span></div>
      <div class="card stat ok"><span class="k">越界处理</span><span class="v" style="font-size:18px">强制审批</span><span class="d">范围外目标一律挂起</span></div>
      <div class="card stat"><span class="k">审计条目</span><span class="v">${audit.length}</span><span class="d">完整操作留痕</span></div>
    </div>
    <div class="split">
      <div>
        <div class="card" style="margin-bottom:14px">
          <div class="card-head"><h3>待审批队列</h3><span class="sub">批准后任务自动恢复</span></div>
          <div class="card-body">${pendingHtml}</div>
        </div>
        <div class="card">
          <div class="card-head"><h3>审计日志</h3><span class="sub">最近 40 条</span></div>
          <div class="table-wrap" style="max-height:420px;overflow-y:auto">
            <table><thead><tr><th>时间</th><th>操作者</th><th>动作</th><th>对象</th></tr></thead><tbody>${auditHtml || `<tr><td colspan="4" class="empty">暂无</td></tr>`}</tbody></table>
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><h3>审批历史</h3></div>
        <div class="table-wrap"><table><thead><tr><th>时间</th><th>动作</th><th>结果</th><th>原因</th><th>处理人</th></tr></thead>
        <tbody>${histHtml || `<tr><td colspan="5" class="empty">暂无</td></tr>`}</tbody></table></div>
        <div class="card-head" style="margin-top:12px;border-top:0.5px solid var(--line)">
          <h3>模型复核裁决</h3>
          <span class="sub">放行 ${vStats.allow || 0} · 询问 ${vStats.ask || 0} · 拒绝 ${vStats.deny || 0}</span></div>
        <div class="table-wrap" style="max-height:320px;overflow-y:auto"><table>
          <thead><tr><th>时间</th><th>结论</th><th>动作</th><th>Agent</th><th>说明</th></tr></thead>
          <tbody>${verdictHtml}</tbody></table></div>
      </div>
    </div>`;
}

/* 复核裁决详情：把实际送给模型的输入原文展开，人才能核对「为什么这次没拦」。 */
async function openVerdictModal(vid) {
  if (!vid) return;
  let v;
  try {
    v = await api(`/api/verdicts/${encodeURIComponent(vid)}`);
  } catch (e) {
    toast(`读取裁决失败：${e.message || e}`, "err");
    return;
  }
  const cls = v.decision === "deny" ? "err" : (v.decision === "ask" ? "warn" : "ok");
  const label = v.decision === "deny" ? "拒绝" : (v.decision === "ask" ? "询问" : "放行");
  showModal(`
    <div class="modal-head"><h2>复核裁决详情</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <dl class="kv" style="margin-bottom:12px">
        <dt>结论</dt><dd><span class="tag ${cls}">${label}</span></dd>
        <dt>动作</dt><dd class="mono">${esc(v.action || "-")}</dd>
        <dt>Agent</dt><dd>${esc(v.agent_name || v.agent_id || "-")}</dd>
        <dt>时间</dt><dd class="muted">${esc(v.created_at || "-")}</dd>
        <dt>输入指纹</dt><dd class="mono" style="font-size:11px;word-break:break-all">${esc(v.input_sha256 || "-")}</dd>
        <dt>说明</dt><dd>${esc(v.comment || "-")}</dd>
      </dl>
      <div class="muted" style="font-size:11.5px;margin-bottom:6px">实际送给模型的输入（原文）</div>
      <pre style="max-height:46vh;overflow:auto;white-space:pre-wrap;margin:0">${esc(v.input_text || "（无记录）")}</pre>
    </div>`);
}

// ---------------- Reports ----------------
async function renderReports(opts = {}) {
  const gen = ++renderGen;
  const [{ reports }, tpl] = await Promise.all([api("/api/reports"), api("/api/templates")]);
  if (staleRender(gen)) return;
  STATE.reports = reports;
  STATE.templates = tpl.templates || [];
  _tplAt = Date.now();
  const shelf = reports.filter((r) => !r.archived_at);
  const box = reports.filter((r) => r.archived_at);
  const listed = [...shelf, ...box];
  const selCount = STATE.reportSel.size;
  const listedIds = listed.map((r) => r.id);
  const allChecked = listedIds.length > 0 && listedIds.every((id) => STATE.reportSel.has(id));
  const outside = Math.max(0, selCount - listedIds.filter((id) => STATE.reportSel.has(id)).length);
  const rows = listed.map((r) => `
    <tr class="${r.archived_at ? "is-archived" : ""}" ${actAttr("openReport", [r.id])} style="cursor:pointer">
      <td style="width:30px"><input type="checkbox" data-rep-check="${esc(r.id)}" ${STATE.reportSel.has(r.id) ? "checked" : ""} ${actAttr("toggleReportSel", [r.id])}
            aria-label="选择这份报告" style="width:14px;height:14px;cursor:pointer;accent-color:#2f6bed"></td>
      <td><b style="font-weight:500">${esc(r.title)}</b></td>
      <td>v${r.version}</td><td class="mono muted">${(r.size / 1024).toFixed(1)} KB</td>
      <td class="muted mono">${hhmmss(r.created_at)}</td>
      <td>${r.archived_at
        ? `<span class="tag purple">已归档 ${hhmmss(r.archived_at)}</span>`
        : `<span class="tag mute">在架</span>`}</td>
      <td style="text-align:right"><button class="btn small" ${actAttr("archiveReport", [r.id, !r.archived_at])}>${r.archived_at ? "取回" : "归档"}</button></td>
    </tr>`).join("");
  const options = STATE.templates
    .map((t) => `<option value="${esc(t.id)}" ${t.id === tpl.default ? "selected" : ""}>${esc(t.name)}${t.custom ? "（自定义）" : ""}</option>`)
    .join("");
  const repHtml = `
    <div class="card" style="margin-bottom:14px">
      <div class="card-body" style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-end">
        <div class="field" style="margin:0;min-width:240px">
          <label>默认报告模板</label>
          <select id="set-tpl">${options}</select>
        </div>
        <button class="btn" ${actAttr("saveDefaultTemplate")}>设为默认</button>
        <div class="spacer"></div>
        <span class="muted" style="font-size:11.5px">
          内置 ${STATE.templates.filter((t) => !t.custom).length} 套，自定义模板放在 <code>templates/*.md</code>
        </span>
      </div>
    </div>
    <div class="card" style="margin-bottom:14px">
      <div class="card-body" style="display:flex;flex-direction:column;gap:10px">
        <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;flex:none">
            <input type="checkbox" id="repAllCheck" ${allChecked ? "checked" : ""} ${actAttr("toggleReportAll")}
                   aria-label="全选本页报告" style="width:14px;height:14px;cursor:pointer;accent-color:#2f6bed"> 全选本页
          </label>
          <button class="btn small" ${actAttr("selectAllReportGlobal")} title="选中全部报告（含列表外未显示的记录）">整体全选</button>
          <button class="btn small" id="repClearBtn" ${actAttr("clearReportSel")} ${selCount ? "" : "disabled"}>清空选择</button>
          <span class="muted" id="repSelCount" style="font-size:12px;flex:none">已选 ${selCount} 份</span>
          <span id="repSelHint" style="font-size:12px;color:#2f6bed;flex:none">${outside ? `含列表外 ${outside} 份` : ""}</span>
          <div class="spacer"></div>
          <span class="muted" style="font-size:12px">列表每页 100 份；整体全选覆盖全部报告。</span>
        </div>
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
          <button class="btn small" id="repArchiveBtn" ${actAttr("bulkArchiveReport", [true])} ${selCount ? "" : "disabled"}>全部归档</button>
          <button class="btn small" id="repRestoreBtn" ${actAttr("bulkArchiveReport", [false])} ${selCount ? "" : "disabled"}>全部取回</button>
          <button class="btn small danger" id="repDelBtn" ${actAttr("deleteReportSelected")} ${selCount ? "" : "disabled"}>删除选中${selCount ? ` (${selCount})` : ""}</button>
        </div>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><h3>报告归档</h3><span class="sub">在架 ${shelf.length} 份 · 归档箱 ${box.length} 份 · 归档只打标记，正文不删</span></div>
      <div class="table-wrap"><table>
        <thead><tr><th style="width:30px"></th><th>标题</th><th>版本</th><th>大小</th><th>生成时间</th><th>状态</th><th></th></tr></thead>
        <tbody>${rows || `<tr><td colspan="7" class="empty">还没有报告。跑完一个项目就会生成。</td></tr>`}</tbody>
      </table></div>
    </div>`;

  const viewEl = $("#view");
  if (opts.soft && viewEl.firstElementChild) {
    const tmp = document.createElement("div");
    tmp.innerHTML = repHtml;
    morphChildren(viewEl, tmp);
  } else {
    viewEl.innerHTML = repHtml;
  }
}

/* 报告中心多选（对齐记忆中心）----------------------------------------------
   勾选状态放 STATE.reportSel；勾选/全选只更新工具条，不重绘整页。
   整体全选通过 /api/reports/ids 拿全部 id（列表接口只有 100 条）。 */
function updateReportSelBar() {
  const n = STATE.reportSel.size;
  const ids = (STATE.reports || []).map((r) => r.id);
  const allChecked = ids.length > 0 && ids.every((id) => STATE.reportSel.has(id));
  const outside = Math.max(0, n - ids.filter((id) => STATE.reportSel.has(id)).length);
  const all = document.getElementById("repAllCheck");
  if (all) { all.checked = allChecked; all.indeterminate = n > 0 && !allChecked; }
  const cnt = document.getElementById("repSelCount");
  if (cnt) cnt.textContent = `已选 ${n} 份`;
  const hint = document.getElementById("repSelHint");
  if (hint) hint.textContent = outside ? `含列表外 ${outside} 份` : "";
  const btn = document.getElementById("repDelBtn");
  if (btn) { btn.disabled = n === 0; btn.textContent = n ? `删除选中 (${n})` : "删除选中"; }
  ["repClearBtn", "repArchiveBtn", "repRestoreBtn"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = n === 0;
  });
}

function syncReportChecks() {
  document.querySelectorAll("input[data-rep-check]").forEach((el) => {
    el.checked = STATE.reportSel.has(el.dataset.repCheck);
  });
}

function toggleReportSel(id) {
  if (!id) return;
  if (STATE.reportSel.has(id)) STATE.reportSel.delete(id);
  else STATE.reportSel.add(id);
  updateReportSelBar();
}

function toggleReportAll() {
  const ids = (STATE.reports || []).map((r) => r.id);
  const all = ids.length > 0 && ids.every((id) => STATE.reportSel.has(id));
  ids.forEach((id) => { if (all) STATE.reportSel.delete(id); else STATE.reportSel.add(id); });
  syncReportChecks();
  updateReportSelBar();
}

async function selectAllReportGlobal() {
  try {
    const { ids, total } = await api("/api/reports/ids");
    STATE.reportSel.clear();
    (ids || []).forEach((id) => STATE.reportSel.add(id));
    STATE.reportGlobal = true;
    syncReportChecks();
    updateReportSelBar();
    toast(`已整体全选 ${total} 份报告`);
  } catch (e) { toast(e.message, "err"); }
}

function clearReportSel() {
  STATE.reportSel.clear();
  STATE.reportGlobal = false;
  syncReportChecks();
  updateReportSelBar();
}

async function bulkArchiveReport(archived) {
  const ids = Array.from(STATE.reportSel);
  if (!ids.length) return;
  const word = archived ? "归档" : "取回";
  if (!window.confirm(`确认把选中的 ${ids.length} 份报告全部${word}？`)) return;
  try {
    const res = await api("/api/reports/bulk-archive", {
      method: "POST", body: { ids, archived: !!archived, by: "operator" },
    });
    const skipped = ids.length - (res.updated ?? 0);
    toast(`已${word} ${res.updated ?? 0} 份报告${skipped ? `（${skipped} 份已是该状态）` : ""}`);
    clearReportSel();
    await renderReports();
  } catch (e) { toast(e.message, "err"); }
}

async function deleteReportSelected() {
  const ids = Array.from(STATE.reportSel);
  if (!ids.length) return;
  if (!window.confirm(`确认删除选中的 ${ids.length} 份报告？正文会一并删除，且不可恢复。`)) return;
  try {
    const res = await api("/api/reports/bulk-delete", { method: "POST", body: { ids } });
    clearReportSel();
    toast(`已删除 ${res.deleted ?? ids.length} 份报告`);
    await renderReports();
  } catch (e) { toast(e.message, "err"); }
}

async function saveDefaultTemplate() {
  const value = $("#set-tpl").value;
  try {
    await api("/api/settings", { method: "PUT", body: { "report.default_template": value } });
    toast(`默认模板已切到「${$("#set-tpl").selectedOptions[0].textContent}」`);
  } catch (e) { toast(`切换失败：${e.message || e}`, "err"); }
}

// ---------------- Settings ----------------
// 零限制模式（agent.freedom=true，产品默认）下这三页全是死控件，别摆出来骗人：
//   · 访问策略 —— security.evaluate 开头直接放行，限速/黑名单/端口/时间窗/审批全不生效
//   · 权限     —— 那段「三层拦截」说明已不成立，整页纯静态只读文字
//   · 技能包   —— engine._context 不再注入 playbook，列表只是摆设
// 底层 API 与渲染函数都保留：设 agent.freedom=false，三个入口自动回来，功能没删。
// 2026-11-16：删掉「定时重扫」「外部接入」入口（用户明确不需要）。
// 后端接口保留，前端不再暴露，避免误点。
const SETTINGS_TABS_BASE = [
  ["roe", "交战规则"],
  ["control", "执行控制"],
  ["quota", "报告与成本"],
  // 2026-11-16：技能包从 LEGACY 提到 BASE。零限制模式下它不注入任务上下文，
  // 但用户需要能看见「本机有哪些方法论包」，所以给入口 + 顶部说明实际状态。
  ["skills", "技能包"],
  // 2026-11-18：MCP 网关的渲染函数在 app-ops.js 里写好了，
  // 但 tab 在早先重构中被删掉，界面根本打不开（孤儿代码）。
  // MCP 是运维能力，不是访问策略 —— 零限制模式下同样要能配。
  ["integrations", "MCP 与终端"],
];
// 「交战规则」刻意在 BASE 而不是 LEGACY：零限制模式下策略/审批/限速全被跳过，
// ROE 反而是唯一还在起作用的书面边界，这个入口不能跟着一起隐藏。
// skills 已提到 BASE（零限制模式下也要能看清单），不能在这里重复登记 ——
// 重复会让 renderSettings 的「隐藏 tab 兜底」把它又踢回 roe。
const SETTINGS_TABS_LEGACY = [
  ["policy", "访问策略"],
  ["auth", "权限"],
];

function freedomOn() {
  const raw = STATE.settings && STATE.settings["agent.freedom"];
  if (raw === undefined || raw === null || raw === "") return true; // 产品默认零限制
  return !["0", "false", "no", "off"].includes(String(raw).trim().toLowerCase());
}

async function switchSettings(tab) {
  // 设置页 tab 切换。函数名被 `buildActions()` 的对象简写引用，
  // 少一个定义会让整个 ACTIONS 表构造时抛 ReferenceError ——
  // 那会导致**所有** data-act 点击失效（不止设置页），是「全站点了没反应」的典型成因。
  STATE.settingsTab = tab;
  await renderSettings();
}

async function renderSettings() {
  const gen = ++renderGen;
  const data = await api("/api/settings");
  if (staleRender(gen)) return;
  STATE.settings = data.settings;
  const free = freedomOn();
  const tabs = free ? SETTINGS_TABS_BASE : [...SETTINGS_TABS_BASE, ...SETTINGS_TABS_LEGACY];
  $("#view").innerHTML = `
    <div class="tabs">
      ${tabs.map(([id, label]) =>
        `<button class="${STATE.settingsTab === id ? "active" : ""}" ${actAttr("switchSettings", [id])}>${label}</button>`).join("")}
    </div>
    ${free ? `<div class="muted" style="font-size:11.5px;margin:8px 2px 0">零限制模式：策略 / 权限 / 技能注入类设置当前不生效，已隐藏。设 <span class="mono">agent.freedom=false</span> 可恢复入口。</div>` : ""}
    <div id="settingsPane"><div class="empty">加载中…</div></div>`;
  const pane = $("#settingsPane");
  // 从 URL 参数或旧会话停在已隐藏的 Tab 时，别把死控件又渲染出来
  if (free && SETTINGS_TABS_LEGACY.some(([id]) => id === STATE.settingsTab)) {
    STATE.settingsTab = "roe";
  }
  if (STATE.settingsTab === "roe") await renderRoePane(pane);
  else if (STATE.settingsTab === "control") renderControlPane(pane);
  else if (STATE.settingsTab === "policy") await renderPolicyPane(pane);
  else if (STATE.settingsTab === "quota") await renderQuotaPane(pane);
  else if (STATE.settingsTab === "auth") renderAuthPane(pane);
  else if (STATE.settingsTab === "skills") await renderSkillsPane(pane);
  else if (STATE.settingsTab === "integrations") await renderIntegrationsPane(pane);
  else {
    // 「模型与调度」标签已随平台内置模型移除：规划由主 Agent 完成，无模型可配
    STATE.settingsTab = "roe";
    return renderSettings();
  }
}

// ---------------- 设置 → 交战规则（默认 ROE 模板） ----------------
// 模板原文、内置模板、占位符清单全部来自 GET /api/settings/roe；渲染只走后端
// POST /api/settings/roe/preview。前端不自己替换 {scope}，否则两处逻辑必然漂移。
const ROE_TPL = { builtin: "", placeholders: [], sample: [], customized: false };
const ROE_PH_DESC = {
  scope: "授权范围（目标列表）",
  targets: "授权范围，{scope} 的别名",
  name: "项目名",
  goal: "项目目标",
};

async function renderRoePane(pane) {
  const d = await api("/api/settings/roe");
  ROE_TPL.builtin = d.builtin || "";
  ROE_TPL.placeholders = d.placeholders || [];
  ROE_TPL.sample = d.sample_targets || [];
  ROE_TPL.customized = !!d.customized;
  pane.innerHTML = `
    <div class="roe-note${ROE_TPL.customized ? " custom" : ""}">
      <b>当前生效：${ROE_TPL.customized ? "自定义默认模板" : "内置模板"}</b>
      <span>这份模板只在<b>新建项目且没单独填 ROE</b> 时套用，不会改动已有项目。
      已有项目请在「项目 → 交战规则」里改，或点弹窗中的「套用默认模板」。</span>
    </div>
    <div class="card roe-card">
      <div class="card-head"><h3>默认交战规则模板</h3><span class="sub">roe.default_template</span></div>
      <div class="card-body">
        <div class="field">
          <label>模板正文（Markdown）</label>
          <textarea id="roe-tpl-text" class="policy-editor roe-tpl-editor" spellcheck="false"
                    placeholder="留空＝使用内置模板。例：&#10;## 交战规则&#10;- 授权范围：{scope}&#10;- 项目：{name}">${esc(d.template || "")}</textarea>
          <span class="hint">留空保存＝恢复内置模板；上限 20000 字符。ROE 是文本软约束，硬边界是 security.in_scope。</span>
        </div>
        <div class="roe-ph-row">
          <span class="roe-ph-title">可用占位符</span>
          ${ROE_TPL.placeholders.map((k) =>
            `<span class="roe-ph"><code>{${esc(k)}}</code> ${esc(ROE_PH_DESC[k] || "")}</span>`).join("")}
          <span class="roe-ph-note">未知占位符原样保留</span>
        </div>
        <div class="row" style="margin-top:12px">
          <button class="btn primary" ${actAttr("saveRoeTemplate")}>保存模板</button>
          <button class="btn" ${actAttr("previewRoeTemplate")}>预览渲染结果</button>
          <button class="btn ghost" ${actAttr("resetRoeTemplate")}>恢复内置模板</button>
        </div>
      </div>
    </div>
    <div class="card roe-card" style="margin-top:14px">
      <div class="card-head"><h3>渲染预览</h3><span class="sub">按示例项目渲染，不写库</span></div>
      <div class="card-body">
        <div class="form-row">
          <div class="field"><label>授权目标（逗号分隔）</label>
            <input id="roe-prev-targets" value="${esc(ROE_TPL.sample.join(", "))}" /></div>
          <div class="field"><label>项目名</label>
            <input id="roe-prev-name" value="示例项目" /></div>
          <div class="field"><label>项目目标</label>
            <input id="roe-prev-goal" value="示例：只读核对" /></div>
        </div>
        <div class="field" style="margin-top:10px"><label>渲染结果</label>
          <pre id="roe-prev-out" class="roe-preview-out">正在生成预览…</pre></div>
      </div>
    </div>
    <details class="card roe-builtin" style="margin-top:14px">
      <summary>查看内置模板原文</summary>
      <div class="card-body">
        <pre class="roe-preview-out">${esc(ROE_TPL.builtin)}</pre>
        <button class="btn small" style="margin-top:9px" ${actAttr("fillRoeTemplateFromBuiltin")}>以这份为起点编辑</button>
      </div>
    </details>`;
  await previewRoeTemplate(true);
}

async function previewRoeTemplate(silent = false) {
  const out = $("#roe-prev-out");
  if (!out) return;
  try {
    const r = await api("/api/settings/roe/preview", {
      method: "POST",
      body: {
        template: val("#roe-tpl-text"),
        targets: val("#roe-prev-targets"),
        name: val("#roe-prev-name"),
        goal: val("#roe-prev-goal"),
      },
    });
    out.textContent = r.roe || "（模板为空）";
    if (!silent) {
      toast(r.using_builtin ? "模板为空，预览用的是内置模板" : "预览已更新", "ok");
    }
  } catch (e) {
    out.textContent = `预览失败：${e.message}`;
    if (!silent) toast(`预览失败：${e.message}`, "err");
  }
}

async function saveRoeTemplate() {
  const text = val("#roe-tpl-text");
  try {
    await api("/api/settings", { method: "PUT", body: { "roe.default_template": text } });
    toast(text.trim()
      ? "默认 ROE 模板已保存，之后新建的项目会套用它"
      : "已清空：之后新建的项目使用内置模板", "ok");
    await renderSettings();
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

async function resetRoeTemplate() {
  if (!confirm("恢复内置模板会清空当前自定义模板（已有项目不受影响），确定吗？")) return;
  try {
    await api("/api/settings", { method: "PUT", body: { "roe.default_template": "" } });
    toast("已恢复内置模板", "ok");
    await renderSettings();
  } catch (e) {
    toast(`恢复失败：${e.message}`, "err");
  }
}

function fillRoeTemplateFromBuiltin() {
  const box = $("#roe-tpl-text");
  if (!box) return;
  box.value = ROE_TPL.builtin;
  toast("已填入内置模板，改完记得点「保存模板」", "warn");
  return previewRoeTemplate(true);
}

// 项目弹窗用：把「当前默认模板」按这个项目的 targets/name/goal 渲染后填进编辑框。
// 只填不存 —— 覆盖用户未保存的编辑必须经他确认，最后一步仍是点「保存规则」。
async function applyDefaultRoe(pid) {
  if (!confirm("这会用当前默认模板覆盖编辑框里的规则（还要点「保存规则」才写库），确定吗？")) return;
  const p = (STATE.projects || []).find((x) => x.id === pid) || STATE.project || {};
  try {
    const cfg = await api("/api/settings/roe");
    const r = await api("/api/settings/roe/preview", {
      method: "POST",
      body: {
        template: cfg.template || "",
        targets: p.targets || [],
        name: p.name || "",
        goal: p.goal || "",
      },
    });
    const box = $("#roe-text");
    if (!box) return;
    box.value = r.roe || "";
    toast(r.using_builtin
      ? "已填入内置默认模板，确认后点「保存规则」"
      : "已填入自定义默认模板，确认后点「保存规则」", "ok");
  } catch (e) {
    toast(`套用失败：${e.message}`, "err");
  }
}

/** 执行控制：方案确认 + 零限制模式（agent.freedom）。 */
function renderControlPane(pane) {
  const on = String((STATE.settings || {})["orchestrator.plan_confirm"] || "false")
    .toLowerCase() === "true";
  // 零限制默认开：以前只能在设置里改字符串，“关不掉也开不回”——
  // 想恢复完整策略得自己去 curl。现在给一个开关。
  const freedom = freedomOn();
  pane.innerHTML = `
    <div class="card">
      <div class="card-head"><h3>方案确认</h3><span class="sub">对下一次规划生效</span></div>
      <div class="card-body">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
          <input id="set-plan-confirm" type="checkbox" ${on ? "checked" : ""}
            ${actAttr("togglePlanConfirm")} />
          <span>规划完成后先等我确认，再开始执行</span>
        </label>
        <div class="muted" style="font-size:11.5px;margin-top:8px">
          开启后：规划落库 → 项目停在「方案待确认」→ 你翻完目标解析与覆盖表、点确认
          → 才派发给各终端。避免方向不对还把 19 个任务跑完。
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:14px;${freedom ? "border-color:#d97706" : ""}">
      <div class="card-head"><h3>零限制模式</h3>
        <span class="sub">${freedom ? "当前：开（平台不拦动作）" : "当前：关（完整安全策略）"}</span></div>
      <div class="card-body">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
          <input id="set-agent-freedom" type="checkbox" ${freedom ? "checked" : ""}
            ${actAttr("toggleAgentFreedom")} />
          <span>不限制执行者：跳过工具黑名单 / 范围校验 / 限速 / 审批 / 技能包注入</span>
        </label>
        <div class="muted" style="font-size:11.5px;margin-top:8px;line-height:1.7">
          <b>开启</b>（默认）：平台不拦截任何动作，授权边界改由任务里的 ROE 文本 + 审计承担；
          技能包 / 方法论 playbook 也不注入上下文。<br>
          <b>关闭</b>：恢复完整的两段式安全判定（范围校验、风险分级、逐项审批、限速），
          并把技能包按能力注入任务上下文。改完对后续派发生效，已在跑的任务不受影响。
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:14px">
      <div class="card-head"><h3>Webhook 接收状态</h3><span class="sub">外部系统（GitHub 等）推送入口</span></div>
      <div class="card-body" id="webhookStatusBox">
        <span class="muted" style="font-size:11.5px">正在读取…</span>
      </div>
    </div>`;
  // Webhook 状态不阻塞主面板渲染：接口不可用就只留一行说明。
  api("/api/webhook/status").then((w) => {
    const box = $("#webhookStatusBox");
    if (!box || !w) return;
    box.innerHTML = `<div class="row" style="gap:8px;flex-wrap:wrap">
      <span class="tag ${w.enabled ? "ok" : "mute"}">${w.enabled ? "已启用" : "未启用"}</span>
      <span class="tag ${w.externally_reachable ? "warn" : "mute"}">${w.externally_reachable ? "对外可达" : "仅本机"}</span>
      <span class="muted" style="font-size:11.5px">请求头 ${esc(w.header || "X-Webhook-Token")} · 密钥至少 ${w.min_secret_len || 0} 位</span>
    </div>
    ${w.hint ? `<div class="muted" style="font-size:11.5px;margin-top:8px;line-height:1.7">${esc(w.hint)}</div>` : ""}`;
  }).catch(() => {
    const box = $("#webhookStatusBox");
    if (box) box.innerHTML = `<span class="muted" style="font-size:11.5px">读取 Webhook 状态失败（后端可能未重启）</span>`;
  });
}

/** 切换零限制模式（agent.freedom）。 */
async function toggleAgentFreedom() {
  const el = $("#set-agent-freedom");
  if (!el) return;
  const next = el.checked ? "true" : "false";
  try {
    await api("/api/settings", { method: "PUT", body: { "agent.freedom": next } });
    if (STATE.settings) STATE.settings["agent.freedom"] = next;
    toast(next === "true"
      ? "已开启零限制模式：平台不再拦截动作"
      : "已关闭零限制模式：范围校验 / 审批 / 限速 / 技能包注入已恢复",
      next === "true" ? "warn" : "ok");
    await renderSettings();
  } catch (e) {
    el.checked = !el.checked;   // 写失败就把开关拨回去，别让界面撒谎
    toast(`切换失败：${e.message || e}`, "err");
  }
}

async function renderPolicyPane(pane) {
  const data = await api("/api/policy");
  STATE.policy = data.policy;
  const p = data.policy;
  const rt = data.runtime || {};
  pane.innerHTML = `
    <div class="split">
      <div class="card">
        <div class="card-head"><h3>常用开关</h3><span class="sub">改完即时生效，下一个调度周期起算</span></div>
        <div class="card-body">
          <div class="form-row">
            <div class="field"><label>主动动作速率（次/分钟/项目）</label>
              <input id="pol-rate" type="number" min="0" value="${esc(p.rate?.active_per_minute ?? 60)}" />
              <span class="hint">0 表示不限速；只对 active / destructive 动作计数</span>
            </div>
            <div class="field"><label>审批有效期（小时）</label>
              <input id="pol-valid" type="number" min="1" value="${esc(p.approval?.valid_hours ?? 24)}" />
              <span class="hint">过期后审批失效，任务重新回到待审批</span>
            </div>
          </div>
          <div class="form-row">
            <div class="field"><label>禁用端口（逗号分隔）</label>
              <input id="pol-ports" value="${esc((p.targets?.deny_ports || []).join(", "))}" />
              <span class="hint">命中即拒绝，不走审批</span>
            </div>
            <div class="field"><label>工具黑名单（逗号分隔）</label>
              <input id="pol-tools" value="${esc((p.tools?.deny || []).join(", "))}" />
              <span class="hint">按 capability 前缀匹配</span>
            </div>
          </div>
          <div class="form-row">
            <div class="field"><label>执行时间窗</label>
              <select id="pol-window">
                <option value="false" ${p.window?.enabled ? "" : "selected"}>不限时段</option>
                <option value="true" ${p.window?.enabled ? "selected" : ""}>仅在指定时段</option>
              </select>
            </div>
            <div class="field"><label>时段（起始 - 结束）</label>
              <div class="row" style="gap:6px">
                <input id="pol-start" value="${esc(p.window?.start || "00:00")}" placeholder="09:00" style="width:88px" />
                <span class="muted">→</span>
                <input id="pol-end" value="${esc(p.window?.end || "23:59")}" placeholder="18:00" style="width:88px" />
              </div>
              <span class="hint">支持跨天，例如 22:00 → 06:00</span>
            </div>
          </div>
          <div class="row">
            <button class="btn primary" ${actAttr("savePolicyQuick")}>保存常用开关</button>
            <button class="btn" ${actAttr("renderSettings")}>放弃修改</button>
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><h3>运行态</h3><span class="sub">实时</span></div>
        <div class="card-body">
          <dl class="kv">
            <dt>限速上限</dt><dd>${rt.limit_per_minute ?? 0} 次/分钟</dd>
            <dt>当前命中</dt><dd>${Object.keys(rt.active_last_minute || {}).length
              ? Object.entries(rt.active_last_minute).map(([k, v]) => `<span class="tag mute" style="margin:1px">${esc(k)} · ${v}</span>`).join("")
              : "<span class='muted'>无运行中项目</span>"}</dd>
            <dt>审批时效</dt><dd>${rt.approval_valid_hours ?? 24} 小时</dd>
            <dt>禁用网段</dt><dd class="mono">${esc((p.targets?.deny_cidr || []).join(", ") || "-")}</dd>
            <dt>白名单网段</dt><dd class="mono">${esc((p.targets?.allow_cidr || []).join(", ") || "未限制")}</dd>
          </dl>
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:14px">
      <div class="card-head"><h3>完整策略 JSON</h3><span class="sub">高级项（allow_cidr / deny_suffix / destructive_always）在这里改</span></div>
      <div class="card-body">
        <textarea class="policy-editor" id="pol-json" spellcheck="false">${esc(JSON.stringify(p, null, 2))}</textarea>
        <div class="row" style="margin-top:10px">
          <button class="btn primary" ${actAttr("savePolicyJson")}>保存 JSON</button>
          <span class="muted" style="font-size:11.5px">保存前会做 JSON 解析校验，格式错误不会写库</span>
        </div>
      </div>
    </div>`;
}

/** 新建自定义报告模板。占位符由后端在 render() 时替换，前端只负责存正文。 */
function newTemplateModal() {
  const tokens = ["project.name", "project.goal", "project.targets", "summary",
    "findings_table", "task_table", "evidence", "stats", "risk_level",
    "risk_score", "generated_at", "agent_list"];
  showModal(`
    <div class="modal-head">
      <h2>新建报告模板</h2>
      <button class="x-btn" ${actAttr("closeModal")} title="关闭">×</button>
    </div>
    <div class="modal-body">
      <div class="field" style="margin-bottom:16px">
        <label>模板 ID（文件名）</label>
        <input id="tpl-id" placeholder="my-report" />
        <span class="hint">小写字母 / 数字 / 下划线 / 连字符，存为 templates/&lt;id&gt;.md</span>
      </div>
      <div class="field" style="margin-bottom:16px">
        <label>说明</label>
        <input id="tpl-desc" placeholder="一句话说明这个模板适合什么场景" />
      </div>
      <div class="field" style="margin-bottom:0">
        <label>模板正文（Markdown）</label>
        <textarea id="tpl-body" rows="11" placeholder="# {{project.name}}&#10;&#10;目标：{{project.goal}}&#10;&#10;{{findings_table}}&#10;&#10;{{stats}}"></textarea>
      </div>
      <div class="tpl-tokens">
        <span>可用占位符</span>
        ${tokens.map((t) => `<code>{{${t}}}</code>`).join("")}
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("saveTemplate")}>保存模板</button>
    </div>`, "wide");
}

async function saveTemplate() {
  const id = ($("#tpl-id") || {}).value || "";
  const description = ($("#tpl-desc") || {}).value || "";
  const body = ($("#tpl-body") || {}).value || "";
  try {
    await api("/api/templates", { method: "POST", body: { id, description, body } });
    toast(`模板「${id}」已保存`, "ok");
    closeModal();
    _tplAt = 0;
    await renderSettings();
  } catch (e) { toast(e.message, "err"); }
}

async function deleteTemplate(id) {
  try {
    await api(`/api/templates/${encodeURIComponent(id)}`, { method: "DELETE" });
    toast(`模板「${id}」已删除`, "ok");
    _tplAt = 0;
    await renderSettings();
  } catch (e) { toast(e.message, "err"); }
}

/** 累计消耗的明细展开/收起：只切 DOM 属性，不重渲染整页。 */
function toggleQuotaDetail() {
  const box = $("#quotaDetail");
  if (!box) return;
  const willOpen = box.hasAttribute("hidden");
  if (willOpen) box.removeAttribute("hidden");
  else box.setAttribute("hidden", "");
  STATE.quotaOpen = willOpen;
  const btn = $("#quotaToggle");
  if (btn) btn.textContent = willOpen ? "收起明细" : "展开明细";
}

// 金额用 DeepSeek 官方价目表重算（/api/pricing），不是汇率换算。
const officialCNY = () => "¥" + Number((STATE.pricing || {}).cny || 0).toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const numFmt = (n) => Number(n || 0).toLocaleString("zh-CN");

async function renderQuotaPane(pane) {
  const [{ quota }, { settings }, official] = await Promise.all([
    api("/api/quota"), api("/api/settings"), api("/api/pricing"), ensureTemplates(),
  ]);
  STATE.quota = quota;
  STATE.pricing = official;
  const s = settings;
  // 明细默认收起：四个大数字是概览，逐用途明细点开再看
  const quotaOpen = STATE.quotaOpen === true;
  // 报告模板：内置四套（security / vuln / executive / evidence），自定义的存 templates/<id>.md
  const tplRows = (STATE.templates || []).map((t) => `
    <tr><td class="mono">${esc(t.id)}</td><td>${esc(t.name)}</td>
    <td class="muted">${esc(t.description || "")}</td>
    <td style="text-align:right">${t.custom
      ? `<button class="btn small" ${actAttr("deleteTemplate", [t.id])}>删除</button>`
      : `<span class="muted">内置</span>`}</td></tr>`).join("");
  const templatesBlock = `
    <div class="card" style="margin-top:14px">
      <div class="card-head">
        <h3>报告模板</h3>
        <span class="sub" style="display:flex;align-items:center;gap:10px">
          内置 ${(STATE.templates || []).filter((t) => !t.custom).length} 套 + 自定义
          <button class="btn small" ${actAttr("newTemplateModal")}>+ 新建模板</button>
        </span>
      </div>
      <div class="card-body">
        <div class="table-wrap"><table>
          <thead><tr><th style="width:118px">ID</th><th style="width:150px">名称</th><th>说明</th><th style="width:76px;text-align:right">操作</th></tr></thead>
          <tbody>${tplRows || `<tr><td colspan="4" class="empty">还没有模板</td></tr>`}</tbody>
        </table></div>
        <div class="muted" style="font-size:11.5px;margin-top:10px">
          自定义模板存为 templates/&lt;id&gt;.md，用 {{project.name}} 这类占位符；内置模板不可编辑。
        </div>
      </div>
    </div>`;
  const purposes = (quota.by_purpose || []).map((r) => `
    <tr><td>${esc(r.purpose)}</td><td class="mono">${r.calls}</td>
    <td class="mono">${numFmt(r.tokens)}</td><td class="mono">$${(r.usd || 0).toFixed(4)}</td></tr>`).join("");
  pane.innerHTML = `
    <div class="split">
      <div class="card">
        <div class="card-head"><h3>报告设置</h3><span class="sub">模板与用量统计</span></div>
        <div class="card-body">
          <div class="form-row">
            ${freedomOn() ? "" : `<div class="field"><label>单项目 token 预算</label>
              <input id="quota-budget" type="number" min="0" value="${esc(s["quota.project_token_budget"] ?? "0")}" />
              <span class="hint">0 = 不限制；耗尽后主 Agent 拒绝再规划，项目直接报错</span>
            </div>`}
            <div class="field"><label>默认报告模板</label>
              <select id="quota-tpl">
                ${STATE.templates.map((t) => `<option value="${esc(t.id)}" ${t.id === s["report.default_template"] ? "selected" : ""}>${esc(t.name)}</option>`).join("")
                  || `<option value="security">安全评估报告</option>`}
              </select>
            </div>
          </div>
          <div class="muted" style="font-size:11.5px;margin:10px 2px 0">
            默认模板决定新报告的章节结构；模板清单与新增见下方「报告模板」。
          </div>
          <div class="row" style="margin-top:auto">
            <button class="btn primary" ${actAttr("saveQuota")}>保存</button>
            <span class="muted" style="font-size:11.5px">用量只统计各终端实际上报的 token；未上报的任务不计入</span>
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-head">
          <h3>累计消耗</h3>
          <span class="sub" style="display:flex;align-items:center;gap:10px">
            全库统计
            <button class="btn small" id="quotaToggle" ${actAttr("toggleQuotaDetail")}>${quotaOpen ? "收起明细" : "展开明细"}</button>
          </span>
        </div>
        <div class="card-body">
          <div class="quota-stats" style="margin-bottom:12px">
            <div class="quota-stat">
              <div class="quota-label">消费金额</div>
              <div class="quota-value">${officialCNY()}<span class="quota-unit">CNY</span></div>
              <div class="quota-sub">${(STATE.pricing || {}).rows || 0} 条记录 · 官方价目表重算</div>
            </div>
            <div class="quota-stat">
              <div class="quota-label">API 请求次数</div>
              <div class="quota-value">${numFmt(quota.calls)}<span class="quota-unit">次</span></div>
              <div class="quota-sub">全库累计</div>
            </div>
            <div class="quota-stat">
              <div class="quota-label">Tokens</div>
              <div class="quota-value">${numFmt((quota.prompt_tokens || 0) + (quota.completion_tokens || 0))}</div>
              <div class="quota-sub">输入 ${numFmt(quota.prompt_tokens)} · 输出 ${numFmt(quota.completion_tokens)}</div>
            </div>
          </div>
          <div class="table-wrap" id="quotaDetail" ${quotaOpen ? "" : "hidden"}><table>
            <thead><tr><th>用途</th><th>次数</th><th>token</th><th>成本 (CLI报)</th></tr></thead>
            <tbody>${purposes || `<tr><td colspan="4" class="empty">还没有终端上报 token 用量</td></tr>`}</tbody>
          </table></div>
        </div>
      </div>
    </div>
    ${templatesBlock}`;
}

async function renderAuthPane(pane) {
  pane.innerHTML = `
    <div class="card">
      <div class="card-head"><h3>访问控制</h3><span class="sub">单机模式 · 已退役令牌门禁</span></div>
      <div class="card-body">
        <div class="form-row">
          <div class="field"><label>当前身份</label><input value="local · admin" readonly />
            <span class="hint">任何本机请求都以 admin 身份执行</span>
          </div>
          <div class="field"><label>令牌</label><input value="不需要" readonly />
            <span class="hint">不生成 Token，也不用在请求头或 SSE 查询串里带</span>
          </div>
        </div>
        <p class="muted" style="font-size:11.5px;line-height:1.8;margin:6px 0 0">
          真正拦事的是三层，跟令牌无关 ——
          <b>策略硬拒绝</b>（工具 / 网段 / 端口 / 时间窗）→
          <b>授权范围 + 风险分级 + 审批时效</b> →
          <b>审计留痕</b>（每个动作都能查到人和时间）。
        </p>
      </div>
    </div>`;
}

