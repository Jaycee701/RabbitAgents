/* app-reports.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
let _repAt = 0;
async function ensureReports(force = false) {
  if (!force && (STATE.reports || []).length && Date.now() - _repAt < 5000) return;
  try {
    const d = await api("/api/reports");
    STATE.reports = d.reports || [];
    _repAt = Date.now();
  } catch (e) { /* 报告列表只是展示，取不到不阻塞画布 */ }
}

// 模板列表是报告弹窗与「配额与报告」页的下拉数据源。
// 只靠 renderReports() 填充的话，从任务画布直接打开报告、或深链进设置-配额时下拉是空的。
let _tplAt = 0;
async function ensureTemplates(force = false) {
  if (!force && (STATE.templates || []).length && Date.now() - _tplAt < 60000) return;
  try {
    const d = await api("/api/templates");
    STATE.templates = d.templates || [];
    _tplAt = Date.now();
  } catch (e) { /* 模板只是下拉选项，取不到不影响主流程 */ }
}

let _DEG = { in: {}, out: {} };
function degreeOf(id) {
  return `依赖 ${_DEG.in[id] || 0} · 下游 ${_DEG.out[id] || 0}`;
}

function nodeHtml(n) {
  const [label, cls, kind] = statusMeta(n.status);
  const agent = n.agent || "未派发";
  const foot = n.error ? String(n.error).split("\n")[0] : `${degreeOf(n.id)} · 尝试 ${n.attempts ?? 1}`;
  // token 只在「确实有数」时进脚注：没上报的任务塞一句「未上报」会把卡面挤满，
  // 而未上报本身就是常态（dsh / pi 都不报用量），没必要每张卡都提醒一遍。
  // 想知道具体多少，点开任务弹窗有完整的输入/输出/缓存拆分。
  const tok = n.tokens_known
    ? `<span class="tok" title="${esc(tokTitle(n))}">${ico("cpu", 11)}${fmtTok(n.tokens_total)} tok</span>`
    : "";
  const extra = [kind ? `s-${kind}` : "", n.status === "Completed" ? "done" : "", ACTIVE_STATES.includes(n.status) ? "running" : "", n.status === "Failed" ? "failed" : ""].join(" ");
  // lane 标记：多 Agent 协同时「第几路」。没有 lane 的节点不显示，避免普通任务也挂个徽标。
  const laneBadge = n.lane
    ? `<span class="lane-badge" title="并行分工：第 ${n.lane} 路${n.lane_label ? " · " + esc(n.lane_label) : ""}">${ico("branch", 10)}L${n.lane}</span>`
    : "";
  // 删除入口：只对终态任务显示。运行中的任务后端也会拒绝，
  // 但界面上就不给这个按钮，省得用户点了才知道不行。
  const canDelete = ["Completed", "Failed", "Cancelled", "Partially Completed"].includes(n.status);
  const delBtn = canDelete
    ? `<button class="node-del" ${actAttr("askDeleteTask", [n.id, n.title])}
         title="删除这个任务（依赖会自动转接给上游）" aria-label="删除任务">${ico("trash", 12)}</button>`
    : "";

  return `<div class="node ${extra}" data-node="${n.id}" ${actAttr("openTask", [n.id])} title="${esc(n.title)} · ${esc(agent)}">
    <span class="ph" style="${tintStyle(agent)}">${esc(String(agent).slice(0, 1))}</span>
    <div class="bd">
      <div class="ttl"><span class="nm">${esc(n.title)}</span>${laneBadge}<span class="st ${cls}"><i></i>${esc(label)}</span>${delBtn}</div>
      <div class="sub">${esc(agent)}</div>
      <div class="foot">${ico("branch", 11)}<span>${esc(foot)}</span>${tok}</div>
    </div>
    <span class="port"></span>
    <svg class="node-ring" aria-hidden="true">
      <rect class="ring-base" x="0" y="0" width="100%" height="100%" rx="10" ry="10"></rect>
      <rect class="ring-dash" x="0" y="0" width="100%" height="100%" rx="10" ry="10" pathLength="100"></rect>
    </svg>
  </div>`;
}

function resCard({ icon, title, pin, sub, rows = [], foot = "", bin = "", act = null }) {
  // rows 可以是对象数组（带 drag= 报告id 时该行可拖拽），也可以直接是 HTML 片段
  // act 形如 ["openReport", [id]]，统一渲染成 data-act/data-args，避免内联 handler。
  // 卡片级 act：整张卡可点开（资产卡用它打开「已发现了什么」）。
  // 行自己的 data-act 更靠近点击点，closest 会先命中它，不会双触发。
  const body = typeof rows === "string"
    ? rows
    : rows.map((r) => `<div class="res-row${r.drag ? " grab" : ""}"
        ${r.drag ? `draggable="true" data-drag-id="${esc(r.drag)}" data-drag-from="list"` : ""}
        ${r.act ? actAttr(r.act[0], r.act[1] || []) : ""}>
      <span class="ic">${ico(r.icon || "file", 13)}</span>
      <span class="nm">${esc(r.name)}</span>
      <span class="ex">${esc(r.tag || "")}</span>
    </div>`).join("");
  const list = `<div class="res-list" ${bin ? `id="repList" data-drop="restore"` : ""}>${body}</div>`;
  return `<div class="res${act ? " clickable" : ""}" ${act ? actAttr(act[0], act[1] || []) : ""}>
    <div class="res-head"><span class="ic">${ico(icon, 18)}</span><b>${esc(title)}</b>${pin ? `<span class="pin">${esc(pin)}</span>` : ""}</div>
    <div class="res-sub">${esc(sub)}</div>
    ${list}
    ${bin}
    ${foot ? `<div class="res-foot">${ico("pause", 11)}<span>${foot}</span></div>` : ""}
  </div>`;
}

/** 失败与阻塞汇总条：把「为什么失败」摆到看板最上面。
 *
 *  早先失败原因只藏在任务弹窗的 kv 列表里 —— 用户得先知道哪个任务失败了、
 *  再逐个点开，才看得到一句原因。于是「失败了为什么不能自动重发」根本无从回答：
 *  连失败原因都要翻两层才看得见。
 *
 *  现在把失败节点抽出来，一行一条：任务名 / 原因首行（完整原因进 title）/
 *  详情 / 重排。外部条件恢复后（桥重新起来、网络通了），一条
 *  「全部重新排队」就能让整批接着跑，不用逐个点。
 */
function failBanner(p, nodes) {
  const failed = nodes.filter((n) => n.status === "Failed");
  if (!failed.length) return "";
  const blocked = nodes.filter((n) => n.status === "Blocked");
  const rows = failed.slice(0, 6).map((n) => {
    const why = (n.error || "未记录失败原因").split("\n")[0];
    return `<div class="fail-row">
      <span class="nm" title="${esc(n.title)}">${esc(n.title)}</span>
      <span class="why" title="${esc(n.error || "")}">${esc(why)}</span>
      <button class="btn small" ${actAttr("openTask", [n.id])}>详情</button>
      <button class="btn small" ${actAttr("retryTask", [n.id])}>重排</button>
    </div>`;
  }).join("");
  return `<div class="card fail-banner">
    <div class="card-head">
      <h3>${failed.length} 个任务失败${blocked.length ? ` · ${blocked.length} 个阻塞` : ""}</h3>
      <span class="sub">原因逐条列出，悬停看完整说明</span>
      <span class="spacer"></span>
      <button class="btn small" ${actAttr("retryFailed", [p.id])}>全部重新排队</button>
    </div>
    <div class="card-body">
      ${rows}
      ${failed.length > 6 ? `<div class="fail-more">还有 ${failed.length - 6} 个，见下方任务明细</div>` : ""}
    </div>
  </div>`;
}

