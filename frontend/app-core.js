/* app-core.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
/* RabbitAgents Console — 原生 JS，无框架、无构建 */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const ICONS = {
  eye: '<path d="M1.5 12S5.5 5 12 5s10.5 7 10.5 7-4 7-10.5 7S1.5 12 1.5 12z"/><circle cx="12" cy="12" r="3"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L21 21"/>',
  eyeoff: '<path d="M3 3l18 18"/><path d="M10.6 6.2A9.9 9.9 0 0 1 12 6c6.5 0 10.5 6 10.5 6a17 17 0 0 1-3.6 4.1M6.4 7.9A17 17 0 0 0 1.5 12S5.5 18 12 18a10 10 0 0 0 3.3-.5"/>',
  grid: '<path d="M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z"/>',
  tree: '<path d="M5 4v14M5 8h6M5 18h6M13 4h6v6h-6zM13 15h6v6h-6z"/>',
  cpu: '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/>',
  pulse: '<path d="M2 12h4l3-8 5 16 3-8h5"/>',
  brain: '<path d="M9 3a3 3 0 0 0-3 3v1a3 3 0 0 0 0 6v3a3 3 0 0 0 3 3M15 3a3 3 0 0 1 3 3v1a3 3 0 0 1 0 6v3a3 3 0 0 1-3 3M12 3v18"/>',
  shield: '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
  doc: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-2.9 1.2 2 2 0 1 1-4 0 1.7 1.7 0 0 0-2.9-1.2l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1A1.7 1.7 0 0 0 3 15a2 2 0 1 1 0-4 1.7 1.7 0 0 0 1.5-2.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1A1.7 1.7 0 0 0 9 4a2 2 0 1 1 4 0 1.7 1.7 0 0 0 2.9 1.5l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1A1.7 1.7 0 0 0 19 12h.1a2 2 0 1 1 0 4z"/>',
  branch: '<circle cx="6.5" cy="5" r="2"/><circle cx="17.5" cy="6" r="2"/><circle cx="14.5" cy="18.5" r="2"/><path d="M6.5 7v6a5 5 0 0 0 5 5h1M17.5 8v3.5a5 5 0 0 1-5 5h-1"/>',
  folder: '<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4L10.5 8h9A1.5 1.5 0 0 1 21 9.5v8A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
  db: '<ellipse cx="12" cy="6" rx="7.5" ry="3"/><path d="M4.5 6v12c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3V6"/><path d="M4.5 12c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3"/>',
  merge: '<path d="M5 3.5v4.5a4 4 0 0 0 4 4h5M19 3.5v4.5a4 4 0 0 1-4 4h-5M12.5 12v8.5"/>',
  layers: '<path d="M12 3l8.5 4.5L12 12 3.5 7.5z"/><path d="M3.5 12.5L12 17l8.5-4.5"/>',
  play: '<path d="M7.5 4.5l12 7.5-12 7.5z" fill="currentColor" stroke="none"/>',
  pause: '<path d="M8.5 4.5v15M15.5 4.5v15" stroke-width="2.6"/>',
  chev: '<path d="M6 9.5l6 6 6-6"/>',
  ext: '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1.5 1.5 0 0 1-1.5 1.5H5.5A1.5 1.5 0 0 1 4 19V7.5A1.5 1.5 0 0 1 5.5 6h5"/>',
  gpt: '<path d="M12 3.2l7.5 4.3v8.9L12 20.8 4.5 16.4V7.5z"/><path d="M12 8.2l3.6 2.1v4.2L12 16.6l-3.6-2.1v-4.2z"/>',
  chat: '<path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H8l-4 3v-4.6A7.5 7.5 0 0 1 4 11.5 7.5 7.5 0 0 1 11.5 4h1A7.5 7.5 0 0 1 20 11.5z"/><path d="M8.5 11.5h7"/>',
  claude: '<path d="M12 3v18M3.7 7.2l16.6 9.6M20.3 7.2L3.7 16.8"/>',
  grok: '<path d="M4.5 19.5L19.5 4.5M4.5 4.5h5M14.5 19.5h5"/>',
  gemini: '<path d="M12 3.2l2.3 6.5 6.5 2.3-6.5 2.3L12 20.8l-2.3-6.5L3.2 12l6.5-2.3z"/>',
  bean: '<circle cx="12" cy="12" r="7.6"/><path d="M12 4.4c2.6 2.2 2.6 13 0 15.2"/>',
  key: '<circle cx="8" cy="8" r="3.4"/><path d="M10.4 10.4L20 20M16.5 16.5l2-2M13.5 13.5l2-2"/>',
  clock: '<circle cx="12" cy="12" r="8.6"/><path d="M12 7.4V12l3.2 2"/>',
  trash: '<path d="M4 7h16M9.5 7V4.5h5V7M6.5 7l.8 12.5h9.4L17.5 7M10 10.5v6M14 10.5v6"/>',
  glm: '<path d="M12 3v18M4.2 7.5l15.6 9M19.8 7.5l-15.6 9"/>',
  // 主题切换：按钮显示的是「点一下会变成什么」，不是当前是什么
  sun: '<circle cx="12" cy="12" r="4.1"/><path d="M12 2.6v2.2M12 19.2v2.2M2.6 12h2.2M19.2 12h2.2M5.4 5.4l1.6 1.6M17 17l1.6 1.6M18.6 5.4L17 7M7 17l-1.6 1.6"/>',
  moon: '<path d="M20.6 14.4A8.7 8.7 0 0 1 9.6 3.4a8.7 8.7 0 1 0 11 11z"/>',
};

function ico(name, size = 16) {
  return `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${ICONS[name] || ""}</svg>`;
}

// 有官方图标的品牌走 PNG（SVG 线条画不出真 logo 的细节）。
// key 对应 catalog 条目的 icon 字段；改这里的同时确认 frontend/assets 里文件存在。
const BRAND_IMG = {
  grok: "/assets/grok.png",
  antigravity: "/assets/antigravity.png",
};

/** 品牌图标：优先真 logo，没有就退回线条图标。 */
function brandIco(name, size = 18) {
  const img = BRAND_IMG[name];
  if (img) {
    return `<img src="${img}" width="${size}" height="${size}" alt="" `
      + `style="display:block;border-radius:50%;object-fit:contain">`;
  }
  return ico(name || "gpt", size);
}

// -------- 深浅色主题 --------
// 首屏的取值（显式选择 → 系统偏好）在 index.html 的 <head> 里就定好了，
// 这里只负责「切换 / 记住 / 把按钮图标刷新」。
// 为什么不在这里读系统偏好：脚本在样式表之后加载，等它执行完页面已经画过一帧，
// 会先亮后暗闪一下。
const THEME_KEY = "rabbit.theme";

function currentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function paintThemeButton() {
  const btn = $("#btnTheme");
  if (!btn) return;
  const dark = currentTheme() === "dark";
  // 图标显示「点一下会切到哪」：深色时给太阳，浅色时给月亮
  btn.innerHTML = ico(dark ? "sun" : "moon", 16);
  const label = dark ? "切到浅色" : "切到深色";
  btn.title = `${label}（Ctrl+Shift+L）`;
  btn.setAttribute("aria-label", label);
}

function applyTheme(theme) {
  const dark = theme === "dark";
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  try { localStorage.setItem(THEME_KEY, dark ? "dark" : "light"); } catch (e) { /* 隐私模式禁写，忽略 */ }
  paintThemeButton();
  // 有一部分颜色是 JS 用内联样式算出来的（头像色相牌 tintStyle），换主题后
  // 不重画就还是旧的浅色。route() 是只读渲染，重画一次最省事。
  // 弹窗在 #modal 里，不参与重画，开着弹窗切主题也不会被关掉。
  try {
    if (typeof route === "function") Promise.resolve(route()).catch(() => {});
  } catch (e) { /* 还没初始化完，忽略 */ }
  // 图表是 SVG、颜色写在 JS 里：告诉它一声，愿听的重绘就重绘
  try { document.dispatchEvent(new CustomEvent("theme:changed", { detail: { theme: currentTheme() } })); } catch (e) { /* 老浏览器 */ }
}

function toggleTheme() {
  applyTheme(currentTheme() === "dark" ? "light" : "dark");
}

