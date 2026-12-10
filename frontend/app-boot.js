/* app-boot.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
function setMemoryKind(k) { STATE.memoryKind = k; renderMemory(); }

function memoryModal() {
  showModal(`
    <div class="modal-head"><h2>写入系统记忆</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="field"><label>标题</label><input id="mm-title" placeholder="例如：本项目禁止对生产域名做主动扫描" /></div>
      <div class="field"><label>内容</label><textarea id="mm-content" placeholder="具体规则、适用条件"></textarea></div>
      <div class="field"><label>类型</label><select id="mm-kind">
        <option value="system">系统记忆</option><option value="project">项目记忆</option>
        <option value="experience">经验记忆</option><option value="agent">Agent 记忆</option></select></div>
    </div>
    <div class="modal-foot"><button class="btn" ${actAttr("closeModal")}>取消</button>
    <button class="btn primary" ${actAttr("saveMemory")}>提交</button></div>`);
}

async function saveMemory() {
  const title = $("#mm-title").value.trim();
  const content = $("#mm-content").value.trim();
  if (!title) { toast("标题必填", "warn"); return; }
  try {
    await api("/api/memories", { method: "POST", body: { title, content, kind: $("#mm-kind").value } });
    closeModal(); toast("已写入（待审核）"); renderMemory();
  } catch (e) {
    // 未捕获的 async 异常会静默丢在控制台：用户只看到“点了没反应”
    toast(`写入失败：${e.message || e}`, "err");
  }
}

async function decideApproval(id, approve) {
  try {
    await api(`/api/approvals/${id}/decide`, { method: "POST", body: { approve } });
    toast(approve ? "已批准，任务恢复执行" : "已驳回", approve ? "ok" : "warn");
    renderSecurity();
    setTimeout(refresh, 600);
  } catch (e) {
    toast(`裁决失败：${e.message || e}`, "err");
  }
}

// 设置控件已迁到 app-settings.js（set-tpl / set-plan-confirm 等），
// 旧版 #set-workers / #set-timeout / #theme-select / #font-size 在当前 HTML 里
// 早已不存在。这里只提交「真实存在」的控件，从不存在的节点不再构造空值覆盖后端。
async function saveSettings() {
  const put = (id, key) => {
    const el = $(id);
    return el ? { [key]: el.value } : null;
  };
  const body = Object.assign({},
    put("#set-tpl", "report.default_template"),
    put("#set-plan-confirm", "orchestrator.plan_confirm"),
  );
  const keys = Object.keys(body);
  if (!keys.length) {
    toast("当前页没有可保存的设置项", "warn");
    return;
  }
  try {
    await api("/api/settings", { method: "PUT", body });
    toast("配置已保存（并发数在下个调度周期生效）");
    await renderSettings();
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}
// 300ms 防抖：连续 change 只落最后一次，避免把输入序列打成多个 PUT。
// 不覆盖 saveSettings 函数本身（全局覆盖太隐晦），而是显式导出一个包装版，
// 由 app-core.js 的 ACTIONS 表注册成 saveSettingsDebounced。
const saveSettingsDebounced = window.UiKit ? UiKit.debounce(saveSettings, 300) : saveSettings;

// ---------------- 路由 ----------------
// 渲染代际：异步视图在 await 之后用它确认「自己仍是当前这一屏」，
// 否则慢请求返回时会把用户已经切走的页面又盖回去。
let renderGen = 0;
let routeGen = 0;
const staleRender = (gen) => gen !== renderGen;

// 攻击图 / 主 Agent 会话现在是项目子视图：从项目工具条进来时 STATE.project 已有值，
// 但书签、刷新、直接改 hash 这类深链会绕过项目页，组件会落到「先选一个项目」的空态。
// 渲染前补一次项目加载即可 —— 有项目就沿用，没项目就保持组件自己的空态。
async function renderProjectSubView(render) {
  if (!STATE.project || !STATE.project.id) {
    try { await loadProjects(); } catch (e) { /* 没项目也让子视图显示自己的空态 */ }
  }
  render();
}

const VIEWS = {
  dashboard: renderDashboard,
  tasks: renderTasks,
  graph: () => renderProjectSubView(() => window.AttackGraph.render()),
  flow: () => renderProjectSubView(() => window.TaskFlow.render()),
  collab: () => window.CollabStage.render(),
  agents: renderAgents,
  chat: () => renderProjectSubView(() => window.MasterChat.render()),
  memory: renderMemory,
  security: renderSecurity,
  reports: renderReports,
  assets: renderAssets,
  mcp: renderMcpPage,
  traces: renderTraces,
  stats: renderToolStats,
  templates: renderTemplates,
  bridges: renderBridgeHealth,
  conversation: renderConversation,
  settings: renderSettings,
};