/** 资产覆盖与推进链卡片。
 *  数据来自 /api/projects/{id}/assets 与 /todolist，看板上就能看到
 *  「这个目标测到了多少资产」与「什么卡住了」。
 *
 *  这里原来只显示一行「资产 12 个」的计数：看得出有几条，看不出是什么。
 *  用户的问题很直接 —— 「这里可以点开查看已经发现的东西吗」。
 *  现在整张卡点开就是资产 / 发现浏览器，每行按类型也能直接钻进去。 */
function assetCard(p) {
  const cov = STATE.assetCoverage || {};
  const chain = STATE.todoItems || [];
  const byKind = cov.by_kind || {};
  const kinds = ASSET_KIND_ORDER.filter((k) => byKind[k]);
  const rows = kinds.slice(0, 6).map((k) => {
    const [label] = assetKindMeta(k);
    return {
      icon: assetKindMeta(k)[1], name: label, tag: `${byKind[k]} 个`,
      act: ["openAssets", [p.id, k]],
    };
  });
  if (!rows.length) {
    rows.push({ icon: "db", name: "尚未记录资产", tag: "点开看说明", act: ["openAssets", [p.id]] });
  }
  // 卡住的任务：直接列出来，省得逐个点开看板找。
  // 标签必须是「在等什么」这句人话 —— 早先它会渲染成一个 True（见
  // backend/todolist.py 里 no_agent 被当成文案的坑），等于什么都没说。
  const stuck = chain.filter((it) => it.blocked_reason).slice(0, 3);
  stuck.forEach((it) => {
    rows.push({
      icon: "clock", name: it.title, tag: shortReason(it.blocked_reason, 14),
      act: ["openTask", [it.id]],
    });
  });
  const progress = chain.length
    ? Math.round((chain.filter((it) => it.stage === "done").length / chain.length) * 100)
    : 0;
  return resCard({
    icon: "layers", title: "资产与推进", pin: "点开查看",
    sub: `assets / 资产 ${cov.total || 0} 个 · 推进 ${progress}%`,
    rows,
    act: ["openAssets", [p.id]],
    foot: cov.total
      ? `点开可看每条资产的来源、指纹与发现的问题`
      : `资产库为空 · 侦察类任务完成后自动入库，点开看说明`,
  });
}

/** 把一个「为什么还没跑」的理由压成一行短语。
 *  服务端已经把 no_agent 这类布尔标记换成人话了，这里只做兜底：
 *  任何非字符串（历史数据里可能是 true/1）都不能直接渲染 ——
 *  界面上出现一列 "True" 比什么都不显示更糟。 */
function shortReason(reason, n = 16) {
  let text = "";
  if (typeof reason === "string") text = reason;
  else if (reason) text = "等待中";
  text = text.replace(/\s+/g, " ").trim();
  return text ? text.slice(0, n) : "等待中";
}

// -------- 资产与发现浏览器 --------
// 资产是「目标长什么样」（子域/IP/服务/端点），发现是「测出了什么问题」。
// 两者合起来才是「已经发现了什么」，所以放在同一个弹层里用两个页签呈现。
const ASSET_KIND_LABEL = {
  root_domain: ["根域", "tree"],
  subdomain: ["子域", "branch"],
  ip: ["IP", "grid"],
  service: ["服务", "cpu"],
  app: ["应用", "folder"],
  endpoint: ["端点", "ext"],
  other: ["其它", "file"],
};
const ASSET_KIND_ORDER = ["root_domain", "subdomain", "ip", "service", "app", "endpoint", "other"];

function assetKindMeta(kind) {
  return ASSET_KIND_LABEL[kind] || [String(kind || "其它"), "db"];
}

// 弹层状态放在模块级：筛类型、切页签、搜索、展开详情都只重画列表，
// 不重新请求，也不用把整份数据塞进 DOM。
STATE.ASSETVIEW = { pid: "", tab: "assets", kind: "", q: "", open: {}, data: null };

function agoText(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (!t) return "";
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return "刚刚";
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return `${Math.floor(s / 86400)} 天前`;
}

async function openAssets(pid, kind = "") {
  STATE.ASSETVIEW = { pid, tab: "assets", kind: kind || "", q: "", open: {}, data: null };
  showModal(`
    <div class="modal-head"><h2>资产与发现</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body"><div class="empty">正在读取资产库…</div></div>`, "wide");
  let data = { assets: [], coverage: {}, findings: [], payloads: [] };
  try {
    const [a, f, p] = await Promise.all([
      api(`/api/projects/${pid}/assets?limit=500`),
      // 老后端没有 findings 接口时降级成空列表，不要因此打不开资产
      api(`/api/projects/${pid}/findings`).catch(() => ({ findings: [] })),
      // Payload 库是全局的（跨项目复用），按已有经验筛；接口不存在就空
      api("/api/payloads?limit=100").catch(() => ({ payloads: [] })),
    ]);
    data = {
      assets: a.assets || [],
      coverage: a.coverage || {},
      findings: (f && f.findings) || [],
      payloads: (p && p.payloads) || [],
    };
  } catch (e) {
    showModal(`
      <div class="modal-head"><h2>资产与发现</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
      <div class="modal-body"><div class="empty">读取失败：${esc(e.message)}</div></div>`, "wide");
    return;
  }
  STATE.ASSETVIEW.data = data;
  renderAssetsModal();
}

// 资产浏览器的主体（工具栏 + 列表容器），弹窗与左侧栏全页视图共用。
// 两者都靠 #assetList + 全局 STATE.ASSETVIEW 驱动 renderAssetRows，抽出这一段
// 就能让新入口零重复代码，同时保持项目里的弹窗入口原样不动。
function assetsBodyHtml() {
  const d = STATE.ASSETVIEW.data || { assets: [], coverage: {}, findings: [] };
  const cov = d.coverage || {};
  const kinds = ASSET_KIND_ORDER.filter((k) => (cov.by_kind || {})[k]);
  const tabBtn = (id, label, n) => `<button class="seatab${STATE.ASSETVIEW.tab === id ? " on" : ""}"
      ${actAttr("assetTab", [id])}>${label}<b>${n}</b></button>`;
  return `
      <div class="ase-toolbar">
        ${tabBtn("assets", "资产", d.assets.length)}
        ${tabBtn("findings", "发现", d.findings.length)}
        ${tabBtn("payloads", "Payload 库", (d.payloads || []).length)}
        <span class="spacer"></span>
        <input id="assetQ" class="ase-search" placeholder="搜索地址 / 端口 / 路径…"
               value="${esc(STATE.ASSETVIEW.q)}" />
      </div>
      ${STATE.ASSETVIEW.tab === "assets" ? `
        <div class="ase-kinds">
          <button class="chipseat${STATE.ASSETVIEW.kind ? "" : " on"}" ${actAttr("assetKind", [""])}>全部<b>${d.assets.length}</b></button>
          ${kinds.map((k) => `<button class="chipseat${STATE.ASSETVIEW.kind === k ? " on" : ""}"
             ${actAttr("assetKind", [k])}>${assetKindMeta(k)[0]}<b>${cov.by_kind[k]}</b></button>`).join("")}
        </div>` : ""}
      <div id="assetList" class="ase-list"></div>
      ${d.assets.length >= 1000
        ? `<div class="muted" style="font-size:11px;padding:4px 2px">资产已达单次拉取上限（1000 条），可能还有更多未显示</div>`
        : ""}`;
}

