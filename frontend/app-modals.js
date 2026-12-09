/* app-modals.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
function progressHtml(task) {
  const reason = task.blocked_reason || "";
  const edges = task.edges || [];
  // 血缘边（非 depends_on）才单独列：它们回答「为什么会有这一步」
  const lineage = edges.filter((e) => e.relation && e.relation !== "depends_on");
  if (!reason && !lineage.length) return "";
  const rows = [];
  if (reason) {
    rows.push(`<dt>阻塞原因</dt><dd style="color:var(--warn)">${esc(reason)}</dd>`);
  }
  if (lineage.length) {
    const label = { derived_from: "派生自", yields: "产出喂给", proves: "证明" };
    rows.push(`<dt>血缘</dt><dd>${lineage.map((e) => {
      const rel = label[e.relation] || e.relation;
      return `<span class="tag purple">${esc(rel)}</span> ${esc(e.depends_on)}`;
    }).join("　")}</dd>`);
  }
  return `<div class="card" style="margin-bottom:14px"><div class="card-head"><h3>推进状态</h3></div>
    <div class="card-body"><dl class="kv" style="margin:0">${rows.join("")}</dl></div></div>`;
}

/**
 * 单任务协作图：从 STATE.dag 取当前任务的上游/下游/归属终端，画一张局部流程图。
 * 每个任务打开都有自己的图 —— 紫色是主 Agent 的分派，绿色是任务间的上下游。
 */
function flowHtml(task) {
  const dag = STATE.dag;
  if (!dag || !Array.isArray(dag.nodes)) return "";
  const nodes = dag.nodes;
  const edges = dag.edges || [];
  const me = nodes.find((n) => n.id === task.id);
  if (!me) return "";

  // 上下游（task_edges: from=上游, to=下游）
  const ups = [...new Set(edges.filter((e) => e.to === task.id).map((e) => e.from))]
    .map((id) => nodes.find((n) => n.id === id)).filter(Boolean);
  const downs = [...new Set(edges.filter((e) => e.from === task.id).map((e) => e.to))]
    .map((id) => nodes.find((n) => n.id === id)).filter(Boolean);

  const tint = (st) => st === "Completed" ? "#EAF3DE" : (st === "Failed" || st === "Cancelled")
    ? "#FCEBEB" : "#E6F1FB";
  const ink = (st) => st === "Completed" ? "#27500A" : (st === "Failed" || st === "Cancelled")
    ? "#791F1F" : "#0C447C";
  const box = (n, w = 132) => `
    <g>
      <rect x="${n._x}" y="${n._y}" width="${w}" height="42" rx="7" fill="${tint(n.status)}"
        stroke="${ink(n.status)}" stroke-width="0.6"/>
      <text x="${n._x + w / 2}" y="${n._y + 16}" text-anchor="middle" font-size="11.5" font-weight="500"
        fill="${ink(n.status)}" dominant-baseline="central">${esc(String(n.title || "").slice(0, 12))}</text>
      <text x="${n._x + w / 2}" y="${n._y + 31}" text-anchor="middle" font-size="10.5"
        fill="${ink(n.status)}" dominant-baseline="central">${esc(n.agent || "-")} · ${esc(n.status || "-")}</text>
    </g>`;

  const W = 600, H = 196;
  const myX = W / 2;
  // 当前任务居中；上游在左、下游在右，最多各 3 个，纵向排开
  me._x = myX - 74; me._y = 80;
  ups.slice(0, 3).forEach((n, i) => { n._x = 24; n._y = 24 + i * 54; });
  downs.slice(0, 3).forEach((n, i) => { n._x = W - 140; n._y = 24 + i * 54; });

  const line = (x1, y1, x2, y2) =>
    `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#888780" stroke-width="1.4"
       marker-end="url(#flowArrow)"/>`;
  const connectors = [
    ...ups.slice(0, 3).map((n) => line(n._x + 132, n._y + 21, myX - 74, 101)),
    ...downs.slice(0, 3).map((n) => line(myX + 74, 101, n._x, n._y + 21)),
  ].join("");

  const svg = `
    <svg viewBox="0 0 ${W} ${H}" width="100%" role="img" style="max-height:210px">
      <title>任务协作关系图</title>
      <desc>${esc(me.title)} 的归属终端、上游与下游任务</desc>
      <defs><marker id="flowArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
        markerHeight="6" orient="auto-start-reverse"><path d="M2 1L8 5L2 9" fill="none"
        stroke="#888780" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></marker></defs>
      <text x="24" y="18" font-size="11.5" font-weight="500" fill="var(--text-2)">上游 · 前置任务</text>
      <text x="${W / 2}" y="18" text-anchor="middle" font-size="11.5" font-weight="500" fill="#534AB7">当前任务 · ${esc(me.agent || "未指派")}</text>
      <text x="${W - 140}" y="18" font-size="11.5" font-weight="500" fill="var(--text-2)">下游 · 后续任务</text>
      ${connectors}
      ${ups.slice(0, 3).map((n) => box(n)).join("")}
      ${box(me, 148)}
      ${downs.slice(0, 3).map((n) => box(n)).join("")}
      ${!ups.length ? `<text x="90" y="101" text-anchor="middle" font-size="11" fill="var(--muted)">无上游</text>` : ""}
      ${!downs.length ? `<text x="${W - 78}" y="101" text-anchor="middle" font-size="11" fill="var(--muted)">无下游</text>` : ""}
      <text x="24" y="${H - 8}" font-size="10.5" fill="var(--muted)">紫=主 Agent 分派 · 绿=完成 · 红=失败</text>
    </svg>`;
  return `<div class="card" style="margin-bottom:14px"><div class="card-head"><h3>协作关系图</h3>
    <span class="sub">${ups.length} 上游 · ${downs.length} 下游</span></div>
    <div class="card-body">${svg}</div></div>`;
}

