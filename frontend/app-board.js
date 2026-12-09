/* app-board.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
let lastBoardSoftAt = 0; // soft 刷新时间戳（secondary 加载节流用）
async function togglePlanConfirm() {
  const el = $("#set-plan-confirm");
  if (!el) return;
  try {
    await api("/api/settings", { method: "PUT",
      body: { "orchestrator.plan_confirm": el.checked ? "true" : "false" } });
    toast(el.checked ? "已开启：规划完会等你确认" : "已关闭：规划完自动开跑", "ok");
    await renderSettings();
  } catch (e) { toast(e.message, "err"); }
}

function toggleAnalysisCard() {
  STATE.ANALYSIS_OPEN = !STATE.ANALYSIS_OPEN;
  const card = $("#planAnalysisCard");
  if (!card) return;
  card.classList.toggle("open", STATE.ANALYSIS_OPEN);
  const chev = $(".analysis-chev", card);
  if (chev) chev.textContent = STATE.ANALYSIS_OPEN ? "▾" : "▸";
}

/* ---- 手动加任务 ----
   有些活不值得让主 Agent 重新规划一遍（补测一个参数、重跑一条失败命令）。
   后端 POST /api/projects/{id}/tasks 一直没入口，只能靠 curl。 */
function addTaskModal(pid) {
  const p = (STATE.projects || []).find((x) => x.id === pid) || STATE.project || {};
  const targets = p.targets || [];
  showModal(`
    <div class="modal-head"><h2>手动加一条任务</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="field"><label>标题（必填）</label>
        <input id="mt-title" placeholder="例如：重测 /login 的 SQL 注入" /></div>
      <div class="form-row">
        <div class="field"><label>能力</label>
          <input id="mt-cap" value="agent_task" placeholder="agent_task" />
          <span class="hint">agent_task = 交给外部 Agent 执行；也可填具体能力名</span></div>
        <div class="field"><label>目标（可选）</label>
          <input id="mt-target" value="${esc(targets[0] || "")}" placeholder="http://127.0.0.1:8000" />
          <span class="hint">留空则不绑定目标，由执行者按 ROE 判断</span></div>
      </div>
      <div class="field"><label>做法说明（可选）</label>
        <textarea id="mt-desc" rows="4" placeholder="想让它具体做什么、看什么结果"></textarea></div>
      <p class="cat-hint">手动任务仍走完整的安全判定与派发链路（范围 / 风险 / 审批 / 限速），
        不会因为是手加的就绕过。写完会立即进入 Ready，由空闲 Agent 领取。</p>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("submitManualTask", [pid || ""])}>加入并派发</button>
    </div>`);
  const t = $("#mt-title");
  if (t) t.focus();
}

async function submitManualTask(pid) {
  const projectId = pid || (STATE.project && STATE.project.id) || "";
  if (!projectId) { toast("先选一个项目", "warn"); return; }
  const title = ($("#mt-title")?.value || "").trim();
  if (!title) { toast("标题必填", "warn"); return; }
  const target = ($("#mt-target")?.value || "").trim();
  const body = {
    title,
    capability: ($("#mt-cap")?.value || "").trim() || "agent_task",
    description: ($("#mt-desc")?.value || "").trim(),
    payload: target ? { target } : {},
  };
  try {
    await api(`/api/projects/${encodeURIComponent(projectId)}/tasks`, { method: "POST", body });
    closeModal();
    toast("任务已加入，等待空闲 Agent 领取", "ok");
    refresh(true);
  } catch (e) {
    toast(`加任务失败：${e.message || e}`, "err");
  }
}