/**
 * 视图切换的入场动画 + 骨架屏 + 滚动显现（2026-11-06）
 * ──────────────────────────────────────────────────────────────────────
 * 三条都要有「JS 挂了也不能让界面残废」的兜底：
 *
 * 1. 视图入场：靠 MutationObserver 监听 #view 内容变化，且只在 hashchange
 *    之后的那一次触发。不能用 innerHTML 赋值时统一加 —— 那有十来处赋值点，
 *    逐个改一遍等于给自己埋十几颗雷，而且 SSE 刷新也会走那些路径。
 *
 * 2. 骨架屏：只在 #view 完全空白时注入（首次加载）。已有内容绝不覆盖，
 *    否则闪一下比不显示更糟。
 *
 * 3. 滚动显现：**.reveal 这个 class 由 JS 加，不写死在 HTML 里**。
 *    CSS 里 `.reveal { opacity: 0 }`，如果 HTML 预先写死而 JS 又没跑起来，
 *    元素会永远不可见。反过来的顺序才对：JS 先确认要观察，再加这个 class。
 */

const SKELETON_HTML = `
  <div style="padding:18px 4px">
    <div class="skel skel-line w40" style="height:20px"></div>
    <div class="skel skel-line w60" style="margin-top:14px"></div>
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-top:22px">
      <div><div class="skel skel-card"></div><div class="skel skel-card"></div></div>
      <div><div class="skel" style="height:190px"></div></div>
      <div><div class="skel skel-card"></div><div class="skel skel-card"></div></div>
    </div>
  </div>`;

let _pendingViewIn = false;

window.addEventListener("hashchange", () => { _pendingViewIn = true; });

function initViewAnimation() {
  const view = document.getElementById("view");
  if (!view || typeof MutationObserver === "undefined") return;

  new MutationObserver(() => {
    if (!_pendingViewIn) return;      // SSE 刷新不带这个标记，直接跳过
    _pendingViewIn = false;
    view.classList.remove("view-in");
    void view.offsetWidth;            // 强制 reflow，让同名动画能重播
    view.classList.add("view-in");
    // 动画只播一次，播完摘掉，避免影响后续的 transform / hover
    setTimeout(() => view.classList.remove("view-in"), 480);
    // 滚动显现跟着路由切换走一次；SSE 刷新不会走到这里（_pendingViewIn 已置 false）
    requestAnimationFrame(initReveal);
  }).observe(view, { childList: true });
}

/**
 * 滚动/视口进入时淡入。
 * 只观察指定的容器（结果是少量卡片），不撒到全站 —— 观察得越多越容易掉帧。
 */
function initReveal() {
  if (typeof IntersectionObserver === "undefined" || REDUCED_MOTION) return;
  // 只挑**不参与 SSE 重建**的静态容器。画布里的 .res / .node 每次推送都重建，
  // 一旦重新加上 .reveal（opacity:0）就会闪一下 —— 那比不做滚动显现更糟。
  const targets = document.querySelectorAll("#view .panel, #view .settings-card, #view .card-block");
  if (!targets.length) return;
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      e.target.classList.add("revealed");
      io.unobserve(e.target);
    }
  }, { rootMargin: "0px 0px -8% 0px", threshold: 0.05 });

  targets.forEach((el) => {
    // 先加 .reveal 再观察：万一 IO 没回调，下面的兜底会把它救回来
    el.classList.add("reveal");
    io.observe(el);
  });

  // 兜底：1.2 秒后仍未显现的，无条件显示。
  // 宁可放弃动画，也不能让内容卡在 opacity:0 里 —— 那是真的"白屏 bug"。
  setTimeout(() => {
    document.querySelectorAll(".reveal:not(.revealed)").forEach((el) => el.classList.add("revealed"));
  }, 1200);
}