function workflowHtml(task) {
  const execs = task.executions || [];
  if (!execs.length) return "";
  // 最后一次默认展开：多数人点开任务就是想知道「刚才那趟怎么走的」。
  const lastIdx = execs.length - 1;
  const blocks = execs.map((e, i) => {
    const steps = e.steps || [];
    const head = `<summary>
        <span class="tag mute">第 ${i + 1} 次</span>
        <span>${esc(agentName(e.agent_id))}</span>
        ${tag(e.status === "Succeeded" ? "Completed" : e.status === "Running" ? "Running" : "Failed")}
        <span class="mono muted">${dur(e.latency_ms)}</span>
        <span class="muted" style="margin-left:auto;font-size:10.5px">
          ${steps.length ? `${steps.length} 步` : "无过程事件"}
        </span>
      </summary>`;
    let body;
    if (steps.length) {
      body = `<div class="wf">${steps.map(wfStepHtml).join("")}</div>`;
      if (e.error) {
        body += `<div class="wf-step" style="color:var(--err);padding-left:20px">${esc(e.error)}</div>`;
      }
    } else {
      // 空态要说清原因，别让人以为是坏了：
      // 目前只有 claude 走 stream-json（能出步骤），dsh 的 PATH 版没有 --json。
      body = `<div class="wf-empty">
        该终端没有上报过程事件。目前只有 Claude Code（stream-json）会提供逐步骤轨迹；
        dsh 的 PATH 版本不支持 <code>--json</code>，只能给最终结果。
        ${e.error ? `<br>失败原因：${esc(e.error)}` : ""}
      </div>`;
    }
    return `<details class="wf-exec"${i === lastIdx ? " open" : ""}>${head}
      <div class="wf-exec-body">${body}</div></details>`;
  }).join("");
  return `<div class="card" style="margin-bottom:14px">
      <div class="card-head"><h3>Agent 工作流</h3>
        <span class="sub">${execs.length} 次执行 · 点开看每步的中间状态与输出</span></div>
      <div class="card-body" style="padding:8px 10px">${blocks}</div>
    </div>`;
}

async function openTask(tid, opts = {}) {
  const { task } = await api(`/api/tasks/${tid}`);
  // 子分支只在需要时才有意义，但提前拉一次不贵（单任务一个查询），
  // 拉失败也不能把整个任务弹窗带崩 —— 编排区块降级成"没有子分支"。
  let branch = { children: [], child_gate: "continue" };
  try {
    branch = await api(`/api/tasks/${tid}/children`);
  } catch (e) { /* 老后端或任务刚被删：编排区块不显示即可 */ }
  const execs = (task.executions || []).map((e) => {
    // 每次尝试各自的用量：任务总计是它们的和，看这一列才知道重试花了多少。
    // meta.usage_logged 才是「报过没有」的依据 —— tokens_total 为 0 也可能是
    // 一次真的只用了几十个 token 的短任务。
    const logged = !!(e.meta && e.meta.usage_logged);
    const u = (e.meta && e.meta.usage) || {};
    const cell = logged
      ? `<td class="mono" title="输入 ${fmtTok(u.prompt)} · 输出 ${fmtTok(u.completion)}${Number(u.cache) ? ` · 缓存 ${fmtTok(u.cache)}` : ""}${u.cost_usd ? ` · $${Number(u.cost_usd).toFixed(4)}` : ""}">${fmtTok(e.tokens_total)}</td>`
      : `<td class="mono muted" title="这次执行没有上报用量">—</td>`;
    return `
    <tr><td class="mono muted">${hhmmss(e.started_at)}</td><td>${esc(agentName(e.agent_id))}</td>
    <td>${tag(e.status === "Succeeded" ? "Completed" : e.status === "Running" ? "Running" : "Failed")}</td>
    <td class="mono">${dur(e.latency_ms)}</td>${cell}<td class="trunc muted">${esc(e.error || (e.output || "").slice(0, 90))}</td></tr>`;
  }).join("");  const laneTag = task.lane
    ? `<span class="tag" style="background:linear-gradient(135deg,#5b6cff,#8a5cff);color:#fff">第 ${task.lane} 路 · ${esc(task.lane_label || "")}</span>`
    : "";
  const contract = [];
  if (task.objective) contract.push(`<dt>目标</dt><dd>${esc(task.objective)}</dd>`);
  if (task.deliverable) contract.push(`<dt>交付物</dt><dd>${esc(task.deliverable)}</dd>`);
  if (task.acceptance) contract.push(`<dt>验收标准</dt><dd>${esc(task.acceptance)}</dd>`);
  if (Array.isArray(task.constraints) && task.constraints.length) {
    contract.push(`<dt>执行约束</dt><dd><ul style="margin:0;padding-left:18px">${task.constraints.map((c) => `<li>${esc(c)}</li>`).join("")}</ul></dd>`);
  }
  const taskPl = task.payload || {};
  const matchReason = String(taskPl.match_reason || taskPl.assign_reason || task.match_reason || "");
  showModal(`
    <div class="modal-head"><h2>${esc(task.title)}</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="row" style="margin-bottom:10px">${tag(task.status)}<span class="tag ${task.risk === "active" ? "warn" : "mute"}">${esc(task.risk)}</span>${laneTag}</div>
      <dl class="kv" style="margin-bottom:14px">
        <dt>任务描述</dt><dd>${esc(task.description || "-")}</dd>
        <dt>任务说明</dt><dd>${esc(task.capability || "-")}</dd>
        ${contract.join("")}
        ${matchReason ? `<dt>匹配依据</dt><dd>${esc(matchReason)}</dd>` : ""}
        <dt>执行 Agent</dt><dd>${esc(agentName(task.agent_id))}</dd>
        <dt>尝试次数</dt><dd>${task.attempts}</dd>
        <dt>Token 消耗</dt><dd class="mono" title="${esc(tokTitle(task))}">${task.tokens_known
          ? `${fmtTok(task.tokens_total)}<span class="muted">（输入 ${fmtTok(task.tokens_prompt)} · 输出 ${fmtTok(task.tokens_completion)}${Number(task.tokens_cache) > 0 ? ` · 缓存 ${fmtTok(task.tokens_cache)}` : ""}）</span>`
          : `<span class="muted">未上报</span>`}</dd>
        <dt>目标地址</dt><dd class="mono">${esc(task.payload?.target || "-")}</dd>
        ${task.error ? `<dt>错误</dt><dd style="color:var(--err)">${esc(task.error)}</dd>` : ""}
      </dl>
      ${task.output ? `<div class="card" style="margin-bottom:14px"><div class="card-head"><h3>输出</h3></div><div class="card-body">${stepBodyHtml(task.output, { maxLines: 30 })}</div></div>` : ""}
      ${progressHtml(task)}
      ${flowHtml(task)}
      ${workflowHtml(task)}
      ${orchHtml(task, branch)}
      <div class="card"><div class="card-head"><h3>执行记录</h3><span class="sub">${(task.executions || []).length} 次${task.tokens_known ? ` · 合计 ${fmtTok(task.tokens_total)} token` : ""}</span></div>
        <div class="table-wrap"><table><thead><tr><th>开始</th><th>Agent</th><th>状态</th><th>耗时</th><th>Token</th><th>结果</th></tr></thead>
        <tbody>${execs || `<tr><td colspan="6" class="empty">尚未执行</td></tr>`}</tbody></table></div>
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("retryTask", [task.id])}>重新排队</button>
      <button class="btn primary" ${actAttr("closeModal")}>关闭</button>
    </div>`);
  // 记下「现在打开的是哪个任务、渲染时的状态指纹」：SSE 刷新时用它判断
  // 要不要就地重画弹窗。不记的话弹窗是快照 —— 任务从「已分配」变「执行中」
  // 再变「已完成」，用户盯着弹窗只能看到最初那一帧。
  STATE.openTask = { id: tid, sig: taskSig(task) };
  if (opts.keepScroll != null) {
    const body = $(".modal-body");
    if (body) body.scrollTop = opts.keepScroll;
  }
}

