/* app-analytics.js — 执行过程检索 + 工具用量统计（优化建议 #7 / #2）
 *
 * 独立文件：VIEWS / TITLES 被测试钉死在 app-boot.js / app-core.js，
 * 新视图函数放这里，只在两处表里加一行映射，不动被钉死的结构。
 */
"use strict";

STATE.TRACE_STATE = { q: "", agentId: "", projectId: "", loaded: false };
STATE.STATS_STATE = { projectId: "" };

/* ---------------- #7 Traces 搜索 / 过滤 ---------------- */
async function renderTraces() {
  const box = $("#view");
  if (!box) return;
  // 项目下拉复用 STATE.projects（loadOverview 已填）
  if (!(STATE.projects || []).length) {
    try { await loadProjects(); } catch (e) { /* 下面按空列表处理 */ }
  }
  const projects = STATE.projects || [];
  if (!projects.length) {
    box.innerHTML = `<div class="card"><div class="empty">还没有项目，先建一个再来检索执行记录。</div></div>`;
    return;
  }
  if (!STATE.TRACE_STATE.projectId || !projects.some((p) => p.id === STATE.TRACE_STATE.projectId)) {
    STATE.TRACE_STATE.projectId = projects[0].id;
  }
  STATE.projectId = STATE.TRACE_STATE.projectId;

  box.innerHTML = `
    <div class="card" style="margin-bottom:12px">
      <div class="card-head"><h3>执行检索</h3><span class="sub">输入关键词（如 401、phpinfo、某个工具名）找「哪次执行里出现过」——这是查证据；想看谁跟谁怎么协作，去「集合会话」</span></div>
      <div class="card-body">
        <div class="row" style="gap:8px;flex-wrap:wrap;align-items:end">
          <label class="field" style="flex:1;min-width:180px">项目
            <select id="trProject">${projects.map((p) => `<option value="${esc(p.id)}"${p.id === STATE.TRACE_STATE.projectId ? " selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
          </label>
          <label class="field" style="flex:2;min-width:220px">关键词（工具名 / 报错 / 响应片段）
            <input id="trQuery" value="${esc(STATE.TRACE_STATE.q)}" placeholder="例如：SQL 注入、Bash、401" />
          </label>
          <label class="field" style="flex:1;min-width:140px">Agent
            <input id="trAgent" value="${esc(STATE.TRACE_STATE.agentId)}" placeholder="Agent id（可选）" />
          </label>
          <button class="btn primary" id="trSearch" ${actAttr("searchTraces", [])}>搜索</button>
        </div>
        <div class="muted" style="font-size:11px;margin-top:8px">
          留空关键词则按时间倒序列出全部执行；搜索走全文检索（中文 2-gram），只查同一项目。
        </div>
      </div>
    </div>
    <div class="card"><div class="card-body" id="trResult">${window.UiKit ? UiKit.skeletonHtml(4, "list") : `<div class="empty">加载中…</div>`}</div></div>`;

  const sel = $("#trProject");
  if (sel) sel.addEventListener("change", (e) => {
    STATE.TRACE_STATE.projectId = e.target.value;
    STATE.TRACE_STATE.loaded = true;
    loadTracesIntoView();
  });
  // 回车直接搜：输入关键词后要去点按钮是多余的（两框都绑上）。
  ["#trQuery", "#trAgent"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); searchTraces(); }
    });
  });
  await loadTracesIntoView();
}

async function loadTracesIntoView() {
  const box = $("#trResult");
  if (!box) return;
  if (window.UiKit) UiKit.showSkeleton(box, 4, "list");
  try {
    const qs = new URLSearchParams({ project_id: STATE.TRACE_STATE.projectId, limit: "100" });
    if (STATE.TRACE_STATE.q) qs.set("q", STATE.TRACE_STATE.q);
    if (STATE.TRACE_STATE.agentId) qs.set("agent_id", STATE.TRACE_STATE.agentId);
    const data = await api(`/api/traces/list?${qs}`);
    const items = data.traces || [];
    if (!items.length) {
      box.innerHTML = window.UiKit
        ? UiKit.emptyStateHtml({ title: "没有匹配的执行", hint: STATE.TRACE_STATE.q ? "换个关键词试试" : "这个项目还没有执行记录" })
        : `<div class="empty">没有匹配的执行</div>`;
      return;
    }
    const searching = data.mode === "search";
    box.innerHTML = `<div class="muted" style="font-size:11px;margin-bottom:8px">
        ${searching ? `「${esc(data.query || "")}」命中 ${data.count} 条` : `共 ${data.count} 条执行`}</div>` +
      items.map((t) => `
        <div class="trace-item" style="padding:9px 0;border-bottom:0.5px solid var(--line)">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <span class="tag ${esc(t.status || "") === "Succeeded" ? "ok" : "mute"}">${esc(t.status || "-")}</span>
            <b style="font-size:12px">${esc(t.task_title || t.task_id || "-")}</b>
            <span class="muted" style="font-size:11px">${esc(t.agent_name || "-")}</span>
            <span class="muted" style="font-size:11px;margin-left:auto">${esc(hhmmss(t.started_at))}</span>
          </div>
          ${searching && t.snippet ? (typeof looksLikeListing === "function" && looksLikeListing(t.snippet)
            ? `<div class="muted trace-snippet trace-noise">命中在目录列表里，原始输出已隐藏（点「查看完整过程」可看原文）</div>`
            : `<div class="muted trace-snippet" title="${esc(t.snippet)}">命中：${esc(cleanBrokenText(t.snippet))}</div>`) : ""}
          <div class="muted" style="font-size:11px;margin-top:3px">
            ${t.latency_ms != null ? `耗时 ${esc(dur(t.latency_ms))} · ` : ""}
            <span ${actAttr("viewTrace", [t.execution_id])} style="cursor:pointer;color:var(--run)">查看完整过程</span>
          </div>
        </div>`).join("");
  } catch (e) {
    box.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

// 执行详情：必须走 /api/traces/{id}，不能复用 viewJson（那个只认 project/tasks/dag，
// 传执行 ID 会请求 /undefined 得到 404 "not found"）。
// 执行详情弹窗的局部状态：逐步游标 + 对比执行。关闭弹窗时清空。
// 合并自原「执行回放」：把逐步翻 + 并排对比塞进这里，不再单开一个视图。
STATE.TRACE_VIEW = { eid: "", cur: 0, compareEid: "", compareCur: 0, data: null, compareData: null, compareMode: false };

function traceStepHtml(t, cursor) {
  const steps = Array.isArray(t.steps) ? t.steps : [];
  if (!steps.length) {
    return `<div class="muted" style="font-size:12px;margin-bottom:8px">这条执行没有结构化步骤记录，以下为最终产出：</div>
      <pre class="policy-editor" style="min-height:280px;white-space:pre-wrap;max-height:56vh;overflow:auto">${esc(t.output || "(无产出)")}</pre>`;
  }
  return steps.slice(0, cursor + 1).map((s, i) => `
    <div class="replay-step" style="border:0.5px solid var(--line);border-left:3px solid var(--run);border-radius:6px;padding:8px 10px;margin-bottom:6px;background:var(--surface)">
      <div style="display:flex;gap:8px;align-items:center">
        <span class="tag mute" style="font-size:10px"${s.i != null ? ` title="原始事件序号 #${s.i}"` : ""}>第 ${i + 1} 步</span>
        <b style="font-size:12px">${esc(s.t || "step")}</b>
        ${s.name ? `<span class="muted" style="font-size:11px">${esc(s.name)}</span>` : ""}
      </div>
      ${s.input || s.text ? stepBodyHtml(s.input || s.text, { maxLines: 10 }) : ""}
    </div>`).join("") + (cursor >= steps.length - 1
      ? `<div class="muted" style="font-size:11px;padding:6px">已到末步 · 状态 ${esc(t.status || "-")}</div>` : "");
}

function paintTraceModal() {
  const t = STATE.TRACE_VIEW.data;
  const body = $("#traceModalBody");
  if (!t || !body) return;
  const steps = Array.isArray(t.steps) ? t.steps : [];
  const cmp = STATE.TRACE_VIEW.compareData;
  const mode = STATE.TRACE_VIEW.compareMode;
  body.innerHTML = `
    <div class="muted" style="font-size:11px;margin-bottom:10px">
      ${esc(t.agent_name || "-")} · ${esc(t.status || "-")} · ${esc(t.started_at || "")}
    </div>
    ${t.error ? `<div style="color:var(--err);font-size:12px;margin-bottom:8px">${esc(t.error)}</div>` : ""}
    <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
      <button class="btn" ${actAttr("traceStep", [-1])}>← 上一步</button>
      <span class="muted" style="font-size:11px">${steps.length ? Math.min(STATE.TRACE_VIEW.cur + 1, steps.length) + " / " + steps.length : "无步骤"}</span>
      <button class="btn" ${actAttr("traceStep", [1])}>下一步 →</button>
      <button class="btn ghost" ${actAttr("traceCompareToggle", [])}>${mode ? "取消对比" : "对比另一条执行"}</button>
    </div>
    ${mode ? `
      <div class="row" style="gap:8px;align-items:center;margin-bottom:10px">
        <label class="field" style="flex:1;min-width:180px">对比执行 ID
          <input id="traceCmpInput" value="${esc(STATE.TRACE_VIEW.compareEid)}" placeholder="填另一条执行 ID" />
        </label>
        <button class="btn primary" ${actAttr("traceCompareLoad", [])}>加载</button>
      </div>
      <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px">
        <div><div class="muted" style="font-size:11px;margin-bottom:6px">A · ${esc(STATE.TRACE_VIEW.eid)}</div>${traceStepHtml(t, STATE.TRACE_VIEW.cur)}</div>
        <div><div class="muted" style="font-size:11px;margin-bottom:6px">B · ${esc(STATE.TRACE_VIEW.compareEid || "未加载")}</div>
          ${cmp ? `${traceStepHtml(cmp, STATE.TRACE_VIEW.compareCur)}
            <div style="display:flex;gap:6px;margin-top:6px">
              <button class="btn" ${actAttr("traceCompareStep", [-1])}>B ←</button>
              <button class="btn" ${actAttr("traceCompareStep", [1])}>B →</button>
            </div>` : `<div class="muted" style="font-size:11px">填 ID 并加载后并排显示</div>`}
        </div>
      </div>` : traceStepHtml(t, STATE.TRACE_VIEW.cur)}`;
}

async function viewTrace(eid) {
  try {
    Object.assign(STATE.TRACE_VIEW, { eid, cur: 0, compareEid: "", compareCur: 0, data: null, compareData: null, compareMode: false });
    const t = await api(`/api/traces/${encodeURIComponent(eid)}`);
    STATE.TRACE_VIEW.data = t;
    showModal(`<div class="modal-head"><h2>执行详情 · ${esc(t.task_title || eid)}</h2>
        <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
      <div class="modal-body" id="traceModalBody"></div>
      <div class="modal-foot"><button class="btn" ${actAttr("closeModal")}>关闭</button></div>`, "wide");
    paintTraceModal();
  } catch (e) {
    toast(`读取执行失败：${e.message}`, "err");
  }
}

function traceStep(delta) {
  const n = (STATE.TRACE_VIEW.data?.steps || []).length;
  STATE.TRACE_VIEW.cur = Math.max(0, Math.min(n - 1, STATE.TRACE_VIEW.cur + delta));
  paintTraceModal();
}

function traceCompareToggle() {
  STATE.TRACE_VIEW.compareMode = !STATE.TRACE_VIEW.compareMode;
  if (!STATE.TRACE_VIEW.compareMode) {
    STATE.TRACE_VIEW.compareData = null;
    STATE.TRACE_VIEW.compareEid = "";
    STATE.TRACE_VIEW.compareCur = 0;
  }
  paintTraceModal();
}

async function traceCompareLoad() {
  const eid = ($("#traceCmpInput")?.value || "").trim();
  if (!eid) { toast("填一条执行 ID", "warn"); return; }
  try {
    STATE.TRACE_VIEW.compareData = await api(`/api/traces/${encodeURIComponent(eid)}`);
    STATE.TRACE_VIEW.compareEid = eid;
    STATE.TRACE_VIEW.compareCur = 0;
    paintTraceModal();
  } catch (e) {
    toast(`对比执行读取失败：${e.message}`, "err");
  }
}

function traceCompareStep(delta) {
  const n = (STATE.TRACE_VIEW.compareData?.steps || []).length;
  STATE.TRACE_VIEW.compareCur = Math.max(0, Math.min(n - 1, STATE.TRACE_VIEW.compareCur + delta));
  paintTraceModal();
}

function searchTraces() {
  STATE.TRACE_STATE.q = ($("#trQuery")?.value || "").trim();
  STATE.TRACE_STATE.agentId = ($("#trAgent")?.value || "").trim();
  loadTracesIntoView();
}

/* ---------------- #2 工具用量统计 ---------------- */
async function renderToolStats() {
  const box = $("#view");
  if (!box) return;
  if (!(STATE.projects || []).length) {
    try { await loadProjects(); } catch (e) { /* ignore */ }
  }
  const projects = STATE.projects || [];
  box.innerHTML = `
    <div class="card" style="margin-bottom:12px">
      <div class="card-head"><h3>工具用量统计</h3><span class="sub">从执行记录聚合，找出高频与高故障工具</span></div>
      <div class="card-body">
        <label class="field" style="max-width:280px">统计范围
          <select id="stProject">
            <option value="">全部项目</option>
            ${projects.map((p) => `<option value="${esc(p.id)}"${p.id === STATE.STATS_STATE.projectId ? " selected" : ""}>${esc(p.name)}</option>`).join("")}
          </select>
        </label>
      </div>
    </div>
    <div class="card"><div class="card-body" id="stResult">${window.UiKit ? UiKit.skeletonHtml(4, "list") : `<div class="empty">加载中…</div>`}</div></div>`;
  const sel = $("#stProject");
  if (sel) sel.addEventListener("change", (e) => { STATE.STATS_STATE.projectId = e.target.value; loadToolStatsIntoView(); });
  await loadToolStatsIntoView();
}

async function loadToolStatsIntoView() {
  const box = $("#stResult");
  if (!box) return;
  if (window.UiKit) UiKit.showSkeleton(box, 4, "list");
  try {
    const qs = STATE.STATS_STATE.projectId ? `?project_id=${encodeURIComponent(STATE.STATS_STATE.projectId)}` : "";
    if (!qs) box.dataset.trafficQs = "?limit=25";
    else box.dataset.trafficQs = `${qs}&limit=25`;
    // 三个接口并行取，但任何一个挂了都不应该把整页弄成「读取失败」：
    // 质量/流量是附加信息，工具统计才是主体。
    const [data, quality, traffic] = await Promise.all([
      api(`/api/stats/tools${qs}`),
      api(`/api/metrics/quality${qs}`).catch(() => null),
      api(`/api/traffic${box.dataset.trafficQs}`).catch(() => null),
    ]);
    const tools = data.tools || [];
    const extras = qualityCardHtml(quality) + trafficCardHtml(traffic);
    if (!tools.length) {
      box.innerHTML = (window.UiKit
        ? UiKit.emptyStateHtml({ title: "还没有工具调用记录", hint: "跑几个任务后再来看" })
        : `<div class="empty">还没有工具调用记录</div>`) + extras;
      return;
    }
    const max = tools[0].calls || 1;
    box.innerHTML = `
      <div class="muted" style="font-size:11px;margin-bottom:10px">
        共 ${data.total_calls} 次调用 · ${data.tool_kinds} 种工具
      </div>
      ${tools.map((t) => `
        <div class="trace-item" style="margin-bottom:12px">
          <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px">
            <b>${esc(t.name)}</b>
            <span class="muted">${t.calls} 次 · ${t.executions} 次执行 · ${t.agents} 个 Agent</span>
          </div>
          <div style="height:8px;background:var(--surface);border-radius:4px;overflow:hidden;border:0.5px solid var(--line)">
            <div style="height:100%;width:${Math.round(t.calls / max * 100)}%;background:var(--run)"></div>
          </div>
          <div class="muted" style="font-size:11px;margin-top:3px">
            ${t.fail_rate == null ? "成功率：无数据（步骤未记录成败）" : `失败率 ${(t.fail_rate * 100).toFixed(1)}%（${t.fail_samples} 次有信号）`}
            · 平均耗时：无数据（步骤无单步时间戳）
          </div>
        </div>`).join("")}
      <div class="muted" style="font-size:11px;margin-top:12px;border-top:0.5px solid var(--line);padding-top:8px">
        字段可信度：调用次数来自执行步骤，可靠；成功率仅 codex exit_code 可得，其余为「无数据」；
        平均耗时因步骤无单步时间戳暂不提供 —— 宁可留空，不编造数字。
      </div>
      ${extras}`;
  } catch (e) {
    box.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

/* ---- 质量基线（/api/metrics/quality）---- */
function qualityCardHtml(q) {
  if (!q) return "";
  const ex = q.executions || {};
  const cost = q.cost || {};
  const ev = q.evidence || {};
  const pct = (v) => `${Math.round(Number(v || 0) * 1000) / 10}%`;
  const routing = (q.routing || []).slice(0, 6);
  return `<div class="card" style="margin-top:14px">
    <div class="card-head"><h3>质量基线</h3>
      <span class="sub">${q.scope === "all" ? "全局" : "本项目"} · 只读聚合</span></div>
    <div class="card-body">
      <div class="grid cols-4" style="gap:10px">
        <div><div class="muted" style="font-size:11px">执行成功</div>
          <b>${pct(ex.success_rate)}</b><div class="muted" style="font-size:11px">${ex.succeeded || 0}/${ex.total || 0} 次</div></div>
        <div><div class="muted" style="font-size:11px">首次通过</div>
          <b>${pct(ex.first_pass_rate)}</b><div class="muted" style="font-size:11px">attempt=1 即成功</div></div>
        <div><div class="muted" style="font-size:11px">Token / 成本</div>
          <b>${Number(cost.total_tokens || 0).toLocaleString()}</b>
          <div class="muted" style="font-size:11px">$${cost.usd || 0}</div></div>
        <div><div class="muted" style="font-size:11px">证据覆盖</div>
          <b>${pct(ev.steps_rate)}</b>
          <div class="muted" style="font-size:11px">流量留痕 ${pct(ev.traffic_rate)}</div></div>
      </div>
      ${routing.length ? `<div class="table-wrap" style="margin-top:10px">
        <table><thead><tr><th>Agent</th><th>执行</th><th>成功</th><th>历史成功率</th></tr></thead>
        <tbody>${routing.map((r) => `<tr>
          <td class="mono">${esc(r.agent_id || "-")}</td>
          <td>${r.executions || 0}</td><td>${r.succeeded || 0}</td>
          <td>${pct(r.success_rate)}${r.historic_success_rate != null ? `（历史 ${pct(r.historic_success_rate)}）` : ""}</td>
        </tr>`).join("")}</tbody></table></div>` : ""}
      <div class="muted" style="font-size:11px;margin-top:8px">
        截断率 ${pct((q.context || {}).truncated_rate)} · 丢弃字符 ${Number((q.context || {}).dropped_chars || 0).toLocaleString()}
      </div>
    </div>
  </div>`;
}

/* ---- 近期流量留痕（/api/traffic）---- */
function trafficCardHtml(t) {
  if (!t) return "";
  const items = t.traffic || [];
  const stats = t.stats || {};
  return `<div class="card" style="margin-top:14px">
    <div class="card-head"><h3>近期流量留痕</h3>
      <span class="sub">最近 ${items.length} 条 · 共 ${stats.total != null ? stats.total : t.count || 0} 条</span></div>
    <div class="card-body">
      ${items.length ? `<div class="table-wrap" style="max-height:320px;overflow:auto">
        <table><thead><tr><th>时间</th><th>方法</th><th>状态</th><th>耗时</th><th>目标</th></tr></thead>
        <tbody>${items.map((x) => `<tr>
          <td class="muted mono">${esc(hhmmss(x.ts || x.created_at || ""))}</td>
          <td class="mono">${esc(x.method || "-")}</td>
          <td>${x.status ? `<span class="tag ${Number(x.status) < 400 ? "ok" : "err"}">${esc(x.status)}</span>` : `<span class="tag mute">—</span>`}</td>
          <td class="muted">${x.latency_ms != null ? esc(dur(x.latency_ms)) : "-"}</td>
          <td class="mono trunc" style="max-width:360px" title="${esc(x.url || "")}">${esc(x.url || "-")}</td>
        </tr>`).join("")}</tbody></table></div>`
      : `<div class="empty">还没有流量记录。原生工具与 MCP 代调都会留痕。</div>`}
    </div>
  </div>`;
}

/* ---------------- #8 汇总报告导出 ---------------- */
async function exportProject(pid) {
  try {
    toast("正在汇总发现、裁决与攻击图…", "ok");
    const data = await api(`/api/projects/${encodeURIComponent(pid)}/export`);
    const blob = new Blob([data.markdown], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = data.filename || "汇总报告.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(a.href);
    const s = data.summary || {};
    toast(`已导出：${s.findings || 0} 条发现 · ${s.verdicts || 0} 条裁决`, "ok");
  } catch (e) {
    toast(`导出失败：${e.message}`, "err");
  }
}

/* ---------------- #3 任务模板市场 ---------------- */
STATE.TEMPLATES_CACHE = null;
STATE.TEMPLATES_AT = 0;
const TEMPLATES_TTL_MS = 60000; // 60s：他人改了模板最多 1 分钟内可见（评审：永不过期）

async function renderTemplates() {
  const box = $("#view");
  if (!box) return;
  box.innerHTML = `<div class="card"><div class="card-body">${window.UiKit ? UiKit.skeletonHtml(6, "card") : `<div class="empty">加载中…</div>`}</div></div>`;
  try {
    if (!STATE.TEMPLATES_CACHE || Date.now() - STATE.TEMPLATES_AT > TEMPLATES_TTL_MS) {
      const data = await api("/api/task-templates");
      STATE.TEMPLATES_CACHE = data.templates || [];
      STATE.TEMPLATES_AT = Date.now();
    }
    if (!STATE.TEMPLATES_CACHE.length) {
      box.innerHTML = window.UiKit ? UiKit.emptyStateHtml({ title: "暂无预设模板" }) : `<div class="empty">暂无预设模板</div>`;
      return;
    }
    box.innerHTML = `
      <div class="card" style="margin-bottom:12px">
        <div class="card-head"><h3>任务模板市场</h3><span class="sub">选模板 → 打开新建项目弹窗并预填；内置模板只读，点「改」会复制成自己的模板再编辑</span></div>
        <div class="card-body">
          <div class="row" style="gap:8px;align-items:end;flex-wrap:wrap">
            <label class="field" style="flex:1;min-width:220px">授权目标（必填，多个用逗号分隔）
              <input id="tplTargets" placeholder="例如：example.com, 10.0.0.1/24" />
            </label>
            <button class="btn primary" ${actAttr("editTemplate", [""])}>+ 新建模板</button>
          </div>
        </div>
      </div>
      <div class="card"><div class="card-body" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px">
        ${STATE.TEMPLATES_CACHE.map((t) => `
          <div class="tpl-card">
            <div class="tpl-head">
              <b>${esc(t.name)}</b>
              <span class="tag ${t.custom ? "purple" : "mute"}">${t.custom ? "自定义" : esc(t.category)}</span>
            </div>
            <div class="tpl-desc muted">${esc(t.description)}</div>
            <div class="tpl-tags">
              ${(t.tags || []).map((tag) => `<span class="tag mute">${esc(tag)}</span>`).join("")}
            </div>
            <div class="tpl-actions">
              <button class="btn primary" ${actAttr("openNewProjectWithTemplate", [t.id])}>用这个模板新建</button>
              <div class="tpl-sub-actions">
                <button class="btn small ghost" ${actAttr("editTemplate", [t.id])}>${t.custom ? "改" : "自定义模板"}</button>
                ${t.custom ? `<button class="btn small ghost" ${actAttr("deleteTaskTemplate", [t.id])}>删除</button>` : ""}
              </div>
            </div>
          </div>`).join("")}
      </div></div>`;
  } catch (e) {
    box.innerHTML = `<div class="empty">读取模板失败：${esc(e.message)}</div>`;
  }
}

/* ---------------- 模板自定义：编辑 / 复制 / 删除 ---------------- */
// tid 为空 = 新建；内置模板走 clone 副本再编辑（不覆盖代码里的原件）。
async function editTemplate(tid) {
  let t = null;
  if (tid) {
    try {
      const d = await api(`/api/task-templates/${encodeURIComponent(tid)}`);
      t = d.template;
    } catch (e) { toast(`读取模板失败：${e.message}`, "err"); return; }
    if (!t.custom) {
      // 内置只读：复制成自己的副本再编辑
      try {
        const c = await api(`/api/task-templates/${encodeURIComponent(tid)}/clone`, { method: "POST" });
        const d = await api(`/api/task-templates/${encodeURIComponent(c.id)}`);
        t = d.template;
        STATE.TEMPLATES_CACHE = null;   // 强制刷新列表，副本才会出现
      } catch (e) { toast(`复制模板失败：${e.message}`, "err"); return; }
    }
  }
  t = t || { name: "", category: "自定义", description: "", goal: "", roe: "", tags: [] };
  showModal(`
    <div class="modal-head"><h2>${tid ? "编辑模板" : "新建模板"}</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body np-form">
      <div class="field"><label>模板名称</label><input id="tplEdit-name" value="${esc(t.name)}" /></div>
      <div class="field"><label>分类</label><input id="tplEdit-category" value="${esc(t.category || "自定义")}" /></div>
      <div class="field"><label>说明（卡片上显示的一句话）</label><input id="tplEdit-description" value="${esc(t.description || "")}" /></div>
      <div class="field"><label>目标描述 goal（用 {targets} 代表授权目标）</label>
        <textarea id="tplEdit-goal" style="min-height:150px">${esc(t.goal || "")}</textarea></div>
      <div class="field"><label>交战规则 ROE</label>
        <textarea id="tplEdit-roe" style="min-height:100px">${esc(t.roe || "")}</textarea></div>
      <div class="field"><label>标签（逗号分隔）</label><input id="tplEdit-tags" value="${esc((t.tags || []).join(", "))}" /></div>
      <div class="muted" style="font-size:11px">{targets} 会在套用时替换成你填的授权目标；留空则原样使用。</div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("saveTaskTemplate", [t.id || ""])}>保存模板</button>
    </div>`, "keep-open");
}

async function saveTaskTemplate(tid) {
  const val = (id) => (document.getElementById(`tplEdit-${id}`)?.value || "").trim();
  const body = {
    name: val("name"), category: val("category"), description: val("description"),
    goal: val("goal"), roe: val("roe"),
    tags: val("tags").split(/[,，]/).map((x) => x.trim()).filter(Boolean),
  };
  try {
    const res = await api("/api/task-templates", { method: "POST", body: tid ? { ...body, id: tid } : body });
    closeModal();
    STATE.TEMPLATES_CACHE = null;
    toast(`模板已保存：${body.name}`, "ok");
    await renderTemplates();
  } catch (e) { toast(`保存失败：${e.message}`, "err"); }
}

async function deleteTaskTemplate(tid) {
  if (!confirm("确定删除这个自定义模板？内置模板不受影响。")) return;
  try {
    await api(`/api/task-templates/${encodeURIComponent(tid)}/delete`, { method: "POST" });
    STATE.TEMPLATES_CACHE = null;
    toast("模板已删除", "ok");
    await renderTemplates();
  } catch (e) { toast(`删除失败：${e.message}`, "err"); }
}

/* ---------------- #9 Bridge 健康检查仪表板 ---------------- */
STATE.BRIDGE_RETRY = { count: 0, timer: null };

async function renderBridgeHealth() {
  const box = $("#view");
  if (!box) return;
  box.innerHTML = `<div class="card"><div class="card-body">${window.UiKit ? UiKit.skeletonHtml(4, "card") : `<div class="empty">加载中…</div>`}</div></div>`;
  await loadBridgeHealthIntoView();
}

async function loadBridgeHealthIntoView(fromRetry = false) {
  if (fromRetry && STATE.route !== "bridges") return null;
  const box = $("#view");
  if (!box) return null;
  try {
    const data = await api("/api/bridges/health");
    const bridges = data.bridges || [];
    const offline = bridges.filter((b) => b.status !== "online");
    box.innerHTML = `
      <div class="card" style="margin-bottom:12px">
        <div class="card-head"><h3>Bridge 健康检查</h3>
          <span class="sub">${data.online}/${data.total} 在线 · ${data.offline} 离线</span></div>
        <div class="card-body">
          <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
            <button class="btn" ${actAttr("refreshBridgeHealth", [])}>刷新</button>
            ${offline.length ? `<button class="btn danger" ${actAttr("catalogRestart", [])} title="全停全起，有在飞任务会先确认">重启全部桥</button>` : ""}
            <span class="muted" style="font-size:11px">心跳新鲜度=距上次心跳秒数；非网络 RTT（协议不含往返时间戳）。</span>
          </div>
        </div>
      </div>
      <div class="card"><div class="card-body">
        ${bridges.length ? bridges.map((b) => `
          <div class="trace-item" style="padding:12px 0;border-bottom:0.5px solid var(--line)">
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <span class="tag ${b.status === "online" ? "ok" : "err"}">${esc(b.status)}</span>
              <b style="font-size:12px">${esc(b.name)}</b>
              <span class="muted" style="font-size:11px">${esc(b.kind)}</span>
              <span class="muted" style="font-size:11px;margin-left:auto">
                ${b.heartbeat_age_s == null ? "无心跳" : `心跳 ${b.heartbeat_age_s}s 前`}</span>
            </div>
            <div class="muted" style="font-size:11px;margin-top:5px;line-height:1.7">
              在飞 ${b.inflight} · 调用 ${b.calls} 次 · 成功率 ${b.success_rate == null ? "无数据" : (b.success_rate * 100).toFixed(1) + "%"}
              ${b.endpoint ? `<br />端点：${esc(b.endpoint)}` : ""}
              ${b.last_error ? `<br /><span style="color:var(--err)">最近错误（${esc(hhmmss(b.last_error.at))}）：${esc(b.last_error.message)}</span>` : ""}
            </div>
          </div>`).join("") : window.UiKit ? UiKit.emptyStateHtml({ title: "还没有 Bridge", hint: "到 Agent 池接入终端" }) : `<div class="empty">还没有 Bridge</div>`}
      </div></div>`;
    // 有离线 bridge 时启动退避轮询：只重新检查状态、不擅自重启
    // （catalog.restart_bridges 是全停全起，有在飞任务会丢回报）。
    // fromRetry=true 表示这次就是退避轮询触发的，不再递归安排下一轮 ——
    // 续轮由 scheduleBridgeRetry 的回调统一负责，否则计数翻倍、接口打两遍。
    if (data.offline > 0 && !fromRetry) scheduleBridgeRetry();
    return data;
  } catch (e) {
    box.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
    return null;
  }
}

function refreshBridgeHealth() { loadBridgeHealthIntoView(); }

// 离线 bridge 的退避重连：只在用户点「重启全部桥」后按指数退避轮询状态，
// 不擅自重启（catalog.restart_bridges 是全停全起，有在飞任务会丢回报）。
function scheduleBridgeRetry(maxAttempts = 5) {
  if (STATE.BRIDGE_RETRY.timer) clearTimeout(STATE.BRIDGE_RETRY.timer);
  const delay = Math.min(30000, 1000 * Math.pow(2, STATE.BRIDGE_RETRY.count));
  STATE.BRIDGE_RETRY.count++;
  if (STATE.BRIDGE_RETRY.count > maxAttempts) { STATE.BRIDGE_RETRY.count = 0; return; }
  STATE.BRIDGE_RETRY.timer = setTimeout(async () => {
    if (STATE.route !== "bridges") { STATE.BRIDGE_RETRY.count = 0; return; }
    // 一次加载同时完成「拉数据 + 渲染」，用返回的 data 判断续轮，
    // 全程只打一次接口、计数只加一次。
    const d = await loadBridgeHealthIntoView(true);
    if (d && d.offline > 0 && STATE.route === "bridges") scheduleBridgeRetry(maxAttempts);
    else STATE.BRIDGE_RETRY.count = 0;
  }, delay);
}

/* ---------------- Agent 集合会话 ----------------
 * 把主 Agent 分配 / 子 Agent 收到 / 子 Agent 返回三类执行数据重组成对话气泡。
 * 视觉上像群聊，骨子里是执行日志的对话化视图（平台里 agent 之间不发消息）。
 */
STATE.CONV_STATE = { projectId: "", data: null, filter: "all" };

async function renderConversation() {
  const box = $("#view");
  if (!box) return;
  if (!(STATE.projects || []).length) {
    try { await loadProjects(); } catch (e) { /* 下面按空列表处理 */ }
  }
  const projects = STATE.projects || [];
  if (!projects.length) {
    box.innerHTML = window.UiKit
      ? UiKit.emptyStateHtml({ title: "还没有项目", hint: "建一个项目跑起来，就能看到 agent 们的对话" })
      : `<div class="empty">还没有项目</div>`;
    return;
  }
  if (!STATE.CONV_STATE.projectId || !projects.some((p) => p.id === STATE.CONV_STATE.projectId)) {
    STATE.CONV_STATE.projectId = STATE.projectId || projects[0].id;
  }
  STATE.projectId = STATE.CONV_STATE.projectId;

  box.innerHTML = `
    <div class="card" style="margin-bottom:12px">
      <div class="card-head"><h3>Agent 集合会话</h3>
        <span class="sub">读协作过程：主 Agent 分工 → 子 Agent 收到 → 返回，一条时间线看完整对话（按关键词查证据去「执行检索」）</span></div>
      <div class="card-body">
        <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
          <label class="field" style="flex:1;min-width:200px">项目
            <select id="convProject">${projects.map((p) => `<option value="${esc(p.id)}"${p.id === STATE.CONV_STATE.projectId ? " selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
          </label>
          <label class="field" style="min-width:150px">只看
            <select id="convFilter">
              <option value="all"${STATE.CONV_STATE.filter === "all" ? " selected" : ""}>全部消息</option>
              <option value="dispatch"${STATE.CONV_STATE.filter === "dispatch" ? " selected" : ""}>只看下发</option>
              <option value="assign"${STATE.CONV_STATE.filter === "assign" ? " selected" : ""}>只看分工</option>
              <option value="inbox"${STATE.CONV_STATE.filter === "inbox" ? " selected" : ""}>只看收到</option>
              <option value="reply"${STATE.CONV_STATE.filter === "reply" ? " selected" : ""}>只看返回</option>
            </select>
          </label>
          <button class="btn" ${actAttr("refreshConversation", [])}>刷新</button>
        </div>
        <div class="muted" style="font-size:11px;margin-top:8px">
          返回内容是各 Agent 的完整产出正文（之前事件流只显示一句话摘要，正文被吞了）。
        </div>
      </div>
    </div>
    <div class="card" style="margin-bottom:12px" id="convThinkCard" hidden>
      <div class="card-head">
        <h3>主 Agent 思考</h3><span class="sub" id="thinkMeta"></span>
        <div class="spacer"></div>
        <span class="tag" id="convThinkMode">实时</span>
      </div>
      <div class="card-body" style="padding-top:0">
        <div class="think-box" id="thinkBox"><pre id="thinkText"></pre><div class="empty" id="thinkIdle">等待主 Agent 开口…</div></div>
      </div>
    </div>
    <div class="card"><div class="card-body" id="convStream">${window.UiKit ? UiKit.skeletonHtml(6, "list") : `<div class="empty">加载中…</div>`}</div></div>
    <details class="conv-raw" id="convRaw">
      <summary>原始事件流（未重组，调试用）</summary>
      <div class="timeline" id="convRawBody"><div class="empty">加载中…</div></div>
    </details>`;

  const sel = $("#convProject");
  if (sel) sel.addEventListener("change", (e) => {
    STATE.CONV_STATE.projectId = e.target.value;
    STATE.CONV_STATE.data = null;
    loadConversationIntoView();
  });
  const flt = $("#convFilter");
  if (flt) flt.addEventListener("change", (e) => {
    STATE.CONV_STATE.filter = e.target.value;
    paintConversation();
  });
  loadConvEvents();
  await loadConversationIntoView();
}

/* 原始事件流 + 思考流：原来在「协作会话」页，合并进这里。
 * 思考流靠 SSE（app-boot 的 paintThinking 按 #thinkBox/#thinkText 找元素），
 * 但进入页面时要先把历史里最后一段 thinking 补上，否则是空的。 */
async function loadConvEvents() {
  const box = $("#convRawBody");
  const thinkCard = $("#convThinkCard");
  if (!box) return;
  let events = [];
  try {
    const q = STATE.CONV_STATE.projectId ? `&project_id=${encodeURIComponent(STATE.CONV_STATE.projectId)}` : "";
    const d = await api(`/api/events?limit=200${q}`);
    events = d.events || [];
  } catch (e) {
    box.innerHTML = `<div class="empty">原始事件读取失败：${esc(e.message)}</div>`;
    return;
  }
  const lastThink = events.filter((e) => e.type === "master.thinking").pop();
  if (lastThink && !STATE.thinking) {
    STATE.thinking = String((lastThink.payload || {}).text || "");
    const start = events.filter((e) => e.type === "master.thinking_start").pop();
    STATE.thinkMode = (start && start.payload && start.payload.mode) || "heuristic";
  }
  if (thinkCard) {
    thinkCard.hidden = !STATE.thinking;
    const modeEl = $("#convThinkMode");
    if (modeEl) modeEl.textContent = STATE.thinkMode === "llm" ? "模型流式" : "启发式决策";
    paintThinking();
  }
  const NOISE = ["system.ready", "stream.open", "master.thinking", "master.thinking_start", "master.thinking_done"];
  const items = events.slice().reverse().filter((e) => NOISE.indexOf(e.type) < 0).slice(0, 80);
  box.innerHTML = items.length
    ? items.map((e) => {
      const dot = e.level === "error" ? "err" : e.level === "warn" ? "warn"
        : (String(e.type).includes("completed") || String(e.type).includes("finished")) ? "ok" : "";
      return `<div class="tl-item"><span class="tl-dot ${dot}"></span>
        <div class="tl-body"><div class="ttl">${esc(cleanBrokenText(e.message))}</div>
        <div class="sub">${hhmmss(e.ts)} · ${esc(e.actor || "system")} · ${esc(e.type)}</div></div></div>`;
    }).join("")
    : `<div class="empty">暂无事件</div>`;
}

async function loadConversationIntoView() {
  const box = $("#convStream");
  if (!box) return;
  if (window.UiKit) UiKit.showSkeleton(box, 6, "list");
  try {
    STATE.CONV_STATE.data = await api(`/api/projects/${encodeURIComponent(STATE.CONV_STATE.projectId)}/conversation`);
    paintConversation();
  } catch (e) {
    // api() 已把裸 "not found" 翻译成「接口不存在+请重启服务」，直接显示即可。
    box.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

/* 单条消息 = 一条对话气泡：头像在左、正文在右，纵向连续排列。
 * 不用左右分栏（1 条分工对 N 条回执会失衡留白），也不用折叠卡片
 * （那是查文档的形态，不是看对话）。 */
function convBubble(m) {
  const isDispatch = m.kind === "dispatch";
  const isMaster = m.kind === "assign";
  // 三档身份：平台下发（RabbitAgents）→ 主 Agent 分工 → 子 Agent 收支
  const color = isDispatch ? "#8a5cff"
    : isMaster ? "#4a5cf5"
    : `hsl(${hueOf(m.actor || "?")} 52% 46%)`;
  // 主 Agent 是某个具体 agent 在担任：写成「主 Agent（DeepSeek Harness）」，
  // 头像也用这个 agent 自己的 logo —— 只写「主 Agent」等于没说清是谁在下发任务。
  const masterName = isMaster
    ? (m.master_name || (STATE.CONV_STATE.data && STATE.CONV_STATE.data.master_agent_name) || "")
    : "";
  const label = isDispatch ? "RabbitAgents"
    : isMaster ? (masterName ? `主 Agent（${masterName}）` : "主 Agent")
    : (m.actor || "Agent");
  const iconKey = isDispatch ? "RabbitAgents"
    : isMaster ? (masterName || "Rabbit Master")
    : (m.actor || "");
  const body = cleanBrokenText(m.body || "");
  const bodyHtml = body.length > 600 && window.UiKit
    ? UiKit.expandableHtml(body, { limit: 600, label: "展开全文" })
    : `<div class="conv-text">${esc(body)}</div>`;
  const failed = m.status === "failed" || m.level === "error";
  const kindTag = { dispatch: "下发", assign: "分工", inbox: "收到", reply: "返回", note: "事件" }[m.kind] || m.kind;
  const tagCls = isDispatch ? "purple" : isMaster ? "run" : (m.kind === "reply" ? "ok" : "mute");

  const icon = typeof assistIconFor === "function" ? (assistIconFor(iconKey) || "") : "";
  const avatar = icon
    ? `<img class="conv-avatar-img" src="${icon}" alt="" draggable="false" />`
    : `<span class="conv-avatar-txt" style="background:${color}">${esc(String(masterName || m.actor || label).slice(0, 1))}</span>`;
  // 主 Agent 的头像挂一枚「主」角标，一眼区分"下发任务的人"和"接活的人"
  const crown = isMaster ? `<i class="conv-crown" title="主 Agent（下发任务）">主</i>` : "";

  const bits = [];
  if (m.task_title) bits.push(`<span class="conv-task">${esc(m.task_title)}</span>`);
  if (m.meta && m.meta.latency_ms != null) bits.push(`耗时 ${esc(dur(m.meta.latency_ms))}`);
  if (m.meta && m.meta.match_reason) bits.push(`理由：${esc(m.meta.match_reason)}`);
  if (m.meta && m.meta.recovered) bits.push("补录");
  if (m.kind === "inbox" && m.meta && m.meta.prompt_source === "bridge_prompt_sent") {
    bits.push(`<span class="tag ok">完整 prompt</span>`);
  } else if (m.kind === "inbox") {
    bits.push(`<span class="tag mute">结构化契约</span>`);
  }
  const tail = m.execution_id
    ? `<span ${actAttr("viewTrace", [m.execution_id])} class="conv-link">看详情</span>` : "";

  return `<div class="conv-msg${failed ? " is-failed" : ""}${isMaster ? " is-master" : ""}${isDispatch ? " is-dispatch" : ""}">
    <div class="conv-avatar-slot"><span class="conv-avatar-wrap">${avatar}${crown}</span></div>
    <div class="conv-msg-main">
      <div class="conv-msg-head">
        <b class="conv-who" style="color:${color}">${esc(label)}</b>
        <span class="tag ${tagCls}">${kindTag}</span>
        <span class="muted conv-time">${m.at ? esc(hhmmss(m.at)) : ""}</span>
        ${failed ? `<span class="tag err">失败</span>` : ""}
      </div>
      <div class="conv-bubble" style="--bubble-accent:${color}">
        <div class="conv-bubble-text">${bodyHtml}${tail}</div>
        ${bits.length ? `<div class="conv-bubble-meta">${bits.join(" · ")}</div>` : ""}
      </div>
    </div>
  </div>`;
}

function paintConversation() {
  const box = $("#convStream");
  if (!box || !STATE.CONV_STATE.data) return;
  const all = STATE.CONV_STATE.data.messages || [];
  const f = STATE.CONV_STATE.filter;
  const shown = f === "all" ? all : all.filter((m) => m.kind === f);
  const c = STATE.CONV_STATE.data.counts || {};
  if (!shown.length) {
    box.innerHTML = window.UiKit
      ? UiKit.emptyStateHtml({ title: "暂无对话", hint: "这个项目还没有产生分配/领取/返回记录" })
      : `<div class="empty">暂无对话</div>`;
    return;
  }
  const label = { assign: "分工", inbox: "收到", reply: "返回", note: "事件" }[f] || f;
  box.innerHTML = `
    <div class="conv-summary">
      <span>共 ${all.length} 条 · 下发 ${c.dispatch || 0} · 分工 ${c.assign || 0} · 收到 ${c.inbox || 0} · 返回 ${c.reply || 0}
      ${f !== "all" ? `（当前只看「${label}」）` : ""}</span>
    </div>
    <div class="conv-stream-list">${shown.map(convBubble).join("")}</div>
    <div class="conv-note">${esc(STATE.CONV_STATE.data.note || "")}</div>`;
}

function refreshConversation() { return loadConversationIntoView(); }

window.AnalyticsViews = {
  renderTraces, renderToolStats, renderTemplates, renderBridgeHealth,
  renderConversation, refreshConversation,
  searchTraces, viewTrace, traceStep, traceCompareToggle, traceCompareLoad, traceCompareStep,
  exportProject, refreshBridgeHealth, scheduleBridgeRetry,
  editTemplate, saveTaskTemplate, deleteTaskTemplate,
  TRACE_STATE: STATE.TRACE_STATE, STATS_STATE: STATE.STATS_STATE, TRACE_VIEW: STATE.TRACE_VIEW,
};