// 列表与搜索框的重绘：弹窗和全页都调这个，避免两处逻辑漂移。
function bindAssetsBody() {
  renderAssetRows();
  const q = $("#assetQ");
  if (q) {
    // 只重画列表：整块 innerHTML 会让输入框失焦，打一个字就得重新点回来
    q.addEventListener("input", (e) => {
      STATE.ASSETVIEW.q = e.target.value;
      renderAssetRows();
    });
  }
}

function renderAssetsModal() {
  const d = STATE.ASSETVIEW.data || { assets: [], coverage: {}, findings: [] };
  showModal(`
    <div class="modal-head">
      <h2>资产与发现</h2>
      <span class="sub" style="margin-left:8px">资产 ${d.assets.length} 条 · 发现 ${d.findings.length} 条</span>
      <span class="spacer"></span>
      <button class="x-btn" ${actAttr("closeModal")}>×</button>
    </div>
    <div class="modal-body">
      ${assetsBodyHtml()}
    </div>`, "wide");
  bindAssetsBody();
}

function assetMatches(asset) {
  const q = (STATE.ASSETVIEW.q || "").trim().toLowerCase();
  if (STATE.ASSETVIEW.kind && asset.kind !== STATE.ASSETVIEW.kind) return false;
  if (!q) return true;
  const meta = asset.meta || {};
  const hay = [asset.value, asset.kind, JSON.stringify(meta)].join(" ").toLowerCase();
  return hay.includes(q);
}

function renderAssetRows() {
  const box = $("#assetList");
  if (!box) return;
  const d = STATE.ASSETVIEW.data || { assets: [], findings: [], payloads: [] };
  if (STATE.ASSETVIEW.tab === "findings") {
    box.innerHTML = renderFindings(d.findings);
    return;
  }
  if (STATE.ASSETVIEW.tab === "payloads") {
    box.innerHTML = renderPayloads(d.payloads || []);
    return;
  }
  const list = (d.assets || []).filter(assetMatches);
  if (!list.length) {
    box.innerHTML = `<div class="empty">${(d.assets || []).length
      ? "没有匹配的资产，换个关键字或清掉类型筛选"
      : "还没有记录到资产<br><span class='mute'>侦察类任务（指纹、端口、路径探测）完成后会自动入库；跑完一轮就会出现在这里</span>"}</div>`;
    return;
  }
  // 按类型分组：几十条混在一起时，分组比排序更能说明「这个目标长什么样」
  const groups = {};
  for (const a of list) (groups[a.kind] = groups[a.kind] || []).push(a);
  const order = ASSET_KIND_ORDER.filter((k) => groups[k]);
  box.innerHTML = order.map((k) => {
    const [label, icon] = assetKindMeta(k);
    return `<div class="ase-group">
      <div class="ase-ghead"><span class="ic">${ico(icon, 12)}</span>${label}<b>${groups[k].length}</b></div>
      ${groups[k].map(assetRow).join("")}
    </div>`;
  }).join("");
}

function assetRow(a) {
  const open = !!STATE.ASSETVIEW.open[a.id];
  const meta = a.meta || {};
  // 摘要只挑最像「这是什么」的两个字段，全塞进去等于没摘要
  const brief = ["server", "powered_by", "port", "banner", "status", "length"]
    .filter((k) => meta[k] !== undefined && meta[k] !== "" && meta[k] !== null)
    .slice(0, 2)
    .map((k) => `${k === "banner" ? "banner" : k}=${String(meta[k]).slice(0, 40)}`)
    .join(" · ");
  const src = (a.sources || [])[0];
  return `<div class="ase-row${open ? " open" : ""}" ${actAttr("assetToggle", [a.id])}>
      <span class="v mono">${esc(a.value)}</span>
      <span class="brief">${esc(brief)}</span>
      <span class="src" title="${esc((a.sources || []).map((s) => s.title).join("、") || "未知来源")}">
        ${src ? esc(src.title) : "—"}</span>
      <span class="tm">${esc(agoText(a.first_seen_at))}</span>
    </div>
    ${open ? assetDetail(a) : ""}`;
}

function assetDetail(a) {
  const meta = a.meta || {};
  const keys = Object.keys(meta);
  const kv = keys.length
    ? keys.map((k) => `<dt>${esc(k)}</dt><dd class="mono">${esc(String(meta[k]).slice(0, 400))}</dd>`).join("")
    : `<dd class="mute">没有附加指纹信息</dd>`;
  const srcs = (a.sources || []);
  return `<div class="ase-detail">
    <dl class="kv">
      <dt>资产类型</dt><dd>${assetKindMeta(a.kind)[0]}</dd>
      <dt>首次发现</dt><dd>${esc(a.first_seen_at || "-")}</dd>
      <dt>最近更新</dt><dd>${esc(a.updated_at || "-")}</dd>
      <dt>资产 ID</dt><dd class="mono">${esc(a.id)}</dd>
      ${kv}
    </dl>
    <div class="ase-src">
      <span class="lbl">来源任务</span>
      ${srcs.length
        ? srcs.map((s) => `<button class="btn small ghost" ${actAttr("openTask", [s.task_id])}>${esc(s.title)}</button>`).join("")
        : `<span class="mute">未记录（旧数据或非任务产出）</span>`}
    </div>
  </div>`;
}

const SEV_CLS = {
  critical: ["crit", "严重"], high: ["high", "高危"], medium: ["med", "中危"],
  low: ["low", "低危"], info: ["info", "提示"],
};

/* 发现详情：把台账里的证据（list 或 Python repr 字符串）整理成可读文本，
   并从 HTTP 报文里抽「照着做」的复现步骤 —— 和攻击图浮卡同一套口径。 */
function findingEvidenceText(f) {
  /* 证据来自 Agent 任务产出，属不可信数据 —— 只当文本处理，绝不 eval/Function。
     复现步骤必须只从 request/response 两个**结构化字段**取，不能从整段文本里
     正则猜 payload：响应里的 `first_line=<script>...` 会被误认成请求 payload，
     照做就跑偏了（实测踩过）。 */
  const ev = f && f.evidence;
  let rec = null;                       // 第一条请求/响应记录
  let text = "";
  if (Array.isArray(ev)) {
    rec = ev.find((r) => r && typeof r === "object" && (r.request || r.response)) || null;
    text = ev.slice(0, 3).map((r) => {
      if (!r || typeof r !== "object") return String(r || "");
      const parts = [];
      if (r.request) parts.push("【请求】" + String(r.request));
      if (r.response) parts.push("【响应】" + String(r.response));
      Object.keys(r).forEach((k) => {
        if (k !== "request" && k !== "response" && r[k]) parts.push(`【${k}】${String(r[k])}`);
      });
      return parts.join("\n");
    }).filter(Boolean).join("\n");
  } else if (typeof ev === "string") {
    text = ev.replace(/\\n/g, "\n").replace(/^\[|\]$/g, "").trim();
  }

  const steps = [];
  if (f.endpoint) steps.push("定位：" + String(f.endpoint));
  // 步骤 2：照抄 request 原文（curl 命令 / 原始 HTTP 报文都能直接执行）
  if (rec && rec.request) {
    steps.push("请求：" + String(rec.request).slice(0, 220));
  }
  // 步骤 3：验证特征 —— 只从 response 里挑，绝不碰 request 之外的内容
  if (rec && rec.response) {
    const respLines = String(rec.response).split("\n").map((s) => s.trim()).filter(Boolean);
    // 优先挑「有信息量」的那行：SQL 错误 / jsdom 执行 / 签名 / 回显，
    // 别只取 `HTTP/1.1 200` —— 关键证据全在后面的行里。
    const verify = respLines.find((ln) => /exact error|error in your|jsdom.*execut|signature=|body_first|回显| You have an error/i.test(ln))
      || respLines.find((ln) => /HTTP\/1\.[01]|bytes=/i.test(ln))
      || respLines[0];
    if (verify) steps.push("验证：" + verify.slice(0, 160));
  }
  return { text, steps: steps.slice(0, 4) };
}