/** 任务弹窗的状态指纹：只关心「会改变弹窗内容」的字段。 */
function taskSig(task) {
  return [
    task.status, task.agent_id, task.attempts,
    String(task.output || "").length, String(task.error || "").length,
    (task.executions || []).length,
    // 用量是任务落定之后才写进去的：不纳入指纹的话，弹窗开着时
    // 任务刚好完成，「Token 消耗」会一直停在「未上报」直到重新点开。
    task.tokens_total, task.tokens_reported,
  ].join("|");
}

/** 任务弹窗还开着的话，状态变了就地重画（保留滚动位置）。
 *
 *  为什么会需要：弹窗是快照，SSE 只驱动背后的看板。任务派出去、开始执行、
 *  交回结果，用户都在盯着这个弹窗看，看到的却一直是打开那一刻的样子。
 *  只在指纹变化时重画 —— 每次 SSE 都重建会把滚动位置和按钮焦点全抖没。
 */
async function refreshOpenTask() {
  const cur = STATE.openTask;
  if (!cur) return;
  if ($("#modalWrap").hidden) { STATE.openTask = null; return; }
  let task;
  try {
    ({ task } = await api(`/api/tasks/${cur.id}`));
  } catch (e) {
    return;
  }
  if (!task || taskSig(task) === cur.sig) return;
  const body = $(".modal-body");
  const top = body ? body.scrollTop : 0;
  await openTask(cur.id, { keepScroll: top });
}

async function retryTask(tid) {
  try {
    await api(`/api/tasks/${tid}/retry`, { method: "POST", body: {} });
    toast("已重新排队");
    closeModal();
    // 用户动作必须即时：紧跟 SSE 的 refresh(true) 之后调用，慢刷新会把它顶掉
    refresh(true);
  } catch (e) {
    toast(e.message || "重试失败", "err");
  }
}

/** 全部失败任务一键重排。
 *
 *  自动重发（后端 engine._auto_requeue）有独立预算，用完之后必须有人拍板 ——
 *  它停下来是因为「再发也一样」，而那个判断只在当时成立。用户把桥重新起来、
 *  网络修好之后，应该一条命令让整批活继续，而不是逐个点开 10 个弹窗。
 */
async function retryFailed(pid) {
  try {
    const r = await api(`/api/projects/${pid}/retry-failed`, { method: "POST", body: {} });
    toast(r.requeued ? `已重新排队 ${r.requeued} 个任务` : "没有可重排的失败任务");
    refresh(true);
  } catch (e) {
    toast(e.message, "err");
  }
}

async function openReport(rid) {
  // 任务画布也能直接点开报告；模板列表不先拉一次的话下拉是空的
  const [{ report }] = await Promise.all([api(`/api/reports/${rid}`), ensureTemplates()]);
  // 预选当前这份报告用的模板：没有 template 字段的老报告按标题猜一次，
  // 否则下拉总是停在第一项，重出时很容易把「漏洞报告」按「完整版」重做。
  const curTpl = report.template
    || (/漏洞报告/.test(report.title || "") ? "vuln" : "security");
  const options = STATE.templates
    .map((t) => `<option value="${esc(t.id)}"${t.id === curTpl ? " selected" : ""}>${esc(t.name)}</option>`)
    .join("");
  showModal(`
    <div class="modal-head"><h2>${esc(report.title)}</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line)">
        <select id="regen-tpl" style="max-width:200px">${options}</select>
        <button class="btn" ${actAttr("regenerateReport", [rid])}>按此模板重出</button>
        <span class="muted" style="font-size:11px">重出会新增一个版本，不覆盖当前这份</span>
        ${report.archived_at ? `<span class="tag purple">已归档 · ${hhmmss(report.archived_at)}</span>` : ""}
      </div>
      ${mdToHtml(report.body)}
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("archiveFromModal", [rid, !report.archived_at])}>${report.archived_at ? "从归档箱取回" : "放入归档箱"}</button>
      <button class="btn" ${actAttr("downloadReport", [rid])}>下载 Markdown</button>
      <button class="btn primary" ${actAttr("closeModal")}>关闭</button>
    </div>`, "wide");
}

async function regenerateReport(rid) {
  const template = $("#regen-tpl").value;
  try {
    const { report } = await api(`/api/reports/${rid}/regenerate`, { method: "POST", body: { template } });
    toast(`已生成 ${report.title}`);
    closeModal();
    if (STATE.route === "reports") await renderReports();
    else await refresh(true);
    openReport(report.id);
  } catch (e) {
    toast(e.message, "err");
  }
}