const STATE = {
  route: "dashboard",
  overview: null,
  projects: [],
  agents: [],
  memories: [],
  reports: [],
  approvals: [],
  audit: [],
  settings: null,
  master: null,
  events: [],
  projectId: null,
  project: null,
  dag: null,
  assetCoverage: null,     // 项目资产覆盖统计
  todoItems: [],          // 项目推进链
  focusAgent: null,      // 从底栏协作助手跳过来时要高亮的 Agent
  memoryKind: "all",
  memorySel: new Set(),      // 记忆中心多选：放 STATE 里，跨 SSE 重绘不丢
  memoryGlobal: false,       // 是否做过「整体全选」（含列表外记录）
  reportSel: new Set(),      // 报告中心多选
  reportGlobal: false,
  identity: null,
  templates: [],
  policy: null,
  quota: null,
  thinking: "",
  thinkMode: "heuristic",
  settingsTab: "roe",
  quotaOpen: false,
  loading: false,
  boardGroup: "layer",
  boardPaused: false,
  skills: [],            // 技能包只读目录（设置页展示用）
};

// 统一状态入口：STATE 是历史名字，被几十处引用和若干测试钉死，不能改名。
// AppState 是它的别名，新代码用这个名字，逐步把状态变更收敛到一个对象。
const AppState = STATE;

// 分层说明（第 6 条）：本文件物理上仍是单文件，因为 tests/test_zero_cost_audit.py
// 用字符串钉死了 renderSessions/inline/TITLES/toggleTheme 等符号的位置。
// 逻辑上分三层，新增渲染函数请放到 ui-kit.js（纯 DOM 工具），状态/事件/请求留在本文件：
//   [渲染层] ico/tag/inline/mdToHtml/renderHeader/renderChipRow/renderSessions/renderDashboard
//   [状态层] STATE/AppState/loadOverview/loadProjects/loadProject
//   [事件层] ACTIONS/runAction/document.addEventListener/*/connectStream（app-boot.js）

// -------- 基础工具 --------
// 全站唯一 fetch 包装：统一 header / JSON 序列化 / 超时 / 错误码。
// 新代码一律走这里，别再手写 fetch().then(r=>r.json()).catch(...)。
async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  opts.headers = { ...(opts.headers || {}) };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  const timeout = options.timeout || 30000;
  delete opts.timeout;
  const ctl = typeof AbortController !== "undefined" ? new AbortController() : null;
  if (ctl) opts.signal = ctl.signal;
  const timer = ctl ? setTimeout(() => ctl.abort(), timeout) : null;
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    if (e && e.name === "AbortError") throw new Error(`请求超时（${timeout / 1000}s）：${path}`);
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    // 后端对未知路由统一回 {"error":"not found"}。这个词太贫瘠，用户只会以为
    // 功能坏了 —— 实际上多半是「加了新接口但后台服务没重启」。
    // 在这里补一句可操作的提示，所有新接口都受益，不用每个视图各写一遍。
    const raw = String(data.error || data.message || "");
    const msg = res.status === 404 && /^\s*not found\s*$/i.test(raw)
      ? `接口不存在（${path}）—— 若是刚加的功能，请重启后台服务再刷新`
      : raw || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.path = path;
    throw err;
  }
  return data;
}

function hueOf(name) {
  let h = 0;
  for (const ch of String(name || "?")) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return h;
}

function tintStyle(name, solid = false) {
  const h = hueOf(name);
  // solid：饱和底 + 白字（用于强调的头像位）
  if (solid) return `background:hsl(${h} 62% 55%);border-color:hsl(${h} 62% 48%)`;
  // 其余是「极浅色底 + 深色字」的色相牌。深色主题下必须整体压暗，
  // 否则深色界面上会浮出一堆发光的小方块 —— 色相保留，只是亮度翻转。
  if (document.documentElement.dataset.theme === "dark") {
    return `background:hsl(${h} 34% 20%);border-color:hsl(${h} 32% 30%);color:hsl(${h} 62% 74%)`;
  }
  return `background:hsl(${h} 76% 96%);border-color:hsl(${h} 55% 88%);color:hsl(${h} 46% 40%)`;
}