function renderFindings(items) {
  const q = (STATE.ASSETVIEW.q || "").trim().toLowerCase();
  const list = (items || []).filter((f) => !q
    || `${f.title || ""} ${f.detail || ""}`.toLowerCase().includes(q));
  if (!list.length) {
    return `<div class="empty">${(items || []).length
      ? "没有匹配的发现"
      : "还没有发现记录<br><span class='mute'>Agent 在任务产出里报出的 findings 会自动汇总到这里，和报告用的是同一份数据</span>"}</div>`;
  }
  // 严重度排序：报告里怎么排，这里就怎么排 —— 两处顺序不一致会让人以为漏了
  const rank = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };
  list.sort((a, b) => (rank[a.severity] ?? 9) - (rank[b.severity] ?? 9));
  return `<div class="ase-findings">${list.map((f) => {
    const [cls, label] = SEV_CLS[f.severity] || ["info", f.severity || "未分级"];
    // 证据强度要看得出来：confirmed=亲自复现，suspected=只有迹象，unverified=没原始证据
    const conf = f.unverified ? "待核实"
      : (f.confidence === "confirmed" ? "已复现" : (f.confidence === "suspected" ? "待确认" : ""));
    const fid = f.id || f.title || "";
    const open = !!STATE.ASSETVIEW.open["find:" + fid];
    const ev = findingEvidenceText(f);
    return `<div class="fd-item finding-item${open ? " open" : ""}">
      <div class="fd-toggle" ${actAttr("findingToggle", [fid])}>
      <span class="sev ${cls}">${label}</span>
      <div class="fd-main">
        <b>${esc(f.title || "(未命名发现)")}</b>
        <div class="fd-src">
          ${f.endpoint ? `<span>位置：${esc(String(f.endpoint).slice(0, 60))}</span>` : ""}
          ${f.task ? `<span>来自「${esc(f.task)}」</span>` : ""}
          ${conf ? `<span class="tag ${f.unverified ? "warn" : ""}">${conf}</span>` : ""}
          ${(() => {
            // 以前 open 不显示标签 —— 结果 92 条全 open 时界面上一个状态都看不到，
            // 最该提示"还没人复现"的时候反而静默。现在 high/medium 未验证会显式标黄。
            const st = f.status || "open";
            const sev = String(f.severity || "").toLowerCase();
            const show = st !== "open" || sev === "high" || sev === "critical" || sev === "medium";
            if (!show) return "";
            if (st === "open") {
              // 有证据的只需人看一眼（待复核），没证据的才要真去复现（待复现）。
              // 都叫「待验证」会造成「92 条全红、系统好像没干活」的错觉。
              const hasEv = !!(f.evidence && Object.keys(f.evidence).length);
              return hasEv
                ? `<span class="tag warn" title="证据齐全，等人工确认">待复核</span>`
                : `<span class="tag err" title="没有原始证据，需要独立复现">待复现</span>`;
            }
            const label = { verifying: "验证中", verified: "已验证",
                            rejected: "判不成立", false_positive: "误报", fixed: "已修复" }[st] || st;
            const cls2 = st === "verified" ? "ok" : (st === "rejected" ? "mute" : "run");
            return `<span class="tag ${cls2}" title="台账验证状态">${label}</span>`;
          })()}
          <span class="fd-caret">${open ? "▾ 收起" : "▸ 展开详情"}</span>
        </div>
      </div>
      </div>
      ${open ? `<div class="fd-expand">
          ${f.detail ? `<div class="fd-detail"><span class="lbl">详情</span>${esc(f.detail)}</div>` : ""}
          ${ev.steps.length ? `<div class="fd-steps"><div class="lbl">复现步骤 · 照着做即可验证</div><ol>${ev.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol></div>` : ""}
          ${ev.text ? `<details class="fd-evidence"><summary>证据报文（点开看原文）</summary><pre>${esc(ev.text)}</pre></details>` : ""}
          ${(() => {
            // 验证裁决入口：以前只能靠 curl 调 API，人插不上手等于闭环没闭合
            const st = f.status || "open";
            if (!f.id) return "";
            const settle = (label, verdict, cls) =>
              `<button class="btn small ${cls || ""}" ${actAttr("findingVerdict", [f.id, verdict])}>${label}</button>`;
            if (st === "verified" || st === "rejected" || st === "fixed") {
              return `<div class="fd-verdict"><span class="lbl">已裁决</span>
                <span class="tag ${st === "verified" ? "ok" : "mute"}">${{verified:"已验证",rejected:"判不成立",fixed:"已修复"}[st]}</span>
                ${f.verdict_by ? `<span class="muted">· ${esc(f.verdict_by)}</span>` : ""}
                ${f.verdict_note ? `<span class="muted">· ${esc(String(f.verdict_note).slice(0, 60))}</span>` : ""}
                ${settle("重置", "open", "ghost")}</div>`;
            }
            return `<div class="fd-verdict"><span class="lbl">裁决</span>
              ${settle("✔ 已验证", "verified")}
              ${settle("✕ 判不成立", "rejected", "danger")}</div>`;
          })()}
        </div>` : ""}
      </div>`;
  }).join("")}</div>`;
}

// Payload 库：只展示「已复现」（带 request/response）的载荷。
// 空库时说清楚为什么空，别让人以为坏了。
function renderPayloads(list) {
  if (!list.length) {
    return `<div class="empty">还没有可复用的 payload<br>
      <span class='mute'>只有带原始 request/response 证据、且真的复现过的发现才会进库；
      疑似结论不收，免得污染弹药库。跑一轮走 Burp 代发的任务后就会出现在这里。</span></div>`;
  }
  return `<div class="ase-findings">${list.map((p) => {
    const ev = p.evidence || {};
    const req = typeof ev === "string" ? ev : (ev.request || ev.raw || "");
    const resp = typeof ev === "object" ? (ev.response || "") : "";
    return `<div class="fd-item">
      <span class="sev ${SEV_CLS[p.severity] ? SEV_CLS[p.severity][0] : "info"}">${esc(p.technique || p.category || "载荷")}</span>
      <div class="fd-main">
        <b class="mono" style="word-break:break-all">${esc(p.display || p.payload || "")}</b>
        ${p.display && p.display !== p.payload
          ? `<div class="fd-detail" title="原始编码（便于重放）">原文：${esc(p.payload || "")}</div>` : ""}
        <div class="fd-detail">命中特征：${esc(p.signature || "-")}</div>
        ${p.condition ? `<div class="fd-detail">条件：${esc(p.condition)}</div>` : ""}
        <div class="fd-src">
          <span>命中 ${p.hits || 0} 次</span>
          ${p.task_id ? `<span>来自 ${esc(p.task_id)}</span>` : ""}
        </div>
        ${req ? `<pre class="md" style="max-height:180px;overflow:auto;margin-top:6px">${esc(req)}${resp ? "\n\n--- 回包 ---\n" + esc(resp) : ""}</pre>` : ""}
      </div>
    </div>`;
  }).join("")}</div>`;
}