async function downloadReport(rid) {
  try {
    const { report } = await api(`/api/reports/${rid}`);
    const blob = new Blob([report.body], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${report.title}.md`;
    a.click();
    URL.revokeObjectURL(a.href);
  } catch (e) {
    toast(e.message || "下载失败", "err");
  }
}

function showModal(html, cls = "") {
  const modal = $("#modal");
  modal.className = `modal ${cls}`;
  modal.innerHTML = html;
  $("#modalWrap").hidden = false;
  // 焦点陷阱：Tab 在弹窗内循环，不会跑到背后的侧栏去。
  // Esc 关闭已由 app-boot.js 的全局 keydown 处理，这里不重复注册。
  if (window.UiKit && UiKit.trapFocus) {
    UiKit.trapFocus(modal, closeModal);
  }
  // 打开任何别的弹窗都意味着「当前任务弹窗上下文结束」——
  // 不清的话 refreshOpenTask 会把报告/设置弹窗当成任务弹窗重画掉。
  // openTask 自己在这之后再把指针设回来。
  STATE.openTask = null;
}
function closeModal() {
  $("#modalWrap").hidden = true;
  $("#modal").innerHTML = "";
  if (window.UiKit && UiKit.releaseFocusTrap) UiKit.releaseFocusTrap();
  STATE.openTask = null;
}

// ---------------- 删除单个任务 ----------------
// 任务卡右上角的小垃圾桶。终态任务才能删；删除会把依赖关系转接给上游，
// 避免下游永远等一个不存在的上游。成本记录（llm_usage）刻意保留。
function askDeleteTask(tid, title) {
  const label = String(title || tid).slice(0, 60);
  showModal(`
    <div class="modal-head"><h2>删除任务</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <p style="margin:0 0 10px;font-size:13px"><b>${esc(label)}</b></p>
      <ul style="margin:0;padding-left:18px;font-size:12.5px;line-height:1.8;color:var(--text-2)">
        <li>下游任务对该任务的依赖会<b>自动转接到它的上游</b>，不会被卡住</li>
        <li>执行记录、审批记录一并清除；<b>已消耗的 token 记录保留</b>（账目不能抹掉）</li>
        <li>此操作不可撤销</li>
      </ul>
    </div>
    <div class="modal-foot">
      <button class="btn ghost" ${actAttr("closeModal")}>取消</button>
      <button class="btn danger" ${actAttr("deleteTask", [tid])}>确认删除</button>
    </div>`);
}

async function deleteTask(tid) {
  try {
    const out = await api(`/api/tasks/${encodeURIComponent(tid)}`, { method: "DELETE", body: {} });
    closeModal();
    toast(out.task?.hint || "任务已删除");
    await loadAll();
  } catch (e) {
    toast(e.message || "删除失败", "err");
  }
}

function newProjectModal() {
  // 模板市场预选 id：读一次就清，避免下次手工新建还带着模板
  const presetTemplate = window.__NP_PRESET_TEMPLATE__ || "";
  window.__NP_PRESET_TEMPLATE__ = "";
  // 模板市场填的授权目标：一并带进来，否则「用这个模板新建」会卡在
  // 「先填目标」——用户在上一页明明已经填过，属于输入被静默丢掉。
  const presetTargets = String(window.__NP_PRESET_TARGETS__ || "").trim();
  window.__NP_PRESET_TARGETS__ = "";
  showModal(`
    <div class="modal-head"><h2>新建项目</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body np-form">
      <div class="field" id="np-tpl-field">
        <label>从模板预填（选填，会覆盖下方已填内容）</label>
        <div class="row" style="gap:8px;align-items:center">
          <select id="np-template" style="flex:1;min-width:0"><option value="">— 手工填写 —</option></select>
          <button class="btn small" ${actAttr("applySelectedTemplate")}>套用模板</button>
        </div>
        <span class="hint">选模板后自动填好目标描述与交战规则，仍可逐项修改。</span>
      </div>
      <div class="field"><label>项目名称</label><input id="np-name" placeholder="例如：RabbitAgents 自检评估" /></div>
      <div class="field"><label>目标（goal）</label><textarea id="np-goal" placeholder="对 8000 端口的控制台做一次授权的安全评估：指纹识别、安全响应头审计、暴露面端口扫描、敏感路径探测，最后给出风险报告"></textarea></div>
      <div class="field"><label>授权范围（每行一个，或逗号分隔）</label>
        <textarea id="np-targets" class="mono" placeholder="http://127.0.0.1:8000"></textarea>
        <span class="hint">范围外目标会被安全层拦截并要求人工审批</span>
      </div>
      <div class="field"><label>交战规则 ROE（选填，留空用系统默认）</label>
        <textarea id="np-roe" placeholder="仅对授权目标做非破坏性验证…"></textarea>
        <span class="hint">选模板时会自动预填该模板的 ROE；可手动改。</span>
      </div>
      <!-- 项目级 MCP 勾选：2026-11-19。按 Server 勾选（不逐个工具挑），
           创建时存进项目，规划时把勾选 Server 的工具列给主 Agent。 -->
      <div class="field">
        <label>启用 MCP 工具（选填，按 Server 勾选）</label>
        <div id="np-mcp-list" class="np-mcp-list"><span class="muted" style="font-size:11.5px">正在读取 MCP Server…</span></div>
        <span class="hint">勾选后主 Agent 规划时能看到这些工具；用不用由它判断。</span>
      </div>
      <!-- 登录凭据选填：2026-11-19。留空即不配置；填了会在创建时写入项目凭据，
           并自动在目标末尾追加「登录后测试」指令，否则主 Agent 可能只测未认证面。 -->
      <div class="field">
        <label>登录凭据（选填，留空则不配置）</label>
        <div class="row" style="gap:8px">
          <input id="np-user" placeholder="用户名（如 test@example.com）" style="flex:1;min-width:0" autocomplete="off" />
          <input id="np-pass" type="password" placeholder="密码" style="flex:1;min-width:0" autocomplete="new-password" />
        </div>
        <input id="np-login-url" class="mono" placeholder="登录页地址（选填，如 http://host/login）" autocomplete="off" />
        <span class="hint">填写后会自动追加「登录后测试认证态功能」指令；凭据值不回显、不写日志。请用专门的测试账号。</span>
      </div>
      <div class="row"><button class="btn small" ${actAttr("fillDemo")}>填入演示目标</button></div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("createProject")}>创建并启动</button>
    </div>`, "keep-open");
  loadProjectMcpChoices();   // 异步填 MCP 勾选项，不阻塞弹窗出现
  loadTemplateChoices(presetTemplate, presetTargets);  // 异步填模板下拉，不阻塞弹窗出现
}

// 新建项目弹窗的模板下拉：选中后用 apply 接口把模板套到当前目标上预填表单。
// presetTid 来自模板市场，非空时自动选中并套用。
async function loadTemplateChoices(presetTid = "", presetTargets = "") {
  const sel = document.getElementById("np-template");
  if (!sel) return;
  // 模板市场带上来的目标先写进表单：套用模板要用它确定范围，
  // 也让用户看得到「我刚刚填的目标确实被带过来了」。
  if (presetTargets && $("#np-targets") && !$("#np-targets").value.trim()) {
    $("#np-targets").value = presetTargets;
  }
  try {
    const d = await api("/api/task-templates");
    const templates = d.templates || [];
    sel.innerHTML = `<option value="">— 手工填写 —</option>` +
      templates.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}（${esc(t.category)}）</option>`).join("");
    sel.onchange = () => {
      const tid = sel.value;
      if (tid) applyTemplateToForm(tid);
    };
    if (presetTid && templates.some((t) => t.id === presetTid)) {
      sel.value = presetTid;
      const targets = ($("#np-targets")?.value || "").trim();
      // 目标已就绪就直接套用：模板市场的一键流程不该再要求用户手动选一次。
      if (targets) applyTemplateToForm(presetTid, targets);
      else toast("先在「授权范围」填目标，再点「套用模板」", "warn");
    }
  } catch (e) {
    // 模板是可选增强：加载失败就隐藏下拉，不影响手工建项目
    const field = document.getElementById("np-tpl-field");
    if (field) field.style.display = "none";
  }
}