function esc(str) {
  return String(str ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* 步骤正文渲染：工具原始输出里常混着整段 `ls -l`（几十行 drwxr-xr-x）或整页
 * HTML/响应体，直接塞 <pre> 会把弹窗灌满、还让人误以为"执行过程就这堆垃圾"。
 * 这里识别「目录列表」压成一行摘要（可展开），超长输出只露前 N 行。
 * 与后端 backend/traces.py 的分层检索同源：噪音识别口径保持一致。 */
const LS_PERM_LINE = /^[d-][rwxstST-]{9}[.+@]?\s/;

function looksLikeListing(text) {
  const lines = String(text || "").split("\n").filter((l) => l.trim());
  if (lines.length < 4) return false;
  const ls = lines.filter((l) => LS_PERM_LINE.test(l.trim())).length;
  return ls / lines.length > 0.6;
}

/* 乱码残渣收尾：历史数据里存着 \uFFFD（agent 用 head -c 按字节截断、
 * 字符被劈开，桥当年用了 errors="replace"）。字节已经丢了不可逆，
 * 但界面不该给用户看一排方块 —— 统一显示成 …，表示"此处有截断"。 */
function cleanBrokenText(text) {
  return String(text == null ? "" : text).replace(/\uFFFD+/g, "…");
}

/* 连续重复行压缩：工具输出里常见「同一行刷 N 遍」（grep 残留、循环打印）。
 * 实测有一条执行把 `trace_holds_body` 连刷 8 行，占掉半屏却零信息量。 */
const _REPEAT_MIN = 5;

function compressRepeats(text) {
  const lines = String(text || "").split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    let j = i + 1;
    while (j < lines.length && lines[j] === lines[i]) j += 1;
    const n = j - i;
    if (n >= _REPEAT_MIN && lines[i].trim()) {
      out.push(`${lines[i]}    …（重复 ${n} 次）`);
    } else {
      for (let k = i; k < j; k += 1) out.push(lines[k]);
    }
    i = j;
  }
  return out.join("\n");
}

function stepBodyHtml(text, opts) {
  const maxLines = (opts && opts.maxLines) || 40;
  const maxChars = (opts && opts.maxChars) || 200;
  const s = compressRepeats(cleanBrokenText(text));
  if (!s.trim()) return "";

  // 清洗后只剩省略号：说明原文整个是乱码（字节被截断），
  // 别只甩一个 "…" 让人以为是程序坏了。
  if (!s.replace(/[…\s]/g, "")) {
    return `<div class="muted" style="font-size:11px">（原文在采集时被按字节截断，无法还原）</div>`;
  }
  if (looksLikeListing(s)) {
    const n = s.split("\n").filter((l) => l.trim()).length;
    return `<div class="step-listing"><span class="muted">目录列表（${n} 项）已折叠</span>
      <details><summary class="muted">展开原始输出</summary><pre class="step-pre">${esc(s)}</pre></details></div>`;
  }
  const lines = s.split("\n");
  // 单行超长的（命令 JSON 常见 300+ 字符）按字符截，否则会横向溢出被裁掉。
  const longest = lines.reduce((m, l) => Math.max(m, l.length), 0);
  if (lines.length > maxLines) {
    return `<pre class="step-pre">${esc(lines.slice(0, maxLines).join("\n"))}</pre>
      <details><summary class="muted">还有 ${lines.length - maxLines} 行，展开全部</summary><pre class="step-pre">${esc(s)}</pre></details>`;
  }
  if (longest > maxChars) {
    const head = lines.map((l) => (l.length > maxChars ? l.slice(0, maxChars) + "…" : l)).join("\n");
    return `<pre class="step-pre">${esc(head)}</pre>
      <details><summary class="muted">展开完整内容</summary><pre class="step-pre">${esc(s)}</pre></details>`;
  }
  return `<pre class="step-pre">${esc(s)}</pre>`;
}

function hhmmss(ts) {
  if (!ts) return "--:--:--";
  const m = String(ts).match(/T(\d{2}:\d{2}:\d{2})/);
  return m ? m[1] : String(ts).slice(11, 19);
}

// 取值助手：元素可能不在（弹窗已关、标签已切、项目列表为空），
// 直接 $(...).value 会在这些"正常但短暂"的状态下抛错，把整个动作打断。
function val(sel, fallback = "") {
  const el = $(sel);
  return el && el.value !== undefined && el.value !== null ? String(el.value) : fallback;
}

function dur(ms) {
  const n = Number(ms) || 0;
  if (n < 1000) return `${n}ms`;
  if (n < 60000) return `${(n / 1000).toFixed(1)}s`;
  return `${Math.floor(n / 60000)}m${Math.round((n % 60000) / 1000)}s`;
}

/** token 数的人类写法：1234 → 1.2k，1234567 → 1.23M。
 *
 *  `known` 为 false 时返回「未上报」而不是 0 —— 执行器没报用量和真的没花钱
 *  是两件事，界面上混成一个数会让人误判成本（后端 api._clean_task 的
 *  tokens_known 就是为这个准备的）。
 */
function fmtTok(n, known = true) {
  if (!known) return "未上报";
  const v = Number(n) || 0;
  if (v >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)}k`;
  return String(v);
}

/** token 用量的悬浮说明：输入/输出/缓存分开列，避免只看总数看不出成本结构。 */
function tokTitle(t) {
  if (!t || !t.tokens_known) {
    return "执行器没有上报本次用量（不是 0，是不知道）";
  }
  const parts = [`输入 ${fmtTok(t.tokens_prompt)}`, `输出 ${fmtTok(t.tokens_completion)}`];
  if (Number(t.tokens_cache) > 0) parts.push(`缓存 ${fmtTok(t.tokens_cache)}（单价约 1/10）`);
  parts.push(`名义合计 ${fmtTok(t.tokens_total)}`);
  const cache = Number(t.tokens_cache) || 0;
  if (cache > 0) {
    // 缓存不按新输入价算：直接看 total 会把账单放大好几倍
    const billable = Math.round((Number(t.tokens_prompt) || 0)
      + (Number(t.tokens_completion) || 0) + cache * 0.1);
    parts.push(`计费口径约 ${fmtTok(billable)}`);
  }
  const cost = Number(t.cost_usd);
  if (cost > 0) parts.push(`实际成本 $${cost.toFixed(3)} ≈ ¥${(cost * 7.2).toFixed(2)}`);
  if (Number(t.tokens_reported) > 1) parts.push(`含 ${t.tokens_reported} 次尝试`);
  return parts.join(" · ");
}

/** 项目级的「共 X token」小标。
 *
 *  `p.tokens` 由后端 `/api/projects/{id}` 汇总（见 api._project_tokens），
 *  三个数分别回答三个问题：任务加起来多少（对得上表格）、账上实付多少
 *  （含主 Agent 规划）、有多少任务根本没报。只显示一个总数的话，
 *  用户看到「合计比表格加起来多」会以为统计出错 —— 那是规划开销。
 */
function projTokChip(p) {
  const t = (p && p.tokens) || {};
  const total = Number(t.tasks_total) || 0;
  const cost = Number(t.cost_usd) || 0;
  if (!total && !cost) return "";
  const billable = Number(t.billable) || 0;
  const cache = Number(t.cache) || 0;
  const bits = [`名义 ${fmtTok(total)} token（任务合计）`];
  if (billable) bits.push(`计费口径约 ${fmtTok(billable)}`);
  if (cache) bits.push(`其中缓存命中 ${fmtTok(cache)}（单价约 1/10，不按新输入计）`);
  if (Number(t.spent) > total) bits.push(`账上实付含主 Agent 规划等：${fmtTok(t.spent)}`);
  if (cost > 0) bits.push(`实际成本 $${cost.toFixed(3)} ≈ ¥${(cost * 7.2).toFixed(2)}`);
  if (Number(t.unreported) > 0) bits.push(`${t.unreported} 个任务未上报用量（不参与合计）`);
  // 主视图优先给「钱」，其次「计费 token」。名义 total 放进悬浮说明 ——
  // 它含缓存，直接摆在台面上会被误读成烧钱（2000 万 vs 实际 100 万）。
  const head = cost > 0
    ? `¥${(cost * 7.2).toFixed(1)}`
    : (billable ? `计费 ${fmtTok(billable)}` : `共 ${fmtTok(total)} token`);
  return `<span class="tok-sum" title="${esc(bits.join(" · "))}">${ico("cpu", 12)}${head}</span>`;
}

function toast(msg, type = "ok") {
  const box = $("#toasts");
  while (box.children.length >= 3) box.firstChild.remove();
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

// -------- 事件委托 --------
// 页面按 CSP `script-src 'self'` 运行，内联 onclick / ondrag* 会被浏览器拒绝执行。
// 所有交互统一写成 data-act + data-args（JSON 数组，esc 后进属性），
// 由 document 上的一个监听器分发。参数只放后端生成的 id / 静态枚举，不放用户输入。
function actAttr(name, args = []) {
  return args && args.length
    ? `data-act="${name}" data-args="${esc(JSON.stringify(args))}"`
    : `data-act="${name}"`;
}

function goHash(hash) { location.hash = hash; }

let ACTIONS = null;
function buildActions() {
  ACTIONS = {
    relaunch, cancelProject, gotoAgent, gotoAgents, gotoProject, goHash,
    askDeleteSession, deleteSession, askDeleteTask, deleteTask,
    closeModal, openProject, openTask, openReport,
    viewJson, newProjectModal, healthAll, registerAgentModal, reviewMemory,
    setMemoryKind, memoryModal, decideApproval, archiveReport, saveDefaultTemplate,
    switchSettings, saveSettings: saveSettingsDebounced, quickDemo,
    searchTraces, viewTrace, traceStep, traceCompareToggle, traceCompareLoad, traceCompareStep,
    exportProject, openNewProjectWithTemplate, editTemplate, saveTaskTemplate, deleteTaskTemplate,
    refreshBridgeHealth, refreshConversation,
    savePolicyQuick, renderSettings, savePolicyJson, saveQuota,
    refreshMcp, removeMcp, removeWorker, addMcp, toggleMcpCard,
    saveMcpAllowlist, resetMcpAllowlist, allowAllMcpTools, toggleMcpAllow,
    retryTask, retryFailed, regenerateReport,
    archiveFromModal, downloadReport, fillDemo, createProject, registerAgent,
    catalogScan, catalogDiscover, catalogAdd, catalogRemove, catalogCopy, catalogCopyInstall, catalogRestart,
    catalogToggle, catalogOpen, catalogSetPath, catalogSavePath, purgeOfflineAgents,
    catalogGenericOpen, catalogGenericClose, catalogGenericSubmit, catalogGenericProbe,
    editAgentModal, updateAgent, apiConfigModal, saveApiConfig,
    saveMemory,
    toggleMemorySel, toggleMemoryAll, deleteMemorySelected,
    selectAllMemoryGlobal, clearMemorySel, bulkReviewMemory,
    toggleReportSel, toggleReportAll, selectAllReportGlobal, clearReportSel,
    bulkArchiveReport, deleteReportSelected,
    // 交战规则 / 编排分支 / 模型网关 / 项目凭据 / 项目 MCP 授权
    roeModal, saveRoe, credentialsModal, saveCredentials,
    mcpAuthModal, saveProjectMcp,
    saveRoeTemplate, resetRoeTemplate, previewRoeTemplate,
    fillRoeTemplateFromBuiltin, applyDefaultRoe,
    deriveChild, taskGate, sendTaskMessage,
    toggleAnalysisCard, confirmPlan, togglePlanConfirm,
    newTemplateModal, saveTemplate, deleteTemplate, toggleQuotaDetail,
    // 资产与发现浏览器
    openAssets, assetTab, assetKind, assetToggle, findingToggle, findingVerdict,
    // 顶栏深浅色切换
    toggleTheme,
  };
  return ACTIONS;
}

function runAction(el) {
  const act = el.dataset.act;
  if (!act) return;
  const table = ACTIONS || buildActions();
  const fn = table[act];
  if (!fn) { console.warn("unknown action:", act); return; }
  let args = [];
  if (el.dataset.args) {
    try { args = JSON.parse(el.dataset.args); } catch (err) { args = []; }
    if (!Array.isArray(args)) args = [];
  }
  fn(...args);
}

document.addEventListener("click", (e) => {
  const el = e.target && e.target.closest ? e.target.closest("[data-act]") : null;
  if (el) runAction(el);
});

// 目录搜索：只重绘卡片区，输入框本身不参与 innerHTML 替换，否则每敲一个字就丢焦点。
document.addEventListener("input", (e) => {
  if (!e.target || e.target.id !== "catalogFilter") return;
  STATE.CATALOG_STATE.filter = String(e.target.value || "");
  if (STATE.CATALOG_STATE.data) renderCatalog(STATE.CATALOG_STATE.data);
});

const STATUS_MAP = {
  Completed: ["ok", "已完成"], Failed: ["err", "失败"], Running: ["info", "执行中"],
  Assigned: ["info", "已分配"], Ready: ["mute", "就绪"], Blocked: ["mute", "阻塞"],
  "Waiting Approval": ["warn", "待审批"], Reviewing: ["purple", "审查中"],
  Retrying: ["warn", "重试中"], Planning: ["info", "规划中"], Draft: ["mute", "草稿"],
  Cancelled: ["mute", "已取消"], Paused: ["warn", "暂停"], online: ["ok", "在线"],
  "Partially Completed": ["warn", "部分完成"],
  offline: ["err", "离线"], busy: ["warn", "繁忙"], pending: ["warn", "待审核"],
  approved: ["ok", "已入库"], rejected: ["err", "已驳回"], expired: ["mute", "已失效"],
};

function tag(status) {
  const [cls, label] = STATUS_MAP[status] || ["mute", status || "-"];
  return `<span class="tag ${cls}">${esc(label)}</span>`;
}

// -------- 极简 Markdown --------
function mdToHtml(md) {
  const src = String(md || "").replace(/\r\n/g, "\n");
  const blocks = src.split(/```/);
  let out = "";
  blocks.forEach((block, idx) => {
    if (idx % 2 === 1) {
      out += `<pre><code>${esc(block.replace(/^\w*\n/, ""))}</code></pre>`;
      return;
    }
    const lines = block.split("\n");
    let html = "";
    let inList = false;
    let inTable = false;
    const closeList = () => { if (inList) { html += "</ul>"; inList = false; } };
    const closeTable = () => { if (inTable) { html += "</tbody></table>"; inTable = false; } };
    lines.forEach((raw) => {
      const line = raw.trimEnd();
      if (!line.trim()) { closeList(); closeTable(); return; }
      if (/^\|.*\|$/.test(line)) {
        const cells = line.split("|").slice(1, -1).map((c) => c.trim());
        if (/^[\s\-:|]+$/.test(line)) return;
        if (!inTable) {
          closeList();
          html += `<table><thead><tr>${cells.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`;
          inTable = true;
        } else {
          html += `<tr>${cells.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`;
        }
        return;
      }
      closeTable();
      const head = line.match(/^(#{1,4})\s+(.*)$/);
      if (head) { closeList(); html += `<h${head[1].length}>${inline(head[2])}</h${head[1].length}>`; return; }
      if (/^(-{3,}|\*{3,})$/.test(line.trim())) { closeList(); html += "<hr/>"; return; }
      const li = line.match(/^\s*[-*+]\s+(.*)$/);
      if (li) {
        if (!inList) { html += "<ul>"; inList = true; }
        html += `<li>${inline(li[1])}</li>`;
        return;
      }
      closeList();
      html += `<p>${inline(line)}</p>`;
    });
    closeList();
    closeTable();
    out += html;
  });
  return `<div class="md">${out}</div>`;
}

function inline(text) {
  return esc(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*]+)\*/g, "<em>$1</em>")
    // 链接协议白名单：模型输出里的 [text](url) 不可信，javascript:/data:/vbscript:
    // 一旦进 href 就是 XSS。只放行 http(s)、站内绝对路径与锚点，其余降级成纯文本。
    // 注意 text 已经被上面的 esc() 处理过，label/url 都是转义后的安全串。
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_m, label, url) => {
      const u = String(url).trim();
      if (!/^(https?:\/\/|\/|#)/i.test(u)) return `${label} (${u})`;
      return `<a href="${u}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });
}

// -------- 渲染外壳 --------
function paintIcons() {
  $$(".nav a").forEach((a) => {
    const span = a.querySelector(".ico");
    if (span && !span.dataset.done) {
      span.innerHTML = ico(a.dataset.icon, 16);
      span.dataset.done = "1";
    }
  });
}

function setActiveNav() {
  // 攻击图 / 主 Agent 会话是项目子视图，侧栏已无独立入口 —— 归到「项目流程」这一节高亮，
  // 否则从项目里点进去侧栏一片灰，看起来像跳出了项目。
  const section = (STATE.route === "graph" || STATE.route === "chat" || STATE.route === "flow") ? "tasks" : STATE.route;
  $$(".nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === `#/${section}`));
}

// 每个视图的 [标签, 标题, 副标题]
const TITLES = {
  dashboard: ["总览", "控制总览", "系统实时状态、项目进度与最近事件"],
  tasks: ["项目", "项目流程", "执行者 → 分析整合 → 结果去向"],
  graph: ["可视化", "攻击图", "目标 → 主机 → 服务 → 接口 → 发现，随任务实时生长"],
  flow: ["编排", "任务流程图", "主 Agent 分派 + 上下游依赖"],
  agents: ["注册表", "Agent 池", "先按能力过滤，再加权评分派单"],
  chat: ["引导", "主 Agent 会话", "给主 Agent 发消息，引导探索方向或下达任务"],
  memory: ["长期记忆", "记忆中心", "审核、检索与失效治理"],
  security: ["策略", "安全审批", "硬拒 → 范围 → 风险 → 人工审批"],
  reports: ["交付", "报告中心", "证据、发现项与多模板导出"],
  assets: ["资产", "资产与发现", "按项目查看资产清单与发现项，支持类型筛选与搜索"],
  mcp: ["外部工具", "MCP 工具网关", "已接入的 MCP Server 与工具清单，可展开查看"],
  traces: ["检索", "执行检索", "按关键词找「哪次执行里提到过它」——查证据用这里；读协作过程用集合会话"],
  stats: ["统计", "工具用量统计", "聚合工具调用次数，识别高频与高故障工具"],
  templates: ["模板", "任务模板市场", "预设目标、ROE 与配置，一键创建项目"],
  bridges: ["运维", "Bridge 健康检查", "心跳新鲜度、在飞任务、调用次数与最近错误"],
  conversation: ["协作", "Agent 集合会话", "读协作过程：主 Agent 分工 → 子 Agent 收到 → 返回，按时间线重组成对话（按关键词查证据去「执行检索」）"],
  settings: ["配置", "系统设置", "定时重扫、报告与成本、外部接入"],
};

// 模型 chip 条已移除：模型切换统一走 系统设置 → 模型与调度（provider 目录）

function renderHeader() {
  const box = $("#projHead");
  if (!box) return;
  const [tagDefault, titleDefault, subDefault] = TITLES[STATE.route] || ["RabbitAgents", "控制中心", ""];
  let tag = tagDefault, title = titleDefault, meta = "", tools = "";

  if (STATE.route === "tasks" && STATE.project) {
    const p = STATE.project;
    const tasks = p.tasks || [];
    const done = tasks.filter((t) => t.status === "Completed").length;
    const failed = tasks.filter((t) => t.status === "Failed").length;
    const running = tasks.filter((t) => ["Running", "Assigned", "Retrying", "Reviewing"].includes(t.status)).length;
    const waiting = tasks.filter((t) => t.status === "Waiting Approval").length;
    const agents = new Set((STATE.dag?.nodes || []).map((n) => n.agent).filter(Boolean));
    const groups = (STATE.boardGroup === "agent"
      ? agents.size
      : new Set((STATE.dag?.nodes || []).map((n) => n.layer)).size) || 0;
    tag = p.status === "Completed" ? "已完成" : p.status === "Failed" ? "已失败" : p.status === "Partially Completed" ? "部分完成" : "进行中";
    title = p.name;
    const live = running ? `<span><i class="sdot run"></i>${running} 个任务执行中</span>`
      : waiting ? `<span><i class="sdot warn"></i>${waiting} 个任务待审批</span>`
      : `<span><i class="sdot"></i>${done}/${tasks.length} 任务完成${failed ? ` · ${failed} 失败` : ""}</span>`;
    meta = `<b>${agents.size} 执行者</b><span>${groups} 分组</span>${live}`;
    // 攻击图 / 主 Agent 会话都是项目级视图：入口跟着项目走，不再占全局侧栏。
    // 用 goHash 走既有 hash 路由，两个组件本身不用改；从那里靠头部「返回项目流程」回来。
    tools = `
      <button class="btn small ph-nav nav-graph" ${actAttr("goHash", ["#/graph"])}
              title="查看本项目的攻击图：目标 → 主机 → 服务 → 接口 → 发现"><span class="ic">${ico("tree", 14)}</span>攻击图</button>
      <button class="btn small ph-nav nav-flow" ${actAttr("goHash", ["#/flow"])}
              title="查看本项目的任务流程图：主 Agent 分派 + 上下游依赖"><span class="ic">${ico("branch", 14)}</span>任务流程图</button>
      <button class="btn small ph-nav nav-chat" ${actAttr("goHash", ["#/chat"])}
              title="给主 Agent 发消息，引导本项目的探索方向"><span class="ic">${ico("chat", 14)}</span>主 Agent 会话</button>
      <span class="ph-sep" aria-hidden="true"></span>
      <select class="chip" id="boardGroup" title="执行者分组方式" style="padding-right:6px">
        <option value="layer" ${STATE.boardGroup !== "agent" ? "selected" : ""}>按层级分组</option>
        <option value="agent" ${STATE.boardGroup === "agent" ? "selected" : ""}>按 Agent 分组</option>
      </select>
      <button class="chip ${STATE.boardPaused ? "" : "active"}" id="btnFlow" title="暂停/恢复连线动效">
        <span class="ic">${ico(STATE.boardPaused ? "play" : "pause", 12)}</span>
        <span>${STATE.boardPaused ? "恢复动效" : "暂停动效"}</span>
      </button>
      <button class="btn small ghost" ${actAttr("roeModal", [p.id])}>交战规则</button>
      <button class="btn small ghost" ${actAttr("exportProject", [p.id])} title="汇总发现/裁决/攻击图为 Markdown 下载">汇总导出</button>
      <button class="btn small ghost" ${actAttr("relaunch", [p.id])}>重新规划</button>
      <button class="btn small ghost" ${actAttr("cancelProject", [p.id])}>取消</button>`;
  } else {
    const c = (STATE.overview || {}).counts || {};
    const extra = {
      dashboard: [`<b>${c.projects ?? 0} 项目</b>`, `<span>${c.tasks ?? 0} 任务</span>`, `<span>${c.executions ?? 0} 次执行</span>`, `<span><i class="sdot ${c.inflight ? "run" : ""}"></i>${c.inflight ?? 0} 线程执行中</span>`],
      agents: [`<b>${c.agents_online ?? 0}/${c.agents_total ?? 0} 在线</b>`, `<span>成功率 ${c.executions ? Math.round((c.success_rate || 0) * 100) + "%" : "—"}</span>`, `<span>平均 ${dur(c.avg_latency_ms)}</span>`],
      conversation: [`<b>${c.agents_online ?? 0} Agent 在线</b>`, `<span>${(STATE.events || []).length} 条本次会话事件</span>`],
      memory: [`<b>${c.pending_memories ?? 0} 待审</b>`, `<span>审核后才进入检索池</span>`],
      security: [`<b>${c.pending_approvals ?? 0} 待审批</b>`, `<span>越界动作一律硬拒</span>`],
      reports: [
        `<b>${(STATE.reports || []).filter((r) => !r.archived_at).length} 在架</b>`,
        `<span>${(STATE.reports || []).filter((r) => r.archived_at).length} 在归档箱</span>`,
        `<span>${(STATE.templates || []).length} 套模板</span>`,
      ],
      settings: [`<b>${STATE.master?.planner_ready ? "主 Agent 拆解" : "未设主 Agent"}</b>`, `<span>${esc(STATE.master?.planner_name || "到 Agent 池设置主 Agent")}</span>`],
    }[STATE.route] || [];
    meta = extra.join("") || esc(subDefault);
    // 攻击图 / 主 Agent 会话从项目工具条进来，头部要说明「这是哪个项目」并给出回去的路。
    // 侧栏已经没有它们的入口了，没有这个按钮就等于进去出不来。
    if (STATE.route === "graph" || STATE.route === "chat" || STATE.route === "flow") {
      const pname = STATE.project && STATE.project.name;
      meta = pname
        ? `<b>${esc(pname)}</b><span>${esc(subDefault)}</span>`
        : esc(subDefault);
      tools = `<button class="btn small" ${actAttr("goHash", ["#/tasks"])}>← 返回项目流程</button>`;
    }
  }

  const sig = [STATE.route, title, tag, meta, tools, STATE.boardGroup, STATE.boardPaused].join("|");
  if (box.dataset.sig === sig) return;
  // 下拉框/输入框正在交互时不重建，避免 SSE 刷新把展开的选项关掉
  const ae = document.activeElement;
  if (ae && box.contains(ae) && (ae.tagName === "SELECT" || ae.tagName === "INPUT")) return;
  box.dataset.sig = sig;

  box.innerHTML = `
    <div class="projhead">
      <div class="ph-top">
        <span class="ph-tag">${esc(tag)}</span>
        <h1 class="ph-title" title="${esc(title)}">${esc(title)}</h1>
        <div class="ph-tools">${tools}</div>
      </div>
      <div class="ph-meta">${meta}</div>
    </div>`;

  const gsel = $("#boardGroup");
  if (gsel) gsel.addEventListener("change", (e) => { STATE.boardGroup = e.target.value; renderTasks(); });
  const bflow = $("#btnFlow");
  if (bflow) bflow.addEventListener("click", toggleFlow);
}

// 规划模式 chip：模型切换走系统设置（provider 目录 / Base URL），这里只展示当前状态
function renderChipRow() {
  const master = STATE.master || {};
  const mode = $("#chipMode");
  if (mode) mode.innerHTML = `<span>${master.planner_ready ? `主 Agent 拆解 · ${esc(master.planner_name)}` : "未设主 Agent · 无法规划"}</span>`;
}

function renderQuota() {
  const q = STATE.quota;
  const ring = $("#quotaRing"), pct = $("#quotaPct"), text = $("#quotaText");
  if (!ring || !pct || !text) return;
  if (!q) { text.textContent = "读取中…"; return; }
  const used = (q.prompt_tokens || 0) + (q.completion_tokens || 0);
  const budget = q.budget_per_project || 0;
  const ratio = budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) : 0;
  ring.style.setProperty("--p", ratio);
  pct.textContent = budget > 0 ? `${ratio}%` : `${q.calls || 0}`;
  $("#quotaBox").title = budget > 0
    ? `项目 Token 预算 ${budget.toLocaleString()}，已用 ${used.toLocaleString()}`
    : "未设置项目 Token 预算（系统设置 → 配额）";
  text.textContent = budget > 0
    ? `${used.toLocaleString()} / ${budget.toLocaleString()} tok`
    : `未设预算 · ${q.calls || 0} 次调用`;
}

// 协作助手 = Agent 池的真实投影（2026-11-12 起位于底部交接栏）。
// 这里不再塞写死的占位头像：底栏显示的就是平台里真实存在的 Agent，
// 状态（在线/忙碌/离线）、并发占用、正在执行的任务都跟 Agent 池同源同刷新。
// 品牌图标只在名字对得上时借用（WorkBuddy / dsh / Claude Code / pi），
// 对不上的用首字母色块，免得把一个不存在的 Agent 画成"已接入"。
//
// 顺序有讲究：先匹配具体品牌，再匹配宽泛的。比如 "Claude Code" 同时含
// claude 与 code，若 codebuddy 规则排在前面就会被误判成 WorkBuddy 图标。
const ASSIST_ICONS = [
  { match: /claude/i, img: "/assets/claude.png" },
  { match: /workbuddy|codebuddy/i, img: "/assets/workbuddy.png" },
  { match: /\bpi\b|pi[-_]?agent/i, img: "/assets/pi.png" },
  { match: /deepseek|dsh|harness/i, img: "/assets/deepseek.png" },
  { match: /codex/i, img: "/assets/codex.png" },
  { match: /grok/i, img: "/assets/grok.png" },
  { match: /antigravity/i, img: "/assets/antigravity.png" },
  // 主 Agent / 编排者：RabbitAgents 自己的兔子标
  { match: /rabbit|master|orchestrator/i, img: "/assets/rabbit-logo-128.png" },
];

function assistIconFor(name) {
  const hit = ASSIST_ICONS.find((p) => p.match.test(String(name || "")));
  return hit ? hit.img : "";
}

/* Agent → 桥 provider：endpoint 是 cli://<provider>，这是注册时写死的硬字段；
   名字只是展示文案，拿名字猜 provider 迟早被重命名坑死。 */
function agentApiProvider(a) {
  const ep = String((a && a.endpoint) || "");
  const m = ep.match(/^cli:\/\/([^/?#]+)/);
  return m ? m[1].toLowerCase() : "";
}

function agentStatusOf(a) {
  if (a.status === "busy" || a.running > 0) return "busy";
  return a.status === "online" ? "online" : "offline";
}

function assistTooltip(a) {
  const st = agentStatusOf(a);
  const label = { online: "在线", busy: "执行中", offline: "离线" }[st];
  const m = a.metrics || {};
  const rate = m.total ? Math.round((m.success_rate || 0) * 100) : 0;
  const rateTxt = m.total ? `成功率 ${rate}%` : "成功率 —（尚无执行记录）";
  const lines = [
    `${a.name} · ${a.kind || "agent"} · ${label}`,
    `并发 ${a.running || 0}/${a.max_concurrency || 0} · 执行 ${m.total || 0} 次 · ${rateTxt}`,
  ];
  if ((a.busy_tasks || []).length) lines.push(`正在执行：${a.busy_tasks.join("、")}`);
  if (st === "offline") lines.push("未接入／已离线（外部运行时需启动对应桥）");
  lines.push("点击查看 Agent 池");
  return lines.join("\n");
}

function renderAssist() {
  const box = $("#assistRow");
  if (!box) return;
  const agents = STATE.agents || [];
  if (!agents.length) {
    box.innerHTML = `<div class="col-empty">暂无 Agent</div>`;
    return;
  }
  // 排序：执行中 → 在线 → 离线；同档按已执行次数多的靠前。
  // 离线的不该挤占前排，免得挡住真正在干活的。
  const rank = { busy: 0, online: 1, offline: 2 };
  const sorted = agents.slice().sort((x, y) => {
    const d = rank[agentStatusOf(x)] - rank[agentStatusOf(y)];
    if (d) return d;
    return ((y.metrics || {}).total || 0) - ((x.metrics || {}).total || 0);
  });
  // 有多少显示多少，不做「只露 3 个 + 更多」的截断。
  // 截断的问题是它把「有几个终端在协作」这个关键信息藏进了「+1」里 ——
  // 而这恰恰是用户最想一眼看清的东西。底栏是横向单行，超宽时横向滚动，
  // 一个都不藏。
  const shown = sorted;

  const cells = shown.map((a) => {
    const st = agentStatusOf(a);
    const img = assistIconFor(a.name);
    const label = String(a.name || "?").split(/\s+/)[0];
    const inner = img
      ? `<img src="${img}" alt="${esc(label)}" draggable="false" />`
      : esc(label.slice(0, 1));
    const load = (a.running || 0) > 0
      ? `<span class="load">${a.running}/${a.max_concurrency}</span>` : "";
    return `<div class="who ${st}" title="${esc(assistTooltip(a))}" ${actAttr("gotoAgent", [a.id])}>
      <span class="ph" style="${img ? "" : tintStyle(a.name || "?")}">${inner}${load}</span>
      <small>${esc(label)}</small></div>`;
  });
  // 底栏用 flex 横排 + overflow-x:auto，不再需要按数量算 grid 列数。
  // 清掉旧版本可能遗留的内联列宽，免得迁移前的缓存页面还残留 grid 布局。
  box.style.removeProperty("grid-template-columns");
  box.innerHTML = cells.join("");
}

// 底栏点某个协作助手 → 跳 Agent 池并高亮那张卡
function gotoAgent(id) {
  STATE.focusAgent = id;
  location.hash = "#/agents";
}

/**
 * 当前主 Agent（用户在 Agent 池指定的那个），没有则 null。
 *
 * 注意与 `STATE.master` 区分：那是**平台规划器**（Rabbit Master）的快照，
 * 含 planner_ready / planner_name（= 当前主 Agent）与 modules 字段。
 * 早期界面把两者混成一个，导致用户设了 dsh 却在设置页看到 "Rabbit Master"。
 */
function masterAgentOf() {
  return (STATE.agents || []).find((a) => (a.role || "") === "master") || null;
}

/**
 * 跳到 Agent 池（不聚焦具体某个）。
 * 设置页的「主 Agent」只显示状态，切换动作留在 Agent 池 ——
 * 那里能看到全部候选与各自的能力，比在设置页下拉选更不容易选错。
 */
function gotoAgents() {
  STATE.focusAgent = "";
  location.hash = "#/agents";
}

function renderSessions() {
  const box = $("#sessionList");
  if (!box) return;
  const list = STATE.projects || [];
  const more = $("#sessMore");
  if (more) more.textContent = list.length ? `${list.length} 个` : "";
  // 首屏未取到数据先显示骨架，避免「突然出现」与 innerHTML 清空闪烁。
  if (STATE.loading && !list.length) {
    if (window.UiKit) UiKit.showSkeleton(box, 6, "list");
    else box.innerHTML = `<div class="col-empty">加载中…</div>`;
    return;
  }
  if (!list.length) {
    // 空状态引导：明确告诉用户下一步做什么，而不是留一块空白。
    box.innerHTML = (window.UiKit ? UiKit.emptyStateHtml({
      icon: "+", title: "还没有会话", hint: "点击右上角「新建项目」开始第一次评估", action: "新建项目", act: "quickDemo",
    }) : `<div class="col-empty">还没有会话</div>`);
    return;
  }
  // 同名项目（比如反复点「一键演示」）靠开始时间区分，否则列表里两行一模一样
  const nameCount = {};
  list.forEach((p) => { nameCount[p.name] = (nameCount[p.name] || 0) + 1; });
  box.innerHTML = list.map((p) => {
    const total = p.task_total || 0;
    const done = (p.task_stats || {}).Completed || 0;
    const running = p.status === "Running" || p.status === "Planning";
    const dup = nameCount[p.name] > 1;
    const head = dup ? `${hhmmss(p.created_at).slice(0, 5)} · ` : "";
    const sub = head + (running ? `${total} 个任务执行中` : `${done}/${total} 完成 · ${PSTATUS[p.status] || p.status}`);
    return `<div class="sess ${p.id === STATE.projectId ? "active" : ""}" ${actAttr("gotoProject", [p.id])} title="${esc(p.goal || p.name)}">
      <span class="ph" style="${tintStyle(p.name)}">${esc(String(p.name || "?").slice(0, 1))}</span>
      <span class="tx"><b>${esc(p.name)}</b><small>${esc(sub)}</small></span>
      <span class="st ${running ? "running" : ""}"></span>
      <button class="sess-del" title="删除这个会话" aria-label="删除会话"
              ${actAttr("askDeleteSession", [p.id])}>×</button>
    </div>`;
  }).join("");
}

// -------- 删除会话 --------
function askDeleteSession(pid) {
  const p = (STATE.projects || []).find((x) => x.id === pid);
  if (!p) { toast("这个会话已经不在了，刷新一下列表", "warn"); return; }
  const running = ["Running", "Planning"].includes(p.status);
  const stats = p.task_stats || {};
  const total = p.task_total || 0;
  const label = PSTATUS[p.status] || p.status || "-";
  showModal(`
    <div class="modal-head"><h2>删除会话</h2><button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <p style="margin:0 0 10px;font-size:13px"><b>${esc(p.name)}</b>
        <span class="tag ${running ? "warn" : "mute"}" style="margin-left:6px">${esc(label)}</span></p>
      <p class="muted" style="font-size:12px;line-height:1.8;margin:0 0 10px">
        会一并删除该会话下的 <b>${total}</b> 个任务（已完成 ${stats.Completed || 0}）及其执行记录、
        依赖边、报告、审批单与规划版本；长期记忆里挂在这个项目下的条目也会清掉。<br />
        事件流水与审计日志<b>保留</b>，历史仍可追溯。
      </p>
      ${running ? `<p class="muted" style="font-size:12px;color:var(--warn);margin:0">
        该会话正在运行。删除后调度器会在下一个 tick 直接跳过它，正在执行的任务不会再回报结果。</p>` : ""}
      <p class="muted" style="font-size:12px;color:var(--err);margin:10px 0 0">此操作不可撤销。</p>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn danger" id="btnDelSess" ${actAttr("deleteSession", [p.id])}>确认删除</button>
    </div>`);
}

async function deleteSession(pid) {
  const btn = $("#btnDelSess");
  if (btn) { btn.disabled = true; btn.textContent = "删除中…"; }
  closeModal();
  // 乐观更新：先把列表里的行淡出，接口失败由 optimisticRemove 自动还原。
  const row = Array.from(document.querySelectorAll("#sessionList .sess"))
    .find((el) => (el.dataset.args || "").includes(pid));
  const doDelete = async () => {
    await api(`/api/projects/${pid}`, { method: "DELETE" });
    toast("会话已删除");
    if (STATE.projectId === pid) { STATE.projectId = ""; STATE.project = null; STATE.dag = null; }
    await loadOverview();
    setNavCounts();
    renderSessions();
    renderAssist();
    if (STATE.route === "tasks") await renderTasks();
    else renderHeader();
  };
  try {
    if (window.UiKit && row) {
      await UiKit.optimisticRemove(row, doDelete, (e) => toast(`删除失败：${e.message}`, "err"));
    } else {
      await doDelete();
    }
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = "确认删除"; }
    // optimisticRemove 的 onFail 已经提示过，避免重复弹 toast
    if (!window.UiKit || !row) toast(`删除失败：${e.message}`, "err");
  }
}

const PSTATUS = {
  Completed: "已完成", Running: "运行中", Planning: "规划中", Failed: "已失败",
  "Partially Completed": "部分完成", Cancelled: "已取消", Paused: "已暂停",
};

function gotoProject(pid) {
  STATE.projectId = pid;
  if (STATE.route === "tasks") renderTasks();
  else location.hash = "#/tasks";
}

// 底部交接栏：把最近事件翻译成「谁把材料交给谁」
function renderHandoff() {
  const body = $("#hdBody");
  if (!body) return;
  const evs = (STATE.events || []).slice(-3);
  const last = evs[evs.length - 1];
  // 事件里的 actor / payload 可能来自 Agent 名（用户可控），插入 innerHTML 前必须 esc；
  // 后端 task.assigned 的字段名是 agent_name（历史上写过 agent，保留兜底）
  const conf = {
    "task.assigned": ["派单", (e) => `${esc(e.actor || "调度器")} <span class="arr">→</span> ${esc(e.payload?.agent_name || e.payload?.agent || "Agent")}`],
    "task.completed": ["交接", (e) => `${esc(e.actor || "Agent")} <span class="arr">→</span> Rabbit Master`],
    "task.failed": ["异常", (e) => `${esc(e.actor || "Agent")} <span class="arr">→</span> 重试队列`],
    "report.generated": ["入库", () => `Rabbit Master <span class="arr">→</span> 报告中心`],
    "report.archived": ["归箱", () => `Rabbit Master <span class="arr">→</span> 归档箱`],
    "report.restored": ["取回", () => `归档箱 <span class="arr">→</span> 报告在架`],
    "project.completed": ["归档", () => `Rabbit Master <span class="arr">→</span> 结果去向`],
  };
  const pick = [...evs].reverse().find((e) => conf[e.type]);
  let lines = "";
  if (pick) {
    const [k, fn] = conf[pick.type];
    lines += `<div class="hd-line"><span class="k">${k}</span><span class="v">${fn(pick)} · ${esc(cleanBrokenText(pick.message || ""))}</span></div>`;
  } else {
    lines += `<div class="hd-line"><span class="k">交接</span><span class="v">暂无交接事件</span></div>`;
  }
  if (last) {
    lines += `<div class="hd-line"><span class="k">事件</span><span class="v">${hhmmss(last.ts)} · ${esc(cleanBrokenText((last.message || "").slice(0, 90)))}</span></div>`;
  }
  body.innerHTML = lines;
  const pill = $("#hdPill");
  if (pill) pill.textContent = (STATE.events || []).length ? `${STATE.events.length} 条` : "待连接";
  const tools = $("#hdTools");
  if (tools && !tools.dataset.done) {
    tools.innerHTML = `<button class="btn small ghost" ${actAttr("goHash", ["#/conversation"])}>全部事件</button>`;
    tools.dataset.done = "1";
  }
}

function setNavCounts() {
  const c = (STATE.overview || {}).counts || {};
  const map = {
    dashboard: c.projects,
    tasks: c.tasks,
    agents: c.agents_total,
    memory: c.pending_memories,
    security: c.pending_approvals,
    reports: (STATE.reports || []).length || null,
    settings: null,
  };
  $$(".nav a").forEach((a) => {
    const route = (a.getAttribute("href") || "").replace("#/", "");
    const el = a.querySelector(".cnt");
    if (!el) return;
    const v = map[route];
    el.textContent = v === null || v === undefined ? "" : String(v);
  });
}

function renderShell() {
  renderChipRow();
  renderQuota();
  renderAssist();
  renderSessions();
  renderHandoff();
  setNavCounts();
  updateChips();
}

function updateChips() {
  const ov = STATE.overview;
  if (!ov) return;
  $("#chipInflight").innerHTML = `<i class="dot ${ov.counts.inflight ? "live" : ""}"></i><span>${ov.counts.inflight} 执行中</span>`;
  $("#chipApprovals").innerHTML = `<i class="dot warn"></i><span>${ov.counts.pending_approvals} 待审批</span>`;
  const mode = STATE.master?.planner_ready ? `主 Agent 拆解 · ${STATE.master.planner_name}` : "未设主 Agent";
  $("#masterMode").textContent = mode;
  $("#masterChip").querySelector(".dot").style.background = STATE.master?.planner_ready ? "var(--accent)" : "var(--warn)";
}

// -------- 数据拉取 --------
async function loadOverview() {
  const data = await api("/api/overview");
  STATE.overview = data;
  STATE.projects = data.projects || [];
  STATE.agents = data.agents || [];
  STATE.master = data.master || STATE.master;
  renderShell();
}

async function loadQuota() {
  try {
    const data = await api("/api/quota");
    STATE.quota = data.quota || null;
    renderQuota();
  } catch (e) { /* 配额只是装饰，取不到不影响主流程 */ }
}

async function loadAll() {
  try {
    await loadOverview();
    if (STATE.route === "tasks") await loadProjects();
  } catch (err) {
    toast(`加载失败：${err.message}`, "err");
  }
}

async function loadProjects() {
  const data = await api("/api/projects");
  STATE.projects = data.projects || [];
  // 选中的会话被删掉后要能自动落到下一个，否则整页都在读一个不存在的项目
  if (STATE.projectId && !STATE.projects.some((p) => p.id === STATE.projectId)) {
    STATE.projectId = "";
    STATE.project = null;
    STATE.dag = null;
  }
  if (!STATE.projectId && STATE.projects.length) STATE.projectId = STATE.projects[0].id;
  if (STATE.projectId) await loadProject(STATE.projectId);
}

async function loadProject(pid) {
  const [{ project }, dag] = await Promise.all([api(`/api/projects/${pid}`), api(`/api/projects/${pid}/dag`)]);
  STATE.project = project;
  STATE.dag = dag;
  // 资产覆盖 + 推进链。
  // 拉失败不影响看板 —— 这两块是增强信息，不是必需数据。
  try {
    const [assetsRes, todoRes] = await Promise.all([
      api(`/api/projects/${pid}/assets`),
      api(`/api/projects/${pid}/todolist`),
    ]);
    STATE.assetCoverage = assetsRes.coverage || null;
    STATE.todoItems = todoRes.items || [];
  } catch (e) { /* 老后端没有这两个接口，看板照常显示 */ }
}

// -------- Dashboard --------
function renderDashboard() {
  const ov = STATE.overview || { counts: {}, task_states: {}, projects: [], agents: [], events: [] };
  const c = ov.counts;
  const completed = ov.task_states?.Completed || 0;
  const failed = ov.task_states?.Failed || 0;
  const total = Object.values(ov.task_states || {}).reduce((a, b) => a + b, 0);
  const master = STATE.master || {};

  const stats = [
    ["项目总数", c.projects ?? 0, `${ov.projects.filter((p) => p.status === "Running").length} 个运行中`, "accent"],
    ["任务完成率", total ? `${Math.round((completed / total) * 100)}%` : "—", `${completed}/${total} 任务`, "ok"],
    ["在线 Agent", `${c.agents_online ?? 0}<small>/${c.agents_total ?? 0}</small>`, "动态注册 · 能力匹配", ""],
    ["执行成功率", c.executions ? `${Math.round((c.success_rate || 0) * 100)}%` : "—", `${c.executions || 0} 次执行`, "warn"],
    // 全局真实开销：只有执行器回报过用量才会计入，所以「次」这个数比执行次数少是正常的。
    ["Token 总消耗", c.tokens_calls ? fmtTok(c.tokens_total) : "—",
      c.tokens_calls
        ? `${c.tokens_calls} 次上报${c.cost_usd ? ` · $${Number(c.cost_usd).toFixed(2)}` : ""}`
        : "还没有执行器上报用量", ""],
  ];

  const projectsHtml = ov.projects.length
    ? ov.projects.slice(0, 6).map(projectCard).join("")
    : `<div class="empty">还没有项目。点右上角「新建项目」，或到 System Settings 用演示目标一键开跑。</div>`;

  const agentsHtml = ov.agents.map((a) => `
    <div class="row" style="padding:8px 2px;border-bottom:1px solid var(--line)">
      <span class="avatar" style="width:26px;height:26px;font-size:10px">${esc(a.name.slice(0, 2))}</span>
      <div style="min-width:0;flex:1">
        <div style="font-size:12px">${esc(a.name)}</div>
        <div class="muted" style="font-size:10.5px">${esc(a.kind)} · 并发 ${a.running}/${a.max_concurrency}</div>
      </div>
      ${tag(a.status)}
    </div>`).join("") || `<div class="empty">无 Agent</div>`;

  $("#view").innerHTML = `
    <div class="grid cols-4" style="margin-bottom:14px">
      ${stats.map(([k, v, d, cls]) => `<div class="card stat ${cls}"><span class="k">${k}</span><span class="v">${v}</span><span class="d">${esc(d)}</span></div>`).join("")}
    </div>

    <div class="card" style="margin-bottom:14px;padding:13px 16px;display:flex;gap:14px;align-items:center;flex-wrap:wrap">
      <div class="row" style="gap:10px">
        <span class="tag info">Rabbit Master</span>
        <span style="font-size:12px" class="muted">规划器</span>
        <b style="font-size:12.5px">${master.planner_ready ? `拆解：${esc(master.planner_name)}` : "未设主 Agent"}</b>
      </div>
      <div class="row" style="gap:8px">
        <span class="tag purple">主 Agent</span>
        ${masterAgentOf()
          ? `<b style="font-size:12.5px">${esc(masterAgentOf().name)}</b>`
          : `<b style="font-size:12.5px;color:#8a6520">未指定</b>`}
      </div>
      <div class="spacer"></div>
      <div class="row muted" style="gap:14px;font-size:11.5px">
        <span>平均耗时 <b style="color:var(--text)">${dur(c.avg_latency_ms)}</b></span>
        <span>待审记忆 <b style="color:var(--warn)">${c.pending_memories ?? 0}</b></span>
        <span>待审批 <b style="color:var(--warn)">${c.pending_approvals ?? 0}</b></span>
      </div>
    </div>

    <div class="split">
      <div style="display:flex;flex-direction:column;gap:14px;min-width:0">
        <div class="card">
          <div class="card-head"><h3>项目</h3><span class="sub">点击进入流程画布</span></div>
          <div class="card-body"><div class="grid cols-2">${projectsHtml}</div></div>
        </div>
        <div class="card">
          <div class="card-head"><h3>Agent 池</h3><span class="sub">先过滤再评分</span></div>
          <div class="card-body tight">${agentsHtml}</div>
        </div>
      </div>
      <div class="card" style="min-width:0">
        <div class="card-head"><h3>实时事件</h3><span class="sub">SSE</span></div>
        <div class="card-body tight"><div class="feed" id="feed">${feedHtml(ov.events) || `<div class="empty">暂无事件（SSE 连接后实时推送）</div>`}</div></div>
      </div>
    </div>`;
}

function projectCard(p) {
  const stats = p.task_stats || {};
  const total = p.task_total || 0;
  const done = stats.Completed || 0;
  const failed = stats.Failed || 0;
  const pct = total ? (done / total) * 100 : 0;
  const fPct = total ? (failed / total) * 100 : 0;
  return `
    <div class="card proj" ${actAttr("openProject", [p.id])}>
      <div class="top">
        <span class="name">${esc(p.name)}</span>
        ${tag(p.status)}
      </div>
      <div class="goal">${esc(p.goal)}</div>
      <div class="bar"><i style="width:${pct}%;background:linear-gradient(90deg,#34c07a,#7fd3b8)"></i><i style="width:${fPct}%;background:var(--err)"></i></div>
      <div class="row" style="font-size:10.5px;color:var(--muted)">
        <span>${done}/${total} 完成</span>
        <span>·</span>
        <span>${(p.targets || []).length ? esc((p.targets || []).join(", ")) : "未声明范围"}</span>
        <div class="spacer"></div>
        <span>${hhmmss(p.created_at)}</span>
      </div>
    </div>`;
}

function feedHtml(events = []) {
  if (!events.length) return `<div class="empty">暂无事件</div>`;
  // bus.recent() 返回的是 id 升序（旧→新），直接渲染会把最新事件压在列表最底部，
  // 滚动区一屏根本看不到。实时事件流按惯例应该「最新在最上面」，
  // 所以取最后 80 条后倒序。reverse 作用于 slice 的副本，不会污染 ov.events。
  // 进行中 / 执行中 类事件：与全站「运行蓝」(--run) 对齐，标记做成蓝色竖线条。
  const RUN_RE = /执行|进行|正在|运行|启动|思考|规划|处理|work|run|start|begin|stream|think|plan|process/i;
  return events.slice(-80).reverse().map((e) => {
    const isRun = RUN_RE.test(e.type || "") || RUN_RE.test(e.message || "");
    const msg = String(e.message || "");
    // 长消息（模型常把整段回包塞进 message）折叠，点「展开全文」再显示，
    // 避免一条消息把整个事件流撑到几屏。短消息原样走，不做多余包裹。
    const body = msg.length > 260 && window.UiKit
      ? UiKit.expandableHtml(esc(msg), { inline: true })
      : esc(msg);
    return `
    <div class="feed-item lvl-${esc(e.level)}${isRun ? " lvl-run" : ""}">
      <span class="t">${hhmmss(e.ts)}</span><span class="b"></span>
      <span class="m">${body}<span class="who">${esc(e.actor || "")}</span></span>
    </div>`;
  }).join("");
}

// -------- Task Center --------
// -------- 项目流程画布 --------
const STATUS_META = {
  Completed: ["已完成", "s-ok", "ok"],
  Running: ["运行中", "s-run", "run"],
  Assigned: ["已派发", "s-run", "run"],
  Ready: ["就绪", "", ""],
  "Waiting Approval": ["待审批", "s-warn", "warn"],
  Reviewing: ["复核中", "s-run", "run"],
  Retrying: ["重试中", "s-warn", "warn"],
  Failed: ["失败", "s-err", "err"],
  Blocked: ["阻塞", "", ""],
  Cancelled: ["已取消", "", ""],
  Paused: ["暂停", "s-warn", "warn"],
  Draft: ["草稿", "", ""],
  Planning: ["规划中", "s-run", "run"],
};
const ACTIVE_STATES = ["Running", "Assigned", "Retrying", "Reviewing"];

function statusMeta(s) {
  return STATUS_META[s] || [s || "-", "", ""];
}