// 资产视图的重绘分流：全页（左侧栏 #/assets）时重画整页，否则还是弹窗。
// 项目里的弹窗入口保持原样 —— 两种形态共用同一份 STATE.ASSETVIEW 状态。
function refreshAssetsView() {
  if (typeof STATE !== "undefined" && STATE.route === "assets") {
    if (STATE.ASSETVIEW && STATE.ASSETVIEW.data) paintAssetsPage();
    else renderAssets();
  } else {
    renderAssetsModal();
  }
}
function assetTab(tab) {
  STATE.ASSETVIEW.tab = ["findings", "payloads"].includes(tab) ? tab : "assets";
  refreshAssetsView();
}
function assetKind(kind) {
  STATE.ASSETVIEW.kind = STATE.ASSETVIEW.kind === kind ? "" : (kind || "");
  refreshAssetsView();
}
function assetToggle(aid) {
  STATE.ASSETVIEW.open[aid] = !STATE.ASSETVIEW.open[aid];
  renderAssetRows();
}
function findingToggle(fid) {
  STATE.ASSETVIEW.open["find:" + fid] = !STATE.ASSETVIEW.open["find:" + fid];
  renderAssetRows();
}

/* 裁决发现真伪。判「不成立」要求填理由 —— 驳回也是结论，不能无凭据。 */
async function findingVerdict(fid, verdict) {
  if (!fid) return;
  let note = "";
  if (verdict === "rejected") {
    const input = window.prompt("判为不成立的理由（必填，会写进台账）：", "");
    if (input === null) return;              // 用户取消
    note = String(input || "").trim();
    if (!note) { toast("驳回必须写理由", "warn"); return; }
  } else if (verdict === "verified") {
    const input = window.prompt("复现依据（可选，建议写清怎么验的）：", "");
    if (input === null) return;
    note = String(input || "").trim();
  } else if (verdict === "open") {
    if (!window.confirm("重置回「待验证」？此前的裁决记录会被清空。")) return;
  }
  try {
    await api(`/api/findings/${encodeURIComponent(fid)}/status`, {
      method: "POST", body: { status: verdict, note, by: "operator" },
    });
    toast(verdict === "verified" ? "已标记为已验证"
      : verdict === "rejected" ? "已标记为判不成立" : "已重置为待验证", "ok");
    if (STATE.route === "assets" && STATE.ASSET_PICK_PID) {
      // 全页形态：只重读数据，不重建左侧栏以外的内容
      await loadAssetsIntoView(STATE.ASSET_PICK_PID, { soft: true });
    } else if (STATE.ASSET_PICK_PID) {
      // 从项目页的弹窗进来的：只刷弹窗数据，绝不能写 #view
      // （以前这里直接 renderAssetRows()，但那段 DOM 在弹窗里，#view 被整页盖掉）。
      await reloadAssetsModal(STATE.ASSET_PICK_PID);
    } else {
      renderAssetRows();
    }
  } catch (e) {
    toast(`裁决失败：${e.message}`, "err");
  }
}

// -------- 左侧栏：资产与发现（全页，可按项目切换） --------
// 项目里的弹窗入口照旧（openAssets）；这里是独立的全局视图。
// 共用 STATE.ASSETVIEW + assetsBodyHtml + renderAssetRows，只是外面套一层项目选择器。
STATE.ASSET_PICK_PID = "";       // 记住上次选的项目，SSE 重绘不跳回第一个
let _assetsGen = 0;            // 竞态闸门：切项目时丢弃旧请求

async function loadAssetsIntoView(pid, opts = {}) {
  const gen = ++_assetsGen;
  const box = $("#view");
  const prev = STATE.ASSETVIEW || {};
  // soft（SSE 刷新）时不清空 #view：清空会白闪一下，还会把筛选词/展开行/滚动位弄丢。
  if (box && !opts.soft) box.innerHTML = `<div class="card"><div class="empty">正在读取项目资产…</div></div>`;
  let data = { assets: [], coverage: {}, findings: [], payloads: [] };
  try {
    const [a, f, p, v] = await Promise.all([
      api(`/api/projects/${encodeURIComponent(pid)}/assets?limit=1000`),
      api(`/api/projects/${encodeURIComponent(pid)}/findings`).catch(() => ({ findings: [] })),
      // 与弹窗那条路径保持一致：Payload 库是全局的，接口不存在就降级空
      api("/api/payloads?limit=100").catch(() => ({ payloads: [] })),
      // 验证覆盖度：老后端没有这个接口时降级为空，不影响页面
      api(`/api/findings/verify-stats?project_id=${encodeURIComponent(pid)}`)
        .catch(() => ({ stats: null })),
    ]);
    data = {
      assets: a.assets || [], coverage: a.coverage || {},
      findings: (f && f.findings) || [],
      payloads: (p && p.payloads) || [],
      verify: (v && v.stats) || null,
    };
  } catch (e) {
    if (gen !== _assetsGen) return;
    if (box) box.innerHTML = `<div class="card"><div class="empty">读取失败：${esc(e.message)}</div></div>`;
    return;
  }
  if (gen !== _assetsGen) return;    // 用户已切到别的项目，丢弃旧响应
  // 同项目刷新保留筛选/标签/展开；切项目才重置（且 soft 刷新不丢滚动）。
  const sameProject = prev.pid === pid;
  const scrollTop = opts.soft && box ? box.scrollTop : 0;
  STATE.ASSETVIEW = {
    pid,
    tab: sameProject && prev.tab ? prev.tab : "assets",
    kind: sameProject ? (prev.kind || "") : "",
    q: sameProject ? (prev.q || "") : "",
    open: sameProject ? (prev.open || {}) : {},
    data,
  };
  paintAssetsPage();
  const after = $("#view");
  if (opts.soft && after) after.scrollTop = scrollTop;
}

/** 弹窗形态的数据重读：只换弹窗内容，不碰 #view。 */
async function reloadAssetsModal(pid) {
  const prev = STATE.ASSETVIEW || {};
  let data = null;
  try {
    const [a, f, p, v] = await Promise.all([
      api(`/api/projects/${encodeURIComponent(pid)}/assets?limit=500`),
      api(`/api/projects/${encodeURIComponent(pid)}/findings`).catch(() => ({ findings: [] })),
      api("/api/payloads?limit=100").catch(() => ({ payloads: [] })),
      api(`/api/findings/verify-stats?project_id=${encodeURIComponent(pid)}`)
        .catch(() => ({ stats: null })),
    ]);
    data = {
      assets: a.assets || [], coverage: a.coverage || {},
      findings: (f && f.findings) || [],
      payloads: (p && p.payloads) || [],
      verify: (v && v.stats) || null,
    };
  } catch (e) {
    toast(`刷新发现失败：${e.message || e}`, "err");
    return;
  }
  STATE.ASSETVIEW = {
    pid,
    tab: prev.tab || "assets",
    kind: prev.kind || "",
    q: prev.q || "",
    open: prev.open || {},
    data,
  };
  // 弹窗开着就重画弹窗；否则只刷列表行。
  if ($("#modal") && $("#assetList")) renderAssetsModal();
  else renderAssetRows();
}