// 把模板套到当前表单：name/goal/targets/roe 都从 apply 接口拿，不自己拼。
// targets 已填时用已填的（用户可能在模板市场页填了目标）；没填就用模板返回的。
async function applyTemplateToForm(tid, targetsOverride = "") {
  const targets = targetsOverride || ($("#np-targets")?.value || "").trim();
  if (!targets) { toast("先在「授权范围」填目标，模板才能确定范围", "warn"); return; }
  try {
    const applied = await api(`/api/task-templates/${encodeURIComponent(tid)}/apply`, {
      method: "POST", body: { targets },
    });
    if ($("#np-name")) $("#np-name").value = applied.name || "";
    if ($("#np-goal")) $("#np-goal").value = applied.goal || "";
    if ($("#np-targets")) $("#np-targets").value = (applied.targets || []).join("\n");
    if ($("#np-roe")) $("#np-roe").value = applied.roe || "";
    toast(`已套用模板：${applied.name || tid}`, "ok");
  } catch (e) {
    toast(`模板套用失败：${e.message}`, "err");
  }
}

// 模板市场点「用这个模板新建」时走这里：打开新建弹窗并预选模板。
// 目标也要带过去：模板套用必须先有授权范围，缺少它整条一键流程都是断的。
function openNewProjectWithTemplate(tid) {
  window.__NP_PRESET_TEMPLATE__ = tid;
  window.__NP_PRESET_TARGETS__ = String($("#tplTargets")?.value || "").trim();
  newProjectModal();
}

// 弹窗里的「套用模板」按钮：选好模板、填（或改）完目标后想重套一次时用。
async function applySelectedTemplate() {
  const sel = document.getElementById("np-template");
  const tid = sel ? sel.value : "";
  if (!tid) { toast("先选一个模板", "warn"); return; }
  await applyTemplateToForm(tid);
}

// 新建项目弹窗里的 MCP Server 勾选项：按 Server 勾选，不逐个工具挑。
// 读取失败时退化成一行提示，不阻断建项目 —— MCP 是可选增强。
async function loadProjectMcpChoices() {
  const box = document.getElementById("np-mcp-list");
  if (!box) return;
  try {
    const d = await api("/api/mcp");
    const servers = (d.servers || []).filter((s) => s.enabled);
    if (!document.getElementById("np-mcp-list")) return;  // 弹窗已关
    if (!servers.length) {
      box.innerHTML = `<span class="muted" style="font-size:11.5px">当前没有已启用的 MCP Server（可在「MCP 工具」页接入）</span>`;
      return;
    }
    box.innerHTML = servers.map((s) => {
      const n = (s.tools || []).length;
      const bad = /失败|断开/.test(s.last_status || "") || !n;
      const tip = bad
        ? `${s.name} · 未连接：${s.last_status || "Burp / MCP 插件可能没启动"}`
        : `${s.name} · ${n} 个工具`;
      return `<label class="np-mcp-item${bad ? " bad" : ""}" title="${esc(tip)}">
        <input type="checkbox" class="np-mcp-check" value="${esc(s.name)}" />
        <span class="np-mcp-name">${esc(s.name)}</span>
        <span class="np-mcp-n">${bad ? "离线" : n}</span>
      </label>`;
    }).join("");
  } catch (e) {
    if (document.getElementById("np-mcp-list")) {
      box.innerHTML = `<span class="muted" style="font-size:11.5px">MCP 清单读取失败：${esc(e.message)}（不影响建项目）</span>`;
    }
  }
}

async function fillDemo() {
  try {
    const d = await api("/api/demo/bootstrap");
    $("#np-name").value = d.name;
    $("#np-goal").value = d.goal;
    $("#np-targets").value = d.targets.join("\n");
    // 演示项目不需要真实凭据/模板/ROE/MCP：清掉上一次可能残留的输入，避免误带进 demo。
    // 注意这里必须是**数组**：写成 ("np-user", "np-pass", ...) 是 JS 逗号表达式，
    // 结果只等于最后一个字符串，for...of 会逐字符迭代，四个输入框一个都清不掉。
    for (const id of ["np-user", "np-pass", "np-login-url", "np-roe"]) {
      const el = document.getElementById(id);
      if (el) el.value = "";
    }
    for (const box of document.querySelectorAll(".np-mcp-check")) box.checked = false;
    const tpl = document.getElementById("np-template");
    if (tpl) tpl.value = "";
  } catch (e) { toast(e.message, "err"); }
}