async function route() {
  // 首次加载：视图区还是空的时候先铺骨架，别让用户对着一片白。
  // 只在**完全空白**时注入 —— 已有内容绝不覆盖（覆盖会闪一下，比不显示更糟）。
  const _viewEl = document.getElementById("view");
  if (_viewEl && !_viewEl.innerHTML.trim()) _viewEl.innerHTML = SKELETON_HTML;

  const my = ++routeGen;
  const raw = location.hash.replace(/^#\/?/, "") || "dashboard";
  const [hash, param] = raw.split("/");
  STATE.route = VIEWS[hash] ? hash : "dashboard";
  // 支持 #/settings/policy 这类深链直接落到指定标签；
  if (STATE.route === "settings" && param &&
      [...SETTINGS_TABS_BASE, ...SETTINGS_TABS_LEGACY].some(([id]) => id === param)) {
    STATE.settingsTab = param;
  }
  setActiveNav();
  renderHeader();
  try {
    await VIEWS[STATE.route]();
    if (my !== routeGen) return;   // 等待期间又切了路由：深链/标题交给新的一轮
    renderHeader();
    // 支持 #/reports/<id> 深链直接打开某份报告
    if (STATE.route === "reports" && param) openReport(param);
    if (STATE.route === "tasks" && param) openTask(param);
  } catch (err) {
    if (my !== routeGen) return;
    $("#view").innerHTML = `<div class="card"><div class="empty">加载失败：${esc(err.message)}</div></div>`;
  }
}

let refreshTimer = null;

/** 当前页有正在编辑的控件时，SSE 刷新不要整页重绘。
 * 典型：Agent 池的接入表单、日志筛选框、任何 focus 在 #view 内的输入控件。
 * 以前 SSE 一推就重绘，用户填到一半的名字会消失。 */
function viewBusyForRefresh() {
  const view = $("#view");
  if (!view) return false;
  if (view.querySelector(".cat-form:not([hidden])")) return true;
  const active = document.activeElement;
  if (!active || active === document.body) return false;
  if (!view.contains(active)) return false;
  const tag = String(active.tagName || "").toUpperCase();
  return ["INPUT", "TEXTAREA", "SELECT"].includes(tag) || active.isContentEditable === true;
}

// 集合会话软刷新：保住滚动位置与展开的 <details>，只换内容。
async function refreshConversationSoft() {
  const box = $("#view");
  const scrollTop = box ? box.scrollTop : 0;
  const openIdx = box
    ? [...box.querySelectorAll("details")].map((d, i) => (d.open ? i : -1)).filter((i) => i >= 0)
    : [];
  await renderConversation();
  const after = $("#view");
  if (!after) return;
  after.scrollTop = scrollTop;
  [...after.querySelectorAll("details")].forEach((d, i) => { d.open = openIdx.includes(i); });
}
// 已排队的刷新是「急」还是「慢」。
//
// 一次操作会同时从两条路触发刷新：SSE 推送（按事件类型分流）和动作函数
// 自己补的那一次 refresh()。两条路谁后到谁生效 —— 早先就是后到的那次
// 无参 refresh() 把 SSE 排好的 60ms 清掉、改成 900ms，实测点「重排」
// 要 944ms 界面才动。所以刷新优先级只升不降：已排了急的，慢的不能再顶掉。
let refreshPending = null; // null | "slow" | "instant"
let refreshFails = 0;      // 连续刷新失败计数（用于低频告警，成功后清零）

function refresh(immediate = false) {
  if (refreshPending === "instant" && !immediate) return; // 不能被降级
  clearTimeout(refreshTimer);
  refreshPending = immediate ? "instant" : "slow";
  refreshTimer = setTimeout(async () => {
    refreshPending = null; // 定时器已消耗：后续调用重新参与优先级比较
    // 拖拽进行中不重绘：整块 innerHTML 被替换会把正在拖的元素连同拖拽会话一起干掉
    if (DRAG.id) { refresh(); return; }
    try {
      await loadOverview();
      // 拖拽可能是在 loadOverview 期间才开始的：这时再重绘会把拖拽源元素整个换掉
      if (DRAG.id) { refresh(); return; }
      if (STATE.route === "tasks") {
        // 画布走 soft：SSE 推送只就地打补丁，不清空、不整块替换 → 不闪
        await renderTasks({ soft: true });
        renderHeader();
      } else if (STATE.route === "memory") {
        // 记忆中心同样走 soft：保住勾选框与卡片 DOM 身份
        await renderMemory({ soft: true });
        renderHeader();
      } else if (STATE.route === "reports") {
        // 报告中心同样走 soft：表格行与勾选框 DOM 身份保留
        await renderReports({ soft: true });
        renderHeader();
      } else if (STATE.route === "assets") {
        // 资产页：SSE 来了就重读当前选中项目。soft 不先清空 #view，
        // 也不会把 tab / 筛选关键词 / 展开行重置掉。
        if (STATE.ASSET_PICK_PID) await loadAssetsIntoView(STATE.ASSET_PICK_PID, { soft: true });
        else await renderAssets();
        renderHeader();
      } else if (STATE.route === "graph") {
        // 图有自己的 diff 逻辑：只更新变化节点的坐标与状态，不整块重建
        if (window.AttackGraph) window.AttackGraph.tick();
        renderHeader();
      } else if (STATE.route === "flow") {
        // 流程图读的是 STATE.dag：不先重拉项目，跑得再勤也只是把旧快照
        // 重画一遍（任务状态永远差一拍）。
        try { await loadProjects(); } catch (e) { /* 拉不到就画旧快照 */ }
        if (window.TaskFlow) window.TaskFlow.tick();
        renderHeader();
      } else if (STATE.route === "collab") {
        // 协同指挥台同理：先重拉项目（任务状态/执行者会变），再走 tick 就地面标
        try { await loadProjects(); } catch (e) { /* 拉不到就画旧快照 */ }
        if (window.CollabStage) window.CollabStage.tick();
        renderHeader();
      } else if (STATE.route === "security") {
        await renderSecurity();
        renderHeader();
      } else if (STATE.route === "agents") {
        // 正在填表/改配置时不要整页重绘：把输入框冲掉等于让用户白填。
        if (!viewBusyForRefresh()) {
          await renderAgents();
          renderHeader();
        }
      } else if (STATE.route === "conversation") {
        await refreshConversationSoft();
        renderHeader();
      } else if (STATE.route === "dashboard") {
        renderDashboard();
      }
      // 有任务弹窗开着时，顺手把弹窗也跟上（只在状态变化时重画）
      await refreshOpenTask();
      refreshFails = 0;     // 本轮成功：清零连续失败计数
    } catch (e) {
      // 静默避免刷屏，但不能永远静默：连续失败 5 次 toast 一次，
      // 否则后端 404/断供时用户只看到冻结的界面而无从知晓（2026-12-02 评审）。
      refreshFails += 1;
      if (refreshFails === 5 || (refreshFails > 5 && refreshFails % 10 === 0)) {
        toast(`界面刷新连续失败 ${refreshFails} 次：${e.message || e}`, "err");
      }
    }
  // 900ms：一轮任务会连着冒出「重排队/派发/匹配/开始」好几个事件，
  // 420ms 合并不完，整页会被反复重建（表现为闪）。主动操作走 60ms 不受影响。
  }, immediate ? 60 : 900);
}

// ---------------- SSE ----------------
const BOOT_AT = Date.now();
const SEEN = new Set();
let es = null;
let retry = 1000;
let streamFails = 0;
// 断线续传锚点：浏览器 EventSource 自己重连会带 Last-Event-ID，但这里
// onerror 里显式 `es.close()` 后重新 `new EventSource()`，那个头就不会再发了。
// 自己记住最后一条的 id，用 ?after_id= 传回去，断线期间的缺口才能补齐。
let lastEventId = 0;
function connectStream() {
  if (es) es.close();
  es = new EventSource("/api/events/stream"
    + (lastEventId > 0 ? `?after_id=${encodeURIComponent(lastEventId)}` : ""));
  // 后端每 15s 推一条命名事件 `ping`（不是注释行）。不监听它，
  // StreamState.lastEventAt 就会一直停在旧值 → 20s 后误判“SSE 断了”，
  // 又开回高频轮询（双写）。
  es.addEventListener("ping", () => {
    if (window.UiKit && UiKit.StreamState) UiKit.StreamState.lastEventAt = Date.now();
  });
  es.onopen = () => {
    $("#connState").textContent = "SSE 已连接 · 实时";
    $("#connState").className = "conn online";
    retry = 1000;
    streamFails = 0;
    // SSE 活着就不需要高频兜底轮询：通知 ui-kit 收起轮询。
    if (window.UiKit && UiKit.StreamState) {
      UiKit.StreamState.connected = true;
      UiKit.StreamState.lastEventAt = Date.now();
    }
  };
  es.onerror = () => {
    $("#connState").textContent = "SSE 断开，重连中…";
    $("#connState").className = "conn offline";
    es.close();
    streamFails += 1;
    if (window.UiKit && UiKit.StreamState) UiKit.StreamState.connected = false;
    setTimeout(connectStream, retry);
    retry = Math.min(retry * 1.8, 8000);
  };
  es.onmessage = (evt) => {
    let data;
    try { data = JSON.parse(evt.data); } catch (e) { return; }
    if (window.UiKit && UiKit.StreamState) UiKit.StreamState.lastEventAt = Date.now();
    // 记下 id 供下一次 after_id 续传（心跳事件不带 id，不改它）
    const _eid = Number(data.id || evt.lastEventId || 0);
    if (_eid > 0) lastEventId = Math.max(lastEventId, _eid);
    if (data.type === "stream.open") return;
    // 连接建立时服务端会回放历史事件：只入列，不弹提示，避免重连后刷屏
    const replay = data.ts ? new Date(data.ts).getTime() < BOOT_AT : true;
    if (SEEN.has(data.id)) return;
    SEEN.add(data.id);
    // 固定容量环形淘汰：clear() 会让重连瞬间的历史事件重复入列，改成淘汰最旧的。
    if (SEEN.size > 600) SEEN.delete(SEEN.values().next().value);
    STATE.events.push(data);
    if (STATE.events.length > 400) STATE.events.shift();

    // 协同指挥台：把同一条事件直接变成画布上的双向光束（派发/回传/审批）
    if (!replay && STATE.route === "collab" && window.CollabStage && window.CollabStage.onEvent) {
      try { window.CollabStage.onEvent(data); } catch (e) { /* 动效失败不能影响主流程 */ }
    }

    // 主 Agent 思考流：直接贴进面板，不触发整页重绘（否则会打断滚动）
    if (data.type === "master.thinking_start") {
      STATE.thinking = "";
      STATE.thinkMode = (data.payload || {}).mode || "heuristic";
      paintThinking();
      return;
    }
    if (data.type === "master.thinking") {
      STATE.thinking = String((data.payload || {}).text || "");
      paintThinking();
      return;
    }
    if (data.type === "master.thinking_done") {
      paintThinking();
      return;
    }

    if (!replay) {
      if (data.level === "error") toast(data.message, "err");
      else if (data.type === "approval.requested") toast(data.message, "warn");
    }
    // 派发 / 领取 / 重排这类事件直接改看板上的「谁在做」，攒 900ms 会让人觉得
    // 「任务分完了但界面没动，得手动刷新」—— 那句反馈的真实来源就在这里：
    // 事件不是没发，是被合并到下一个 900ms 窗口里，和「需要刷新」体感一样。
    refresh(isInstantEvent(data.type));
  };
}

// 哪些事件可以慢慢刷。
//
// 早先这里是「即时事件白名单」，结果漏一个就复现一次「得手动刷新」：
// 手动重排发的 task.retry_manual 不在名单里，点了重排要等 900ms 才动。
// 白名单的错误方向是「新事件默认慢」，而调度类事件恰恰最怕慢 —— 改成
// 黑名单：只有累积型内容（记忆、报告、配置、审批记录）走 900ms，
// 其余一律 60ms 合并即时重绘。以后新增 task.* / agent.* 事件不用再改这里。
const SLOW_EVENT_PREFIXES = [
  "memory.", "report.", "settings.", "mcp.", "policy.",
];
function isInstantEvent(type) {
  const t = String(type || "");
  // 思考流在上面已 return，不会走到这里
  return !SLOW_EVENT_PREFIXES.some((p) => t.startsWith(p));
}

let _thinkWriter = null;
function paintThinking() {
  const box = $("#thinkBox");
  if (!box) return;
  const text = STATE.thinking;
  const idle = $("#thinkIdle");
  const body = $("#thinkText");
  // 打字机式呈现：文本到达后逐字显示，而不是整块蹦出。
  // 若后端未来改推真正的 delta 事件，只需调 _thinkWriter.append(delta) 即可。
  if (body && window.UiKit && UiKit.createTypewriter) {
    if (!_thinkWriter || _thinkWriter._el !== body) {
      _thinkWriter = UiKit.createTypewriter(body, { speed: 8 });
      _thinkWriter._el = body;
    }
    // sync 内部用 target（期望文本）比较，而非 el.textContent（打字中间态）：
    // 既能正确清空（text="" → set），又避免打到一半时重复追加。
    _thinkWriter.sync(text);
  } else if (body) body.textContent = text;
  if (idle) idle.style.display = text ? "none" : "";
  box.classList.toggle("live", !!text);
  const meta = $("#thinkMeta");
  if (meta) meta.textContent = text ? `${text.length} 字符 · ${STATE.thinkMode === "llm" ? "模型流式" : "启发式"}` : "";
  if (text && box.dataset.follow !== "0") box.scrollTop = box.scrollHeight;
}

// ---------------- 启动 ----------------
async function loadIdentity() {
  try {
    const me = await api("/api/auth/me");
    STATE.identity = me.user || null;
    const el = $("#chipIdentity");
    if (!el) return;
    el.innerHTML = `<i class="dot warn"></i><span>本地 · 免令牌</span>`;
    el.title = "单机模式：不校验 Token，任何本机请求都以 admin 身份执行；拦截靠策略、审批与审计";
  } catch (e) { /* 身份只是展示，取不到不影响使用 */ }
}

async function boot() {
  paintIcons();
  paintThemeButton();    // 首屏主题已由 index.html 定好，这里只把按钮图标对上
  initViewAnimation();   // 先绑 #view 的观察，首次 route 才有机会播入场
  $("#btnNewProject").addEventListener("click", newProjectModal);
  // 带输入表单的弹窗（新建项目 / 注册 Agent / 交战规则 / 凭据 / 写入记忆…）
  // 点遮罩误触会一次清空已填内容，这类弹窗只保留 × / 取消 / Esc 三个明确出口。
  // 只读查看类弹窗没有 .field 表单字段，仍可点遮罩快速关闭。
  // 只有「新建项目」禁止点遮罩关闭（填了名称/目标/范围，误触代价太大）；
  // 其余弹窗保持点外面即关的快捷，不做一刀切。
  $("#modalWrap").addEventListener("click", (e) => {
    if (e.target.id !== "modalWrap") return;
    if ($("#modal").classList.contains("keep-open")) return;
    closeModal();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
  // Ctrl+Shift+L 切主题：三个键同时按，不会和输入框里的正常打字冲突
  document.addEventListener("keydown", (e) => {
    if (!e.ctrlKey || !e.shiftKey || e.altKey) return;
    if (String(e.key || "").toLowerCase() !== "l") return;
    e.preventDefault();
    toggleTheme();
  });
  // Agent 卡片按钮：事件委托，名字不落进内联 onclick
  $("#view").addEventListener("click", onAgentAction);
  window.addEventListener("hashchange", route);
  try { await loadOverview(); } catch (e) { toast("后端未就绪", "err"); }
  await loadIdentity();
  await ensureReports(true);
  await ensureTemplates(true);
  setNavCounts();
  // 首次加载没有 hashchange 事件，但入场动画一样该播 —— 手动置位，
  // 让 #view 填充内容时 MutationObserver 认作一次"视图切换"。
  _pendingViewIn = true;
  await route();
  // ?nostream=1 用于自动化截图/离线诊断：跳过 SSE，避免长连接影响页面完成判定
  if (!new URLSearchParams(location.search).has("nostream")) connectStream();
  // 兜底轮询统一入口：页面在后台、正在拖拽、以及 SSE 存活期间都不跑。
  // 以前 dashboard/tasks 各自挂了 3s/5s/15s 三个定时器，与 SSE 推送双写：
  // 一次派发能触发 4 个接口 × 好几轮。现在只留一个 tick，按需决定跑不跑。
  let _lastTasksPoll = 0;
  let _lastOverviewPoll = 0;
  setInterval(async () => {
    if (document.hidden || DRAG.id) return;   // 后台/拖拽：什么都不做
    const st = window.UiKit && window.UiKit.StreamState;
    const sseAlive = !!(st && st.connected && (Date.now() - st.lastEventAt < 20000));
    const now = Date.now();
    if (STATE.route === "tasks") {
      // SSE 正常：15s 一次低频对账（防「推送漏了但连接还在」）；
      // SSE 断了：3s 一次快速兜底。
      if (sseAlive ? (now - _lastTasksPoll < 15000) : (now - _lastTasksPoll < 3000)) return;
      _lastTasksPoll = now;
      try {
        await loadOverview();
        await renderTasks({ soft: true });
        renderHeader();
      } catch (e) {}
      return;
    }
    if (STATE.route === "dashboard" || STATE.route === "conversation") {
      if (sseAlive) return;                   // 这两个页保持「完全由推送驱动」
      if (now - _lastOverviewPoll < 5000) return;
      _lastOverviewPoll = now;
      try {
        await loadOverview();
        if (STATE.route === "dashboard") renderDashboard();
      } catch (e) {}
    }
  }, 3000);
}

window.addEventListener("DOMContentLoaded", boot);