/* 补派复核：老数据（存量的 open/verifying 发现）以前永远不会被派复核任务，
   闭环对它们等于不存在。这里手动触发一次（后端每组来源任务只派一次）。 */
async function verifyBackfill() {
  const pid = STATE.ASSET_PICK_PID || (STATE.project && STATE.project.id) || "";
  if (!pid) { toast("先选一个项目", "warn"); return; }
  try {
    const r = await api(`/api/projects/${encodeURIComponent(pid)}/verify-backfill`, {
      method: "POST", body: {},
    });
    const created = Number((r && (r.created || r.tasks || r.queued)) || 0);
    toast(created > 0 ? `已补派 ${created} 个复核任务` : "没有需要补派的发现", created > 0 ? "ok" : "warn");
    if (STATE.route === "assets") await loadAssetsIntoView(pid, { soft: true });
    else refresh(true);
  } catch (e) {
    toast(`补派失败：${e.message || e}`, "err");
  }
}

function paintAssetsPage() {
  const box = $("#view");
  if (!box) return;
  const projects = STATE.projects || [];
  const d = STATE.ASSETVIEW.data || { assets: [], coverage: {}, findings: [] };
  const opts = projects.map((p) =>
    `<option value="${esc(p.id)}"${p.id === STATE.ASSET_PICK_PID ? " selected" : ""}>${esc(p.name)}</option>`).join("");
  const vs = d.verify;
  const verifyBar = (() => {
    if (!vs || !vs.total) return "";
    const pct = Math.round((vs.coverage || 0) * 100);
    const un = Number(vs.unsettled || 0);
    const tone = un === 0 ? "ok" : (pct >= 50 ? "warn" : "err");
    const repro = Number(vs.need_reproduce || 0);
    const review = Number(vs.need_review || 0);
    const label = un === 0
      ? `全部 ${vs.total} 条已裁决（复现通过 ${vs.verified}、判不成立 ${vs.rejected}）`
      : `${vs.total} 条发现已裁决 ${vs.total - un} 条，还有 ${un} 条待处理`
        + (repro ? `（${repro} 条无证据需复现）` : "")
        + (review ? `（${review} 条证据齐全待确认）` : "");
    return `<div class="card" style="margin-bottom:12px">
      <div class="card-body" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="tag ${tone}">验证覆盖度 ${pct}%</span>
        <span style="font-size:12px;color:var(--text-2)">${label.replace(/\*\*/g, "")}</span>
        <div class="spacer"></div>
        <div class="verify-meter"><i style="width:${pct}%"></i></div>
        ${un > 0 ? `<button class="btn small primary" ${actAttr("verifyBackfill")}
          title="为存量待验发现补派复核任务（老数据之前永远不会派）">补派复核 ${un} 条</button>` : ""}
      </div>
    </div>`;
  })();
  box.innerHTML = `
    ${verifyBar}
    <div class="card" style="margin-bottom:12px">
      <div class="card-body" style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
        <label style="font-size:12.5px;color:var(--text-2)">选择项目</label>
        <select id="assetProj" style="min-width:260px">
          ${opts || `<option value="">（暂无项目）</option>`}
        </select>
        <span class="muted" style="font-size:12px">
          资产 ${d.assets.length} 条 · 发现 ${d.findings.length} 条 · Payload ${(d.payloads || []).length} 条
        </span>
        <span class="spacer"></span>
        <button class="btn small" ${actAttr("goHash", ["#/tasks"])}>回到项目流程</button>
      </div>
    </div>
    <div class="card">
      <div class="card-body">
        ${assetsBodyHtml()}
      </div>
    </div>`;
  const sel = $("#assetProj");
  if (sel) sel.addEventListener("change", (e) => switchAssetsProject(e.target.value));
  bindAssetsBody();
}

function switchAssetsProject(pid) {
  if (!pid || pid === STATE.ASSET_PICK_PID) return;
  STATE.ASSET_PICK_PID = pid;
  STATE.projectId = pid;             // 让「回到项目流程」落到同一项目
  loadAssetsIntoView(pid);
}

async function renderAssets() {
  if (!(STATE.projects || []).length) await loadProjects();
  const list = STATE.projects || [];
  if (!list.length) {
    const box = $("#view");
    if (box) box.innerHTML = `<div class="card"><div class="empty">还没有项目，先建一个再来看资产与发现。</div></div>`;
    return;
  }
  // 记住的选择失效（项目被删）时回落到第一个
  if (!STATE.ASSET_PICK_PID || !list.some((p) => p.id === STATE.ASSET_PICK_PID)) {
    STATE.ASSET_PICK_PID = list[0].id;
  }
  STATE.projectId = STATE.ASSET_PICK_PID;
  await loadAssetsIntoView(STATE.ASSET_PICK_PID);
}

// -------- 报告归档：拖拽入箱 / 拖回在架 --------
const DRAG = { id: null, from: "" };

function archiveBin(archived) {
  const shown = archived.slice(0, 2);
  const rest = archived.length - shown.length;
  return `<div class="res-bin${archived.length ? " has-items" : ""}" id="repBin" data-drop="archive"
      title="把上面的报告拖到这里归档；拖回列表可还原">
    <div class="bin-head"><span class="ic">${ico("layers", 12)}</span><span>归档箱</span><b>${archived.length}</b></div>
    ${shown.map((r) => `<div class="bin-item" draggable="true"
        data-drag-id="${esc(r.id)}" data-drag-from="bin"
        ${actAttr("openReport", [r.id])} title="拖回上方可还原 · ${esc(r.title)}">
        <span class="nm">${esc(r.title)}</span><span class="ex">v${r.version}</span>
      </div>`).join("")}
    ${rest > 0 ? `<div class="bin-more">还有 ${rest} 份已归档</div>` : ""}
    <div class="bin-empty">
      <span class="a">${archived.length ? "拖回此处可还原" : "把报告拖到这里"}</span>
      <span class="b">松手即归档</span>
    </div>
  </div>`;
}

function repDragStart(e, id, from, el) {
  DRAG.id = id;
  DRAG.from = from;
  document.body.classList.add("rep-dragging", from === "bin" ? "from-bin" : "from-list");
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", id); } catch (err) { /* 部分浏览器限制 setData 类型 */ }
  }
  const src = el || e.currentTarget;
  if (src && src.classList) src.classList.add("dragging");
}

function repDragEnd() {
  DRAG.id = null;
  DRAG.from = "";
  document.body.classList.remove("rep-dragging", "from-bin", "from-list");
  document.querySelectorAll(".dragging").forEach((n) => n.classList.remove("dragging"));
  document.querySelectorAll(".hot").forEach((n) => n.classList.remove("hot"));
  refresh(true); // 拖拽期间压住的刷新在这里补一次，手指刚离开就该看到新位置
}

function binOver(e, el) {
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
  const target = el || e.currentTarget;
  if (!target) return;
  // 在架→在架、箱内→箱内都没有意义，别给出误导性的高亮
  const isBin = target.classList.contains("res-bin");
  if ((isBin && DRAG.from === "bin") || (!isBin && DRAG.from === "list")) {
    target.classList.remove("hot");
    return;
  }
  if (!target.classList.contains("hot")) target.classList.add("hot");
}

function binLeave(e, el) {
  const target = el || e.currentTarget;
  if (!target) return;
  if (e.relatedTarget && target.contains(e.relatedTarget)) return;
  target.classList.remove("hot");
}