async function createProject() {
  const name = $("#np-name").value.trim();
  const goal = $("#np-goal").value.trim();
  const targets = $("#np-targets").value.split(/[\n,;]/).map((s) => s.trim()).filter(Boolean);
  const user = ($("#np-user")?.value || "").trim();
  const pass = ($("#np-pass")?.value || "").trim();
  const loginUrl = ($("#np-login-url")?.value || "").trim();
  if (!name || !goal) { toast("名称与目标必填", "warn"); return; }
  if ((user && !pass) || (!user && pass)) {
    toast("用户名和密码要一起填，或都留空", "warn"); return;
  }
  // 勾选的 MCP Server：按 Server 级传给后端，规划时会把这些 Server 的工具列给主 Agent。
  const mcpServers = [...document.querySelectorAll(".np-mcp-check:checked")]
    .map((el) => el.value).filter(Boolean);
  // 有账密才带 credentials；留空就不传这个字段，后端按「未配置」处理。
  // roe 选填：模板预填或用户手写的交战规则都带上去；留空则后端走系统默认模板。
  const roe = ($("#np-roe")?.value || "").trim();
  const body = { name, goal, targets, mcp_servers: mcpServers };
  if (roe) body.roe = roe;
  if (user && pass) {
    body.credentials = {
      username: user,
      password: pass,
      ...(loginUrl ? { login_url: loginUrl } : {}),
    };
  }
  try {
    const res = await api("/api/projects", { method: "POST", body });
    closeModal();
    const info = res.launch || {};
    if (info.pending) {
      // 拉取型主 Agent：规划是异步的，任务列表要等它交回计划才出现
      toast(`已交给主 Agent「${info.plan_agent || "-"}」拆解，等它领取后开始执行`, "ok");
    } else if (info.tasks) {
      toast(`项目已创建，${info.tasks} 个任务已就绪`, "ok");
    } else {
      toast("项目已创建");
    }
    STATE.projectId = res.project.id;
    location.hash = "#/tasks";
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

async function quickDemo() {
  try {
    const d = await api("/api/demo/bootstrap");
    const res = await api("/api/projects", { method: "POST", body: { name: d.name, goal: d.goal, targets: d.targets } });
    toast("已发起自检评估，去 Task Center 看 DAG");
    STATE.projectId = res.project.id;
    location.hash = "#/tasks";
  } catch (e) { toast(e.message, "err"); }
}

function registerAgentModal() {
  const hasMaster = (STATE.agents || []).some((a) => (a.role || "") === "master");
  showModal(`
    <div class="modal-head"><h2>注册 Agent</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      ${hasMaster ? "" : `<div class="master-bar warn" style="margin-bottom:12px">
        <b>这是第一个 Agent</b>
        <span class="muted">注册完记得把它设为主 Agent —— 否则汇总类任务无处可派。</span>
      </div>`}
      <div class="form-row">
        <div class="field"><label>名称</label><input id="ag-name" placeholder="例如：Kali Worker" /></div>
        <div class="field"><label>类型</label><select id="ag-kind">
          <option value="remote">remote（CLI 桥接，推荐）</option>
          <option value="http">http（外部适配器）</option>
          <option value="native">native（本地执行器）</option>
        </select></div>
      </div>
      <div class="field"><label>Endpoint</label><input id="ag-endpoint" class="mono" placeholder="cli://dsh 或 http://127.0.0.1:9101/execute" />
        <span class="hint">remote 填 cli://provider，会同步写 bridges.json；http 填实际地址；native 可留空。</span></div>
      <div class="form-row">
        <div class="field"><label>Provider（仅 remote）</label><select id="ag-provider">
          <option value="dsh">dsh · DeepSeek Harness</option>
          <option value="claude">claude · Claude Code</option>
          <option value="pi">pi · pi Agent</option>
          <option value="codex">codex · Codex CLI</option>
          <option value="gemini">gemini · Gemini CLI</option>
          <option value="codebuddy">codebuddy · WorkBuddy CLI</option>
        </select></div>
        <div class="field"><label>本地 CLI 路径（可选）</label><input id="ag-cli-path" class="mono" placeholder="D:\\tools\\xxx.CMD" /></div>
      </div>
      <div class="field"><label>最大并发</label><input id="ag-conc" type="number" value="2" min="1" max="16" />
        <span class="hint">分工由主 Agent 分析后分配，平台不按能力标签匹配，这里只设并发上限。</span></div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("registerAgent")}>注册</button>
    </div>`);
}

async function registerAgent() {
  const kind = $("#ag-kind").value;
  const provider = $("#ag-provider").value;
  const body = {
    name: $("#ag-name").value.trim(),
    kind,
    provider: kind === "remote" ? provider : "",
    endpoint: $("#ag-endpoint").value.trim(),
    cli_path: kind === "remote" ? $("#ag-cli-path").value.trim() : "",
    max_concurrency: Number($("#ag-conc").value) || 2,
    status: "online",
  };
  if (!body.name) { toast("名称必填", "warn"); return; }
  if (body.kind === "http" && !body.endpoint) { toast("http 类型必须填 Endpoint", "warn"); return; }
  if (body.kind === "remote" && body.endpoint && !body.endpoint.startsWith("cli://")) {
    toast("remote 的 Endpoint 必须写成 cli://provider", "warn"); return;
  }
  try {
    const r = await api("/api/agents", { method: "POST", body });
    closeModal();
    const created = r.agent || {};
    // 第一个 Agent 直接问要不要设为主 Agent —— 少了这一步，项目能建但汇总节点派不出去，
    // 用户会在收尾阶段撞见一个看不懂的失败。
    const hasMaster = (STATE.agents || []).some((a) => (a.role || "") === "master");
    if (!hasMaster && created.id) {
      if (confirm(`Agent「${created.name}」已注册。\n\n当前还没有主 Agent，把它设为主 Agent 吗？\n（主 Agent 承接汇总与最终输出；之后随时可以换）`)) {
        await api(`/api/agents/${created.id}/master`, { method: "POST", body: {} });
        toast("已注册并设为主 Agent", "ok");
      } else {
        toast("Agent 已注册（未指定主 Agent）", "warn");
      }
    } else {
      toast(r && r.hint ? r.hint : "Agent 已注册", r && r.hint ? "ok" : "ok");
    }
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

async function scanAgent(agent) {
  try {
    const r = await api(`/api/agents/${encodeURIComponent(agent.id)}/scan`, { method: "POST", body: {} });
    if (r.ok) {
      toast(`扫描通过：${r.provider} → ${r.path}`, "ok");
    } else {
      const go = confirm(`未找到 ${r.provider || "该 Agent"} 的本地 CLI。\n\n${r.hint || ""}\n\n现在打开 API 配置填写本地路径吗？`);
      if (go) apiConfigModal(agent);
    }
  } catch (e) { toast(`扫描失败：${e.message}`, "err"); }
}

async function healthCheck(id) {
  try {
    const r = await api(`/api/agents/${id}/health`, { method: "POST", body: {} });
    toast(r.detail || "健康检查完成", r.ok ? "ok" : "warn");
    refresh(true);
  } catch (e) { toast(`健康检查失败：${e.message}`, "err"); }
}
async function healthAll() {
  // 以前把 results 直接丢掉，全挂了也报「完成」。现在按结果汇总，异常的把原因带出来。
  try {
    const r = await api("/api/agents/health", { method: "POST", body: {} });
    const rows = Object.values(r.results || {});
    const bad = rows.filter((x) => !x || !x.ok);
    if (!rows.length) toast("当前没有 Agent 可检查", "warn");
    else if (!bad.length) toast(`全部 ${rows.length} 个 Agent 健康`, "ok");
    else toast(`${rows.length} 个中 ${bad.length} 个异常：`
      + bad.slice(0, 2).map((x) => (x && x.detail) || "未知").join("；")
      + (bad.length > 2 ? ` 等 ${bad.length} 项` : ""), "warn");
    refresh(true);
  } catch (e) { toast(`健康检查失败：${e.message}`, "err"); }
}
async function toggleAgent(id, status) {
  try {
    await api(`/api/agents/${id}`, { method: "PATCH", body: { status } });
    toast(`已切换为 ${status}`); refresh(true);
  } catch (e) { toast(e.message || "切换失败", "err"); }
}

async function setMaster(id, name) {
  // 切换主 Agent 只影响**之后派发**的任务：在飞的任务不打断、不改派。
  // 这点必须提前说清，否则用户会以为「切了但没生效」。
  if (!confirm(`把「${name}」设为主 Agent？\n\n· 汇总与最终输出将由它承接\n· 已经在跑的任务不受影响，不打断也不改派\n· 之后新派发的任务按新的分工走`)) return;
  try {
    await api(`/api/agents/${id}/master`, { method: "POST", body: {} });
    toast(`主 Agent 已切换为 ${name}`, "ok");
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

async function clearMaster() {
  if (!confirm("取消主 Agent？\n取消后汇总类任务将无处可派，项目会在收尾阶段报错。")) return;
  try {
    await api("/api/agents/master", { method: "DELETE" });
    toast("已取消主 Agent", "warn");
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

async function deleteAgent(id, name) {
  const agent = (STATE.agents || []).find((a) => a.id === id);
  const isMaster = agent && (agent.role || "") === "master";
  const warn = isMaster
    ? `注销 Agent「${name}」？\n\n⚠️ 它是当前的主 Agent。\n删除后平台将没有主 Agent，汇总类任务会无处可派，\n你需要重新指定一个。\n\n历史任务的执行记录仍保留。`
    : `注销 Agent「${name}」？\n它的能力将从可调度池中移除，历史任务的执行记录仍保留。`;
  if (!confirm(warn)) return;
  try {
    const r = await api(`/api/agents/${id}`, { method: "DELETE" });
    if (r && r.was_master) {
      toast(r.hint || "已删除主 Agent，请重新指定一个", "warn");
    } else {
      toast(r && r.hint ? r.hint : (r && r.terminal_removed
        ? "已注销并移除本地终端配置" : "已注销"), "warn");
    }
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

// 编辑已注册 Agent：后端 PATCH 支持 name/kind/endpoint/max_concurrency/status，
// 过去前端只拿它改上下线 —— 名字写错只能删了重建。
function editAgentModal(a) {
  const kinds = ["http", "native", "remote", "container"];
  const states = ["online", "offline", "busy"];
  showModal(`
    <div class="modal-head"><h2>编辑 Agent · ${esc(a.name)}</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="form-row">
        <div class="field"><label>名称</label><input id="ed-name" value="${esc(a.name)}" /></div>
        <div class="field"><label>类型</label><select id="ed-kind">
          ${kinds.map((k) => `<option value="${k}"${a.kind === k ? " selected" : ""}>${k}</option>`).join("")}
        </select></div>
      </div>
      <div class="field"><label>Endpoint</label>
        <input id="ed-endpoint" class="mono" value="${esc(a.endpoint || "")}" />
        <span class="hint">http 类型必填；remote / native 没有监听端口，健康检查走心跳。</span></div>
      <div class="field"><label>最大并发</label>
        <input id="ed-conc" type="number" value="${a.max_concurrency || 2}" min="1" max="64" />
        <span class="hint">分工由主 Agent 分析后分配，平台不按能力标签匹配。</span></div>
      <div class="field"><label>状态</label><select id="ed-status">
        ${states.map((s) => `<option value="${s}"${a.status === s ? " selected" : ""}>${s}</option>`).join("")}
      </select></div>
      <p class="muted" style="font-size:11.5px;margin-top:10px">
        remote Agent 的名称 / Endpoint / 并发会同步到本地桥配置；改动只影响之后派发的任务，
        在飞任务不打断、不改派。重启桥后生效。</p>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("updateAgent", [a.id])}>保存</button>
    </div>`);
}

async function updateAgent(id) {
  const body = {
    name: $("#ed-name").value.trim(),
    kind: $("#ed-kind").value,
    endpoint: $("#ed-endpoint").value.trim(),
    max_concurrency: Number($("#ed-conc").value) || 2,
    status: $("#ed-status").value,
  };
  if (!body.name) { toast("名称必填", "warn"); return; }
  if (body.kind === "http" && !body.endpoint) { toast("http 类型必须填 Endpoint", "warn"); return; }
  try {
    await api(`/api/agents/${encodeURIComponent(id)}`, { method: "PATCH", body });
    closeModal();
    toast("Agent 配置已更新", "ok");
    refresh(true);
  } catch (e) { toast(e.message, "err"); }
}

/* Agent 池 → API 配置（2026-12-03）
   写项目根目录 .env（git 忽略），桥重启后加载。密钥类字段 GET 只拿掩码，
   留空=保持原值；勾选清除才会删除。别把这玩成“在浏览器里存明文密码”。 */
function apiConfigFieldHtml(f) {
  const placeholder = f.secret
    ? (f.configured ? `已配置：${esc(f.masked)}` : "未配置")
    : (f.masked || "留空使用默认");
  const value = f.secret ? "" : esc(f.masked || "");
  const clear = (f.secret && f.configured)
    ? `<label style="display:block;margin-top:4px;font-size:11px;color:var(--muted)">
         <input type="checkbox" data-api-clear="${esc(f.key)}" /> 清除已保存的值
       </label>`
    : "";
  return `<div class="field">
    <label>${esc(f.label)}${f.configured ? ` <span class="tag ok">已配置</span>` : ""}</label>
    <input id="api-${esc(f.key)}" class="mono" type="${f.secret ? "password" : "text"}"
           value="${value}" placeholder="${placeholder}" data-api-key="${esc(f.key)}" />
    <span class="hint">${esc(f.hint || "")}</span>
    ${clear}
  </div>`;
}

async function apiConfigModal(agent) {
  const provider = agentApiProvider(agent);
  if (!provider) {
    toast("这个 Agent 没有 cli:// 通道，无法单独配置 API", "warn");
    return;
  }
  try {
    const cfg = await api("/api/api-config");
    const section = (cfg.providers || []).find((p) => p.id === provider);
    if (!section) {
      toast(`后端还没有 provider「${provider}」的 API 配置模板`, "warn");
      return;
    }
    const fields = `
      <div style="border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:10px">
        <div class="row"><b>${esc(section.label)}</b>
          <span class="muted" style="font-size:11px">通道：${esc(provider)}</span></div>
        <div class="mini-note">${esc(section.note || "")}
          <br/>同一 provider 的多个 Agent 共用这份配置；改的是这个终端实际读取的本地文件。</div>
        ${(section.fields || []).map(apiConfigFieldHtml).join("")}
      </div>`;
    showModal(`
      <div class="modal-head"><h2>API 配置 · ${esc(agent.name)}</h2>
        <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
      <div class="modal-body">
        <div class="mini-note">${esc(cfg.note || "")}
          <br/>本地文件：<span class="mono">${esc(cfg.path || "")}</span></div>
        <div style="height:8px"></div>
        ${fields}
      </div>
      <div class="modal-foot">
        <button class="btn" ${actAttr("closeModal")}>取消</button>
        <button class="btn primary" ${actAttr("saveApiConfig")}>保存到本地配置</button>
      </div>`);
  } catch (e) {
    toast(`读取 API 配置失败：${e.message}`, "err");
  }
}

async function saveApiConfig() {
  const values = {};
  const remove = [];
  document.querySelectorAll("[data-api-key]").forEach((input) => {
    const key = input.dataset.apiKey;
    const v = String(input.value || "").trim();
    if (v) values[key] = v;
  });
  document.querySelectorAll("[data-api-clear]:checked").forEach((box) => {
    const key = box.dataset.apiClear;
    if (!values[key]) remove.push(key);
  });
  if (!Object.keys(values).length && !remove.length) {
    toast("没有改动", "warn");
    return;
  }
  try {
    await api("/api/api-config", { method: "POST", body: { values, remove } });
    closeModal();
    toast("已写入本地 .env；重启桥后生效", "ok");
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

async function reviewMemory(id, approve) {
  try {
    await api(`/api/memories/${id}/review`, { method: "POST", body: { approve } });
    toast(approve ? "已入库" : "已驳回", approve ? "ok" : "warn");
    renderMemory();
  } catch (e) { toast(e.message || "审核失败", "err"); }
}

/* 记忆中心多选删除 ---------------------------------------------------------
   勾选状态存在 STATE.memorySel，勾选/全选时**只更新工具条**，不重绘整页
   （重绘会把刚勾的框连同滚动位置一起换掉）。切 tab / SSE 重绘时由
   renderMemory() 依据 STATE 恢复 checked，所以选中不会丢。 */
function updateMemorySelBar() {
  const n = STATE.memorySel.size;
  const ids = (STATE.memories || []).map((m) => m.id);
  const allChecked = ids.length > 0 && ids.every((id) => STATE.memorySel.has(id));
  const outside = Math.max(0, n - ids.filter((id) => STATE.memorySel.has(id)).length);
  const all = document.getElementById("memAllCheck");
  if (all) { all.checked = allChecked; all.indeterminate = n > 0 && !allChecked; }
  const cnt = document.getElementById("memSelCount");
  if (cnt) cnt.textContent = `已选 ${n} 条`;
  const hint = document.getElementById("memSelHint");
  if (hint) hint.textContent = outside ? `含列表外 ${outside} 条` : "";
  const btn = document.getElementById("memDelBtn");
  if (btn) { btn.disabled = n === 0; btn.textContent = n ? `删除选中 (${n})` : "删除选中"; }
  ["memClearBtn", "memApproveBtn", "memRejectBtn"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = n === 0;
  });
}

function syncMemoryChecks() {
  document.querySelectorAll("input[data-mem-check]").forEach((el) => {
    el.checked = STATE.memorySel.has(el.dataset.memCheck);
  });
}

async function selectAllMemoryGlobal() {
  const kind = STATE.memoryKind === "all" ? "" : STATE.memoryKind;
  const url = `/api/memories/ids${kind ? `?kind=${encodeURIComponent(kind)}` : ""}`;
  try {
    const { ids, total } = await api(url);
    // 整体全选 = 当前分类下全部。先清空，避免把别的分类残留的勾选混进来。
    STATE.memorySel.clear();
    (ids || []).forEach((id) => STATE.memorySel.add(id));
    STATE.memoryGlobal = true;
    syncMemoryChecks();
    updateMemorySelBar();
    toast(`已整体全选 ${total} 条记忆${kind ? `（${kind}）` : ""}`);
  } catch (e) { toast(e.message, "err"); }
}

function clearMemorySel() {
  STATE.memorySel.clear();
  STATE.memoryGlobal = false;
  syncMemoryChecks();
  updateMemorySelBar();
}

async function bulkReviewMemory(approve) {
  const ids = Array.from(STATE.memorySel);
  if (!ids.length) return;
  const word = approve ? "入库" : "驳回";
  if (!window.confirm(`确认把选中的 ${ids.length} 条记忆全部${word}？`)) return;
  try {
    const res = await api("/api/memories/bulk-review", {
      method: "POST", body: { ids, approve: !!approve, by: "operator" },
    });
    toast(`已${word} ${res.updated ?? ids.length} 条记忆`);
    clearMemorySel();
    await renderMemory();
  } catch (e) { toast(e.message, "err"); }
}

function toggleMemorySel(id) {
  if (!id) return;
  if (STATE.memorySel.has(id)) STATE.memorySel.delete(id);
  else STATE.memorySel.add(id);
  updateMemorySelBar();
}

function toggleMemoryAll() {
  const ids = (STATE.memories || []).map((m) => m.id);
  const all = ids.length > 0 && ids.every((id) => STATE.memorySel.has(id));
  ids.forEach((id) => { if (all) STATE.memorySel.delete(id); else STATE.memorySel.add(id); });
  document.querySelectorAll("input[data-mem-check]").forEach((el) => {
    el.checked = STATE.memorySel.has(el.dataset.memCheck);
  });
  updateMemorySelBar();
}

async function deleteMemorySelected() {
  const ids = Array.from(STATE.memorySel);
  if (!ids.length) return;
  if (!window.confirm(`确认删除选中的 ${ids.length} 条记忆？此操作不可撤销。`)) return;
  try {
    const res = await api("/api/memories/bulk-delete", { method: "POST", body: { ids } });
    clearMemorySel();
    toast(`已删除 ${res.deleted ?? ids.length} 条记忆`);
    await renderMemory();
  } catch (e) { toast(e.message, "err"); }
}