async function renderTasks(opts = {}) {
  const gen = ++renderGen;
  const view = $("#view");
  // 拖拽期间不换 DOM：refresh() 可能在加载途中遇到用户开始拖报告
  // soft（SSE 刷新）时绝不清空视图：那一瞬间正是最刺眼的白闪
  if (!opts.soft && !DRAG.id) view.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    await loadProjects();
    await ensureReports();
  } catch (e) {
    if (staleRender(gen) || DRAG.id) return;
    view.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    renderHeader();
    return;
  }
  if (staleRender(gen) || DRAG.id) return;
  const p = STATE.project;
  if (!p) {
    view.innerHTML = `<div class="card"><div class="empty">
      还没有项目。<br/><br/>
      <button class="btn primary" ${actAttr("newProjectModal")}>+ 新建项目</button>
    </div></div>`;
    renderHeader();
    return;
  }

  // 请求放大防护（2026-12-02 评审）：一次派发风暴会在 900ms 合并窗口外
  // 再触发几轮 soft 刷新，每轮都串行拉 analysis + usage + reports。这里只
  // 节流 secondary 加载（5s 内不重复），核心 dag/任务状态照常刷新。
  const nowMs = Date.now();
  const softStorm = opts.soft && lastBoardSoftAt && (nowMs - lastBoardSoftAt < 5000);
  if (!softStorm) {
    lastBoardSoftAt = nowMs;
    // 主 Agent 的整体分析与分工研判来自事件流，取最新一条 plan.analysis。
    // 旧项目没有这类事件时 loadPlanAnalysis 会给出「无记录」状态，卡片展开显示提示。
    await loadPlanAnalysis(p.id);
    await loadProjectUsage(p.id);
    if (staleRender(gen) || DRAG.id) return;
  }

  const nodes = (STATE.dag && STATE.dag.nodes) || [];
  _DEG = { in: {}, out: {} };
  nodes.forEach((n) => { _DEG.in[n.id] = 0; _DEG.out[n.id] = 0; });
  ((STATE.dag && STATE.dag.edges) || []).forEach((e) => {
    if (_DEG.out[e.from] === undefined) return;
    _DEG.out[e.from] += 1;
    _DEG.in[e.to] = (_DEG.in[e.to] || 0) + 1;
  });
  const tasks = p.tasks || [];
  const done = nodes.filter((n) => n.status === "Completed").length;
  const running = nodes.filter((n) => ACTIVE_STATES.includes(n.status)).length;
  const reports = (STATE.reports || []).filter((r) => r.project_id === p.id);
  const shelf = reports.filter((r) => !r.archived_at);
  const archived = reports.filter((r) => r.archived_at);

  // 执行者分组：按层级 or 按 Agent
  const byAgent = STATE.boardGroup === "agent";
  const groups = new Map();
  nodes.forEach((n) => {
    const key = byAgent ? (n.agent || "未派发") : `第 ${Number(n.layer ?? 0) + 1} 层`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(n);
  });
  const groupKeys = [...groups.keys()].sort((a, b) => {
    if (byAgent) return groups.get(b).length - groups.get(a).length;
    return parseInt(a.replace(/\D/g, ""), 10) - parseInt(b.replace(/\D/g, ""), 10);
  });

  const execHtml = groupKeys.map((k) => `
    <div class="grp">
      <div class="grp-head"><span>${esc(k)}</span><small>${groups.get(k).length} 个任务</small></div>
      ${groups.get(k).map(nodeHtml).join("")}
    </div>`).join("") || `<div class="col-empty">还没有任务，等主 Agent 规划</div>`;

  // 分析整合列须与「执行者」列一一对应：列出全部任务（不再 slice(0,7) 截断），
  // 否则超出前 7 个的任务在整合列里没有对应行，连线会退化成「整张卡」一个点、
  // 看起来和对不上。长列表由 .agg-list 的 max-height + overflow 滚动承载。
  const aggRows = nodes.map((n) => {
    const [, , kind] = statusMeta(n.status);
    const [label] = statusMeta(n.status);
    // 运行中的条目给父级加 st-running：左侧那道光带靠它触发（见 style.css 尾部）
    const runCls = ACTIVE_STATES.includes(n.status) ? " st-running" : "";
    return `<div class="agg-item${runCls}" data-agg="${n.id}" ${actAttr("openTask", [n.id])} title="${esc(n.title)}">
      <i class="${kind}"></i><span class="nm">${esc(n.title)}</span><span class="rs">${esc(label)}</span>
    </div>`;
  }).join("") || `<div class="agg-item"><i></i><span class="nm muted">等待上游产出</span></div>`;

  const total = nodes.length;
  const pct = total ? Math.round((done / total) * 100) : 0;
  const failed = nodes.filter((n) => n.status === "Failed" || n.status === "Cancelled").length;
  const waiting = Math.max(0, total - done - running - failed);
  const ring = ringPrev(p.id);
  const aggFoot = !total
    ? "等待主 Agent 拆分任务"
    : done === total
      ? `全部整合完成 · ${total} 条产出已入库`
      : running
        ? `整合进度 ${pct}% · ${running} 条仍在执行`
        : failed
          ? `整合 ${pct}% · ${failed} 条未产出${waiting ? ` · ${waiting} 条待处理` : ""}`
          : `整合进度 ${pct}% · ${waiting} 条待处理`;

  const outCardList = [
    resCard({
      icon: "folder", title: "报告归档", pin: "入库",
      sub: `reports / 在架 ${shelf.length} 份 · 模板 ${p.template || "default"}`,
      rows: shelf.slice(0, 3).map((r) => ({
        icon: "doc", name: r.title, tag: `v${r.version}`, drag: r.id, act: ["openReport", [r.id]],
      })),
      bin: archiveBin(archived),
      foot: shelf.length || archived.length
        ? `在架 <b>${shelf.length}</b> 份 · 归档 <b>${archived.length}</b> 份 · 拖动可互转`
        : `等待 Rabbit Master 整合并入库`,
    }),
    resCard({
      icon: "file", title: "本单消耗", pin: STATE.PROJECT_USAGE ? `$${STATE.PROJECT_USAGE.cost_usd}` : "—",
      sub: `llm_usage / ${STATE.PROJECT_USAGE ? STATE.PROJECT_USAGE.calls : 0} 次调用`,
      rows: ((STATE.PROJECT_USAGE && STATE.PROJECT_USAGE.by_model) || []).slice(0, 3).map((m) => ({
        icon: "doc", name: m.model || "（未上报型号）",
        tag: `$${(m.cost_usd || 0).toFixed(3)}`,
      })),
      foot: STATE.PROJECT_USAGE
        ? `tokens <b>${(STATE.PROJECT_USAGE.tokens || 0).toLocaleString()}</b> · 花费 <b>$${STATE.PROJECT_USAGE.cost_usd}</b>`
        : `暂无用量记录`,
    }),
    resCard({
      icon: "db", title: "结构化数据", pin: "可导出",
      sub: `data / 项目 ${p.id}`,
      rows: [
        { icon: "file", name: "project.json", tag: "查看", act: ["viewJson", [p.id, "project"]] },
        { icon: "file", name: "tasks.json", tag: "查看", act: ["viewJson", [p.id, "tasks"]] },
        { icon: "file", name: "dag.json", tag: "查看", act: ["viewJson", [p.id, "dag"]] },
      ],
      foot: `<b>${tasks.length}</b> 条任务 · <b>${(STATE.dag && STATE.dag.edges || []).length}</b> 条依赖边`,
    }),
    resCard({
      icon: "shield", title: "授权与规则", pin: "可追溯",
      sub: `roe / 授权范围 ${(p.targets || []).length ? p.targets.join(", ") : "未声明"}`,
      rows: [
        { icon: "shield", name: "交战规则（ROE）", tag: "编辑", act: ["roeModal", [p.id]] },
        { icon: "key", name: "项目凭据", tag: `${(p.credential_keys || []).length} 项`, act: ["credentialsModal", [p.id]] },
        { icon: "merge", name: "MCP 授权", tag: `${(p.mcp_servers || []).length} 个 Server`, act: ["mcpAuthModal", [p.id]] },
        { icon: "doc", name: "审批记录", tag: "打开", act: ["goHash", ["#/security"]] },
        { icon: "brain", name: "长期记忆", tag: "打开", act: ["goHash", ["#/memory"]] },
      ],
      foot: `ROE 在每次派发时强制注入 · 凭据值不回显`,
    }),
    assetCard(p),
  ];
  // 列头计数跟着实际卡片数走 —— 早先硬编码 3，加了「资产与推进」后
  // 实际 4 张却仍显示 3，看板会让人以为少了一张卡。
  const outCards = outCardList.join("");

  // 方案待确认时才出现：计划已落库但还没派发，用户可以看完目标解析/覆盖表再放行
  const awaitingConfirm = p.status === "Paused"
    && String(p.paused_reason || "").includes("待确认");
  const confirmBanner = awaitingConfirm ? `
    <div class="card" style="margin-bottom:14px;border-color:#d97706">
      <div class="card-body" style="display:flex;gap:14px;align-items:center;flex-wrap:wrap">
        <div style="flex:1;min-width:240px">
          <b style="color:#d97706">方案已生成，等待你确认</b>
          <div class="muted" style="font-size:12px;margin-top:4px">${esc(p.paused_reason || "")}</div>
          <div class="muted" style="font-size:11.5px;margin-top:2px">
            先看下方「目标解析」和「攻击面覆盖」，没问题再放行 —— 放行后才会派发给各终端。
          </div>
        </div>
        <button class="btn primary" ${actAttr("confirmPlan")}>确认并开始执行</button>
      </div>
    </div>` : "";

  const boardHtml = `
    ${confirmBanner}
    ${analysisCardHtml()}
    ${failBanner(p, nodes)}
    <div class="board" id="board">
      <svg class="wires${STATE.boardPaused ? " paused" : ""}" id="wires"></svg>
      <div class="col" id="colExec">
        <div class="col-head"><span>执行者</span><span class="n">${nodes.length}</span><span class="spacer"></span>
          <button class="btn small ghost" ${actAttr("addTaskModal", [p.id])}
            title="不走主 Agent 规划，直接往这个项目里插一条任务（排障 / 补测用）">+ 手动加任务</button></div>
        ${execHtml}
      </div>
      <div class="col" id="colMerge">
        <div class="col-head"><span>分析整合</span><span class="n">${nodes.length}</span><span class="spacer"></span></div>
        <div class="agg${nodes.some((n) => ACTIVE_STATES.includes(n.status)) ? " busy" : ""}" id="aggCard">
          <div class="agg-top">
            <div class="agg-ring${nodes.length && done === nodes.length ? " complete" : ""}" id="aggRing"
                 title="整合进度 ${done}/${nodes.length} 条 · ${pct}%">
              <svg viewBox="0 0 72 72" width="72" height="72" aria-hidden="true">
                <circle class="rtrack" cx="36" cy="36" r="30"/>
                <circle class="rdone" id="aggDone" cx="36" cy="36" r="30"
                        stroke-dasharray="${arcDash(ring.d)}"
                        style="stroke-linecap:${arcCap(ring.d)}"/>
                <circle class="rlive" id="aggRun" cx="36" cy="36" r="30"
                        stroke-dasharray="${arcDash(ring.r)}"
                        stroke-dashoffset="${(ring.r >= 0.9995 ? 0 : -CIRC * ring.d).toFixed(2)}"
                        style="stroke-linecap:${arcCap(ring.r)}"/>
              </svg>
              <span class="mark"><img src="/assets/rabbit-logo-128.png" alt="" /></span>
              <span class="rbadge">${done}/${nodes.length}</span>
            </div>
            <b>Rabbit Master</b>
            <small>平台规划与审查${masterAgentOf() ? ` · 汇总由 ${esc(masterAgentOf().name)} 承接` : " · 尚未指定主 Agent"}</small>
          </div>
          <div class="agg-sec"><small>当前会话</small><b title="${esc(p.name)}">${esc(p.name)}</b></div>
          <div class="agg-list">${aggRows}</div>
          <div class="agg-foot">${ico("branch", 11)}<span>${aggFoot}</span></div>
        </div>
      </div>
      <div class="col" id="colOut">
        <div class="col-head"><span>结果去向</span><span class="n">${outCardList.length}</span><span class="spacer"></span></div>
        ${outCards}
      </div>
    </div>

    <div class="card" style="margin-top:16px">
      <div class="card-head"><h3>任务明细</h3>${projTokChip(p)}
        <span class="sub" title="${esc(p.goal)}">${esc(p.goal)}</span></div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>任务</th><th title="主 Agent 为每一步写下的分工理由（match_reason）">匹配依据</th><th>状态</th><th>Agent</th><th>尝试</th><th>耗时</th><th title="工具调用轮次。token 消耗≈轮次×上下文长度，同一工作量拆成多个小任务可省 50-70%；轮次特别高（>60）的任务适合拆">轮次</th><th title="执行器上报的 token 用量；未上报显示 —">Token</th><th>结论</th></tr></thead>
          <tbody>
            ${tasks.map((t) => {
              // 新任务写 match_reason；旧任务只有 assign_reason（同值兼容字段），
              // 不回退的话升级后历史项目这一列会全空。
              const pl = t.payload || {};
              const reason = String(pl.match_reason || pl.assign_reason || t.match_reason || "");
              const brief = reason ? reason.split("\n")[0] : "—";
              // 主 Agent 的分配在落库时就写进 tasks.agent_id，任务一生成就有归属；
              // 失败重排会清空 agent_id，此时回退到分配结果本身，别显示成「未分配」。
              const assignedTo = String(pl.assigned_agent_name || "");
              const agentLabel = t.agent_id ? agentName(t.agent_id) : (assignedTo || "未分配");
              return `
              <tr ${actAttr("openTask", [t.id])} style="cursor:pointer">
                <td><b style="font-weight:500">${esc(t.title)}</b></td>
                <td class="trunc muted" title="${esc(reason)}" style="max-width:220px">${esc(brief)}</td>
                <td>${tag(t.status)}</td>
                <td class="muted"${assignedTo ? ` title="主 Agent 分配给 ${esc(assignedTo)}"` : ""}>${esc(agentLabel)}</td>
                <td class="mono">${t.attempts}</td>
                <td class="mono muted">${dur(t.latency_ms || 0)}</td>
                <td class="mono${Number(t.rounds) >= 60 ? " hot-rounds" : ""}"
                    title="${Number(t.rounds) >= 60
                      ? `跑了 ${t.rounds} 轮：上下文越跑越长，后段每轮都在重读前面全部内容，建议拆成多个子任务`
                      : `工具调用 ${t.rounds || 0} 轮`}">${t.rounds ? t.rounds : "—"}</td>
                <td class="mono" title="${esc(tokTitle(t))}"
                    style="${t.tokens_known ? "" : "color:var(--muted)"}">${t.tokens_known ? fmtTok(t.tokens_total) : "—"}</td>
                <td class="trunc" title="${esc((t.error || t.output || "").slice(0, 400))}"
                    style="${t.status === "Failed" ? "color:var(--err)" : "color:var(--muted)"}">${esc(((t.status === "Failed" ? t.error : t.output || t.error) || "").split("\n")[0])}</td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>
    </div>`;

  const sigNow = boardSig(nodes, groupKeys, !!failBanner(p, nodes), awaitingConfirm);
  const structuralChange = sigNow !== STATE.lastBoardSig;
  STATE.lastBoardSig = sigNow;

  if (opts.soft && view.firstElementChild && !structuralChange) {
    // 就地合并：元素身份保留 → ::after 旋转光环、左缘蓝条等动画不会被重置
    const tmp = document.createElement("div");
    tmp.innerHTML = boardHtml;
    try {
      morphChildren(view, tmp);
    } catch (e) {
      // 任何意外的对齐异常都不该让看板卡在旧状态：退回整块替换兜底。
      view.innerHTML = boardHtml;
    }
  } else {
    // 结构变了（或首屏）：一次性整块替换，不再走脆弱的索引对齐。
    // 这里直接赋值 boardHtml，不先塞「加载中…」，所以没有白闪。
    view.innerHTML = boardHtml;
  }

  renderHeader();
  requestAnimationFrame(() => { drawWires(); paintRing(done / (total || 1), running / (total || 1)); });
}

async function viewJson(pid, kind) {
  const map = { project: `/api/projects/${pid}`, tasks: `/api/projects/${pid}`, dag: `/api/projects/${pid}/dag` };
  try {
    const data = await api(map[kind]);
    const body = kind === "tasks" ? (data.project?.tasks || data.tasks || []) : data;
    showModal(`<div class="modal-head"><h2>${esc(kind)}.json</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
      <div class="modal-body"><pre class="policy-editor" style="min-height:320px;white-space:pre-wrap">${esc(JSON.stringify(body, null, 2))}</pre></div>
      <div class="modal-foot"><button class="btn" ${actAttr("closeModal")}>关闭</button></div>`, "wide");
  } catch (e) {
    toast(`读取失败：${e.message}`, "err");
  }
}

// ---------------- 交战规则（ROE） ----------------
// ROE 是"授权范围内怎么打"的书面约束，派发任务时由后端强制注入上下文。
// 它属于"每次都要看、偶尔才改"的配置，所以走弹窗而不是常驻页内编辑框。
async function roeModal(pid) {
  let roe = "";
  try {
    const d = await api(`/api/projects/${pid}/roe`);
    roe = d.roe || "";
  } catch (e) {
    toast(`读取交战规则失败：${e.message}`, "err");
    return;
  }
  const p = (STATE.projects || []).find((x) => x.id === pid) || STATE.project || {};
  const targets = (p.targets || []).join(", ") || "未声明";
  showModal(`
    <div class="modal-head"><h2>交战规则（ROE）</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <p class="muted" style="font-size:12px;margin:0 0 10px;line-height:1.8">
        授权范围：<b class="mono">${esc(targets)}</b><br />
        这段文本会在<b>每次派发任务</b>时注入执行上下文；改完立刻对后续任务生效，已经在跑的任务不受影响。<br />
        新建项目用的默认模板在「系统设置 → 交战规则」里改（不会改动已有项目）。
      </p>
      <div class="field">
        <label>规则正文（Markdown）</label>
        <textarea id="roe-text" class="policy-editor" spellcheck="false"
                  placeholder="## 交战规则&#10;- 授权范围：…&#10;- 禁止破坏性操作…">${esc(roe)}</textarea>
        <span class="hint">留空保存＝清空规则（不推荐：等于放弃对执行边界的书面约束）</span>
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn" style="margin-right:auto" title="用系统设置里的默认 ROE 模板，按本项目的授权范围渲染后填入编辑框（覆盖前会确认）" ${actAttr("applyDefaultRoe", [pid])}>套用默认模板</button>
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("saveRoe", [pid])}>保存规则</button>
    </div>`, "wide");
}

async function saveRoe(pid) {
  const roe = val("#roe-text");
  try {
    await api(`/api/projects/${pid}/roe`, { method: "PUT", body: { roe } });
    closeModal();
    toast("交战规则已保存，后续任务按新规则执行");
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

// ---------------- 项目凭据 ----------------
// 后端只回键名（值永不回显）。PUT 是**整体替换**语义，
// 所以这里必须把"本次提交即全集"讲清楚，否则用户加一条就悄悄删掉了其它条。
async function credentialsModal(pid) {
  let keys = [];
  try {
    const d = await api(`/api/projects/${pid}/credentials`);
    keys = Object.keys(d.credentials || {});
  } catch (e) {
    toast(`读取凭据失败：${e.message}`, "err");
    return;
  }
  // 预填已有键名，值留空：用户只填要更新的那几个，其余保持即可（键还在，值为空串）
  const seed = keys.map((k) => `${k}=`).join("\n");
  showModal(`
    <div class="modal-head"><h2>项目凭据</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <p class="muted" style="font-size:12px;margin:0 0 10px;line-height:1.8">
        已配置 <b>${keys.length}</b> 项${keys.length ? `：${keys.map((k) => `<span class="tag mute" style="margin:1px">${esc(k)}</span>`).join("")}` : "（暂无）"}<br />
        凭据值<b>不会回显</b>，执行时由后端注入上下文，不写进日志与事件。
      </p>
      <div class="field">
        <label>凭据（每行一条 <code>键=值</code>）</label>
        <textarea id="cred-text" class="policy-editor" spellcheck="false" style="min-height:150px"
                  placeholder="username=admin&#10;password=…&#10;token=…">${esc(seed)}</textarea>
        <span class="hint">保存会<b>整体覆盖</b>该项目凭据集合：未列出的键会被删除。键名限 60 字符，值限 4000 字符。</span>
      </div>
      <div class="mini-note warn">
        这里填的是"本项目验证用的账号/令牌"。用途仅限本项目，平台会按项目隔离保存。
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("saveCredentials", [pid])}>保存凭据</button>
    </div>`, "wide");
}

async function saveCredentials(pid) {
  const raw = val("#cred-text");
  const credentials = {};
  const blank = [];
  raw.split(/\r?\n/).forEach((line) => {
    if (!line.trim() || line.trim().startsWith("#")) return;
    const at = line.indexOf("=");
    if (at <= 0) return;                       // 没有键的脏行直接跳过，不猜
    const key = line.slice(0, at).trim();
    if (!key) return;
    const value = line.slice(at + 1).trim();
    credentials[key] = value;
    if (!value) blank.push(key);
  });
  const count = Object.keys(credentials).length;
  if (!count) {
    if (!confirm("凭据内容为空，保存会清空该项目的全部凭据。继续？")) return;
  } else if (blank.length) {
    // 键被列出来但值为空：后端是整体替换，这几个键保存后就等于失效。
    // 不弹这一下，用户会以为"我只改了别的，空着的保持原样"。
    if (!confirm(`有 ${blank.length} 个键没有填值：${blank.join("、")}\n\n保存后它们的凭据将被清空（值不回显，无法自动保留）。继续？`)) return;
  }
  try {
    const d = await api(`/api/projects/${pid}/credentials`, { method: "PUT", body: { credentials } });
    closeModal();
    toast(`凭据已保存（${d.count} 项）`);
    if (STATE.route === "tasks") await renderTasks();
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

// 项目级 MCP 授权：勾 Server 决定「主 Agent 规划时能不能看见这些工具」。
// 2026-11-19 用户问「为什么不让 Agent 调用 MCP」—— 查下来是老项目建于功能上线前，
// mcp_servers 为 []，规划提示词里一个字都没提，所以它一次都没调过。这里补可改入口。
async function mcpAuthModal(pid) {
  let d;
  try {
    d = await api(`/api/projects/${pid}/mcp-servers`);
  } catch (e) {
    toast(`读取 MCP 授权失败：${e.message}`, "err");
    return;
  }
  const picked = new Set(d.mcp_servers || []);
  const avail = d.available || [];
  const offline = avail.filter((s) => !s.connected).map((s) => s.name);
  const rows = avail.length ? avail.map((s) => {
    const tip = s.connected
      ? `${s.transport} · 共 ${s.tools} 个工具，Agent 可见 ${s.visible}`
      : `未连接：${s.status || "Burp / MCP 插件可能没启动"}`;
    return `
      <label class="np-mcp-item${s.connected ? "" : " bad"}" title="${esc(tip)}">
        <input type="checkbox" class="pa-mcp-check" value="${esc(s.name)}"${picked.has(s.name) ? " checked" : ""} />
        <span class="np-mcp-name">${esc(s.name)}</span>
        <span class="np-mcp-n">${s.connected ? `${s.visible}/${s.tools}` : "离线"}</span>
      </label>`;
  }).join("")
    : `<div class="empty">还没有接入 MCP Server，先去左侧「MCP 工具网关」添加一个。</div>`;
  showModal(`
    <div class="modal-head"><h2>MCP 授权</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <p class="muted" style="font-size:12px;margin:0 0 10px;line-height:1.8">
        勾上 → 主 Agent 规划时会看见该 Server 的工具（已按白名单过滤，数字见上），
        它才可能自己排进计划去调用。<br />
        不勾 → 它完全不知道有这些工具。<b>工具没被禁用</b>：手动建任务把 capability 写成
        <code>mcp:server:tool</code> 照样能执行，仍要过黑名单与风险审批。
      </p>
      <div class="np-mcp-list">${rows}</div>
      ${offline.length ? `<div class="mini-note warn" style="margin-top:10px">
        ${offline.map(esc).join("、")} 当前<b>连不上</b> —— 先把 Burp 打开、确认 BurpMCP-Ultra
        正在监听，再回「MCP 工具」页点刷新（平台也会每分钟自动重试一次）。<br />
        现在勾选仍然有效：等它连上，下一次规划就能看见工具。
      </div>` : ""}
      <div class="mini-note warn">
        改动只影响<b>下一次规划</b>。已经派发出去的任务不会追溯修改 ——
        项目跑完了要重新规划（或新建项目）才生效。
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("saveProjectMcp", [pid])}>保存授权</button>
    </div>`, "wide");
}

async function saveProjectMcp(pid) {
  const names = [...document.querySelectorAll(".pa-mcp-check:checked")]
    .map((el) => el.value).filter(Boolean);
  try {
    const d = await api(`/api/projects/${pid}/mcp-servers`,
      { method: "PUT", body: { mcp_servers: names } });
    closeModal();
    toast(names.length
      ? `已授权 ${d.count} 个 Server（下次规划生效）`
      : "已取消全部 MCP 授权");
    if (STATE.route === "tasks") await renderTasks();
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

function toggleFlow() {
  STATE.boardPaused = !STATE.boardPaused;
  const svg = $("#wires");
  if (svg) svg.classList.toggle("paused", STATE.boardPaused);
  const btn = $("#btnFlow");
  if (btn) {
    btn.classList.toggle("active", !STATE.boardPaused);
    btn.innerHTML = `<span class="ic">${ico(STATE.boardPaused ? "play" : "pause", 12)}</span><span>${STATE.boardPaused ? "恢复动效" : "暂停动效"}</span>`;
  }
}

// 整合进度环：done 实心弧 + 运行中浅色弧，数值变化时按当前值插值过渡
const CIRC = 2 * Math.PI * 30;
const RING = { key: null, d: 0, r: 0, raf: 0 };

function ringPrev(key) {
  if (RING.key !== key) { RING.key = key; RING.d = 0; RING.r = 0; }
  return { d: RING.d, r: RING.r };
}

const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// 满格时改用实线（dasharray:none），否则首尾圆头会在 12 点位置留一道浅缝
function arcDash(frac) {
  if (frac >= 0.9995) return "none";
  return `${(CIRC * Math.max(0, frac)).toFixed(2)} ${CIRC.toFixed(2)}`;
}
function arcCap(frac) {
  if (frac >= 0.9995) return "butt";
  return CIRC * frac < 2 ? "butt" : "round";
}