async function repDrop(e, mode, el) {
  e.preventDefault();
  e.stopPropagation();
  const target = el || e.currentTarget;
  if (target) target.classList.remove("hot");
  let id = DRAG.id;
  try { id = e.dataTransfer.getData("text/plain") || id; } catch (err) { /* 拿不到就用内部状态 */ }
  document.body.classList.remove("rep-dragging", "from-bin", "from-list");
  DRAG.id = null;
  DRAG.from = "";
  if (!id) return;
  await archiveReport(id, mode === "archive");
}

// 拖拽事件同样走委托：CSP 下内联 ondrag* 会被拦，而 drag* 事件都会冒泡到 document
document.addEventListener("dragstart", (e) => {
  const el = e.target && e.target.closest ? e.target.closest("[data-drag-id]") : null;
  if (el) repDragStart(e, el.dataset.dragId, el.dataset.dragFrom || "list", el);
});
document.addEventListener("dragend", () => {
  if (DRAG.id || document.body.classList.contains("rep-dragging")) repDragEnd();
});
document.addEventListener("dragover", (e) => {
  const el = e.target && e.target.closest ? e.target.closest("[data-drop]") : null;
  if (el) binOver(e, el);
});
document.addEventListener("dragleave", (e) => {
  const el = e.target && e.target.closest ? e.target.closest("[data-drop]") : null;
  if (el) binLeave(e, el);
});
document.addEventListener("drop", (e) => {
  const el = e.target && e.target.closest ? e.target.closest("[data-drop]") : null;
  if (el) repDrop(e, el.dataset.drop, el);
});

async function archiveReport(rid, archived) {
  const rep = (STATE.reports || []).find((r) => r.id === rid);
  if (rep && Boolean(rep.archived_at) === archived) {
    toast(archived ? "这份已经在归档箱里" : "这份已经在架上", "warn");
    return false;
  }
  try {
    const d = await api(`/api/reports/${rid}/archive`, { method: "POST", body: { archived } });
    await ensureReports(true);
    if (d.changed !== false) {
      toast(archived ? `已归档《${d.report.title}》` : `已取回《${d.report.title}》`);
    }
    await rerenderAfterArchive();
    return true;
  } catch (err) {
    toast(`归档失败：${err.message}`, "err");
    return false;
  }
}

async function rerenderAfterArchive() {
  if (STATE.route === "tasks") await renderTasks();
  else if (STATE.route === "reports") await renderReports();
}

async function archiveFromModal(rid, archived) {
  const ok = await archiveReport(rid, archived);
  if (ok) closeModal();
}

/* ── 就地 DOM 合并（SSE 刷新专用）─────────────────────────────────────────
   以前每次事件都把 #view 整块 innerHTML 换掉：先清空成「加载中…」，再重建，
   于是所有 CSS 动画（旋转光环、左缘蓝条、状态点、连线）全部从头重播，
   表现为「页面一直闪」。这里改成保留元素身份、只同步真正变化的属性/文本。

   模板结构稳定，子节点按索引对齐即可；运行时由 JS 追加的 class
   （reveal / revealed / view-in）必须保留，否则 .reveal{opacity:0}
   会把内容藏起来 —— 那比闪一下更糟。 */
const RUNTIME_CLASSES = new Set(["reveal", "revealed", "view-in", "play"]);

function morphNode(oldNode, newNode) {
  if (oldNode.nodeType !== newNode.nodeType) {
    oldNode.replaceWith(newNode.cloneNode(true));
    return;
  }
  if (oldNode.nodeType === 3) {
    if (oldNode.nodeValue !== newNode.nodeValue) oldNode.nodeValue = newNode.nodeValue;
    return;
  }
  if (oldNode.nodeType !== 1) return;
  if (oldNode.tagName !== newNode.tagName) {
    oldNode.replaceWith(newNode.cloneNode(true));
    return;
  }
  // 连线 SVG 由 drawWires() 全权维护：模板里它是空标签，
  // 一旦参与属性/子节点对齐，会先把 width/viewBox/path 全删掉 → 连线消失一帧。
  if (oldNode.id === "wires") return;

  for (const a of Array.from(oldNode.attributes)) {
    if (!newNode.hasAttribute(a.name) && a.name !== "class") oldNode.removeAttribute(a.name);
  }
  for (const a of Array.from(newNode.attributes)) {
    if (a.name === "class") {
      const keep = Array.from(oldNode.classList).filter((c) => RUNTIME_CLASSES.has(c));
      const want = Array.from(new Set(a.value.split(/\s+/).filter(Boolean).concat(keep))).join(" ");
      if (oldNode.className !== want) oldNode.className = want;
    } else if (oldNode.getAttribute(a.name) !== a.value) {
      oldNode.setAttribute(a.name, a.value);
    }
  }
  if (oldNode.tagName === "INPUT" && oldNode.type === "checkbox") {
    const wantChecked = newNode.hasAttribute("checked");
    if (oldNode.checked !== wantChecked) oldNode.checked = wantChecked;
  }

  const oc = Array.from(oldNode.childNodes);
  const nc = Array.from(newNode.childNodes);
  const n = Math.max(oc.length, nc.length);
  for (let i = 0; i < n; i++) {
    if (i >= oc.length) oldNode.appendChild(nc[i].cloneNode(true));
    else if (i >= nc.length) oc[i].remove();
    else morphNode(oc[i], nc[i]);
  }
}

function morphChildren(oldParent, newParent) {
  const oc = Array.from(oldParent.childNodes);
  const nc = Array.from(newParent.childNodes);
  const n = Math.max(oc.length, nc.length);
  for (let i = 0; i < n; i++) {
    if (i >= oc.length) oldParent.appendChild(nc[i].cloneNode(true));
    else if (i >= nc.length) oc[i].remove();
    else morphNode(oc[i], nc[i]);
  }
}

// 看板结构签名：只在「节点集合 / 分组 / 失败横幅」变化时改变。
// 命中旧签名 → 走无闪动的就地 morph（状态/进度/文本变化）；
// 签名变了（新增/移除任务、出现新 Agent 分组、失败横幅出现/消失）→
// 退回一次干净的整块替换。索引对齐的 morph 在结构变化时会对错位，
// 表现就是「下发/完成的新任务不显示，得手动刷新」—— 这里用签名兜底。
STATE.lastBoardSig = "";

function boardSig(nodes, groupKeys, hasFail, awaitingConfirm = false) {
  return nodes.map((n) => n.id).join(",") + "|" + groupKeys.join("␟")
    + "|" + (hasFail ? "1" : "0") + "|" + (awaitingConfirm ? "1" : "0");
}

// ---- 主 Agent 的任务分析与分工研判（2026-11-12 重构新增）----
// 折叠状态放模块级：SSE 每次重绘本页都会重新生成卡片，放 DOM 里会丢。
STATE.ANALYSIS_OPEN = false;
// 最近一次从事件流读到的分析产物。found=false 表示本项目没有 plan.analysis 事件
//（多为该能力上线前创建的旧项目），展开时给一句明确说明而不是空白。
STATE.PLAN_ANALYSIS = { found: false, goal: "", analysis: "", assessment: [], sources: [], coverage: [] };
// 项目实时消耗（llm_usage 汇总）。null = 没取到，界面显示「暂无用量」而不是 0，
// 免得把「查不到」误报成「一分没花」。
STATE.PROJECT_USAGE = null;

async function loadProjectUsage(pid) {
  try {
    STATE.PROJECT_USAGE = await api(`/api/projects/${encodeURIComponent(pid)}/usage`);
  } catch (e) {
    STATE.PROJECT_USAGE = null;
  }
  return STATE.PROJECT_USAGE;
}

/** 从 GET /api/events?project_id=<pid>&limit=200 里筛最新一条 plan.analysis。
 *  事件按 id 升序返回，末尾才是最新，所以从后往前找。
 *  找不到 / 读取失败都按「无分析记录」处理，不阻断看板渲染。 */
async function loadPlanAnalysis(pid) {
  try {
    const d = await api(`/api/events?project_id=${encodeURIComponent(pid)}&limit=200`);
    const list = d.events || [];
    for (let i = list.length - 1; i >= 0; i--) {
      if (list[i].type === "plan.analysis") {
        const pl = list[i].payload || {};
        const assessment = Array.isArray(pl.agent_assessment) ? pl.agent_assessment : [];
        // 来源可能直接挂在事件上，也可能是主 Agent 逐条研判里引用的
        const cited = assessment.flatMap((r) => (r && Array.isArray(r.sources)) ? r.sources : []);
        const sources = [...new Set([
          ...(Array.isArray(pl.intel_sources) ? pl.intel_sources : []), ...cited,
        ])].map((s) => String(s).trim()).filter(Boolean).slice(0, 12);
        STATE.PLAN_ANALYSIS = {
          found: true,
          goal: String(pl.goal_analysis || ""),
          analysis: String(pl.analysis || ""),
          assessment,
          sources,
          coverage: Array.isArray(pl.coverage) ? pl.coverage : [],
        };
        return STATE.PLAN_ANALYSIS;
      }
    }
  } catch (e) { /* 事件流读取失败：按无记录处理 */ }
  STATE.PLAN_ANALYSIS = { found: false, goal: "", analysis: "", assessment: [], sources: [], coverage: [] };
  return STATE.PLAN_ANALYSIS;
}

function analysisCardHtml() {
  const has = STATE.PLAN_ANALYSIS.found &&
    (STATE.PLAN_ANALYSIS.analysis || (STATE.PLAN_ANALYSIS.assessment || []).length);
  let body;
  if (!has) {
    body = `<div class="roe-note" style="margin:0">本次计划生成于该能力上线前，没有分析记录。</div>`;
  } else {
    const rows = (STATE.PLAN_ANALYSIS.assessment || []).map((row) => {
      const r = row && typeof row === "object" ? row : { assessment: String(row) };
      return `<div class="analysis-agent"><b>${esc(r.name || "未命名")}</b><span>${esc(r.assessment || "")}</span></div>`;
    }).join("");
    const srcs = (STATE.PLAN_ANALYSIS.sources || []).slice(0, 8);
    const srcHtml = srcs.length
      ? srcs.map((s) => {
          const m = String(s).match(/https?:\/\/[^\s｜|]+/);
          const u = m ? m[0] : "";
          return u
            ? `<a class="analysis-src" href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(String(s).slice(0, 96))}</a>`
            : `<span class="analysis-src">${esc(String(s).slice(0, 96))}</span>`;
        }).join("")
      : `<span class="muted" style="font-size:11.5px">本次计划未引用外部来源（旧计划或情报未注入）</span>`;
    const cov = Array.isArray(STATE.PLAN_ANALYSIS.coverage) ? STATE.PLAN_ANALYSIS.coverage : [];
    const covTested = cov.filter((c) => c && c.decision === "测");
    const covSkipped = cov.filter((c) => c && c.decision !== "测");
    const covHtml = cov.length
      ? `<div class="analysis-cov">
          <div class="analysis-covhead">主 Agent 自列 ${cov.length} 项 · 测 ${covTested.length} / 不测 ${covSkipped.length}</div>
          ${cov.map((c) => `<div class="analysis-covrow ${c.decision === "测" ? "on" : "off"}">
            <b>${c.decision === "测" ? "✓" : "✗"}</b>
            <span>${esc(c.surface || "")}${c.source === "goal"
              ? '<i class="cov-tag goal">目标要求</i>'
              : (c.source === "self" ? '<i class="cov-tag self">自主补测</i>' : "")}</span>
            <em>${esc(c.decision === "测" ? (c.step_key || "已安排") : (c.reason || "未说明原因"))}</em>
          </div>`).join("")}
        </div>`
      : `<div class="muted" style="font-size:11.5px">本次计划没有提供攻击面覆盖表（旧计划或模型未按规范输出）</div>`;
    body = `
      <div class="analysis-block">
        <div class="analysis-label">攻击面覆盖（逐项交代，不测的必须写原因）</div>
        ${covHtml}
      </div>
      <div class="analysis-block">
        <div class="analysis-label">目标解析（它怎么理解这次委托）</div>
        <div class="analysis-text">${STATE.PLAN_ANALYSIS.goal
          ? esc(STATE.PLAN_ANALYSIS.goal)
          : `<span class="muted">（主 Agent 未单独给出目标解析）</span>`}</div>
      </div>
      <div class="analysis-block">
        <div class="analysis-label">任务整体分析</div>
        <div class="analysis-text">${STATE.PLAN_ANALYSIS.analysis
          ? esc(STATE.PLAN_ANALYSIS.analysis)
          : `<span class="muted">（主 Agent 未给出整体分析）</span>`}</div>
      </div>
      <div class="analysis-block">
        <div class="analysis-label">各 Agent 能力研判</div>
        ${rows
          ? `<div class="analysis-agents">${rows}</div>`
          : `<div class="muted" style="font-size:11.5px">（主 Agent 未给出逐 Agent 研判）</div>`}
      </div>
      <div class="analysis-block">
        <div class="analysis-label">外部能力情报 · 联网核实的厂商资料</div>
        <div class="analysis-sources">${srcHtml}</div>
        <div class="muted" style="font-size:11.5px;margin-top:8px">资料一次性联网核实于 2026-11-13，写进仓库；规划时直接读本地档案，不联网、不搜索。</div>
      </div>
      <div class="roe-note" style="margin:12px 0 0">分工结果见下方任务列表，每一步的匹配理由见任务详情。</div>`;
  }
  return `<div class="card analysis-card${STATE.ANALYSIS_OPEN ? " open" : ""}" id="planAnalysisCard" style="margin-bottom:16px">
    <div class="card-head analysis-toggle" ${actAttr("toggleAnalysisCard")} title="点击展开 / 收起">
      <h3><span class="analysis-chev">${STATE.ANALYSIS_OPEN ? "▾" : "▸"}</span> 主 Agent 的任务分析与分工研判</h3>
      <span class="sub">${has ? `整体分析 · ${(STATE.PLAN_ANALYSIS.assessment || []).length} 条能力研判` : "无分析记录"}</span>
    </div>
    <div class="card-body analysis-body">${body}</div>
  </div>`;
}

// 动作必须注册进 buildActions() 的 ACTIONS 表（对象简写引用），漏了会让整站按钮失效。
/** 放行待确认的方案：Paused(方案待确认) → Running。 */
async function confirmPlan() {
  const p = STATE.project;
  if (!p) return;
  try {
    await api(`/api/projects/${encodeURIComponent(p.id)}/confirm-plan`, { method: "POST" });
    toast("方案已放行，开始派发", "ok");
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

/** 方案确认开关：单独写 settings，不走 policy 的批量保存。 */
