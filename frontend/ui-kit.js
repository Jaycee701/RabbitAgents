/* ui-kit.js — 体验层公共设施（骨架屏 / 防抖 / 长文本折叠 / 乐观更新 / 焦点陷阱 / 懒加载）
 *
 * 为什么独立文件：app-core.js 被 tests/test_zero_cost_audit.py 用字符串钉死，
 * 新增能力写在这里、由 index.html 在 app-core.js 之前加载，两边互不干扰。
 * 本文件只提供纯工具函数，不改 STATE、不发请求 —— 状态仍归 app-core.js 的 STATE。
 */
"use strict";

/* ---------------- 1. 防抖 ---------------- */
// 设置项 change 连发时只让最后一次落到后端，避免把 300ms 内的 5 次输入打成 5 个 PUT。
function debounce(fn, wait = 300) {
  let timer = null;
  const wrapped = (...args) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => { timer = null; fn(...args); }, wait);
  };
  wrapped.cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };
  wrapped.flush = (...args) => { if (timer) { clearTimeout(timer); timer = null; fn(...args); } };
  return wrapped;
}

/* ---------------- 2. 骨架屏 ---------------- */
// 数据未到时先占位，避免「突然出现」与 innerHTML 清空造成的闪烁。
// 返回 HTML 片段，行数和宽度由调用方给定。
function skeletonHtml(rows = 4, kind = "list") {
  let out = `<div class="skeleton" aria-hidden="true">`;
  for (let i = 0; i < rows; i++) {
    const w = 62 + ((i * 17) % 33);   // 62%~94%，错开宽度更像真实内容
    out += `<div class="sk-line ${kind}" style="width:${w}%"></div>`;
  }
  return out + `</div>`;
}

// 列表容器级骨架：保留容器本身，只替换内容，避免布局跳动。
function showSkeleton(selector, rows = 4, kind = "list") {
  const el = typeof selector === "string" ? document.querySelector(selector) : selector;
  if (!el) return;
  el.innerHTML = skeletonHtml(rows, kind);
}

/* ---------------- 3. 乐观更新 ---------------- */
// 先从 DOM 移除，失败再还原。用于删除类操作的即时反馈。
// restoreAt/restoreHtml 由调用方提供（在数据层没更新前先把视觉恢复回去）。
async function optimisticRemove(el, action, onFail) {
  if (!el) return await action();
  const parent = el.parentNode;
  const next = el.nextSibling;
  const html = el.outerHTML;
  el.classList.add("is-pending");
  el.style.opacity = "0.35";
  el.style.pointerEvents = "none";
  try {
    await action();
    el.remove();                       // 成功后彻底移除（渲染函数随后会重建正确列表）
  } catch (e) {
    if (parent && parent.isConnected) {
      const restored = document.createElement("div");
      restored.innerHTML = html;
      const node = restored.firstElementChild;
      if (node) {
        node.classList.remove("is-pending");
        node.style.opacity = "";
        node.style.pointerEvents = "";
        parent.insertBefore(node, next && next.parentNode === parent ? next : null);
      }
    }
    if (typeof onFail === "function") onFail(e);
    throw e;
  }
}

/* ---------------- 4. 长文本展开 / 折叠 ---------------- */
// 超过阈值高度的块先折叠，点「展开」切换。用 data 属性 + 事件委托，兼容 CSP。
function expandableHtml(text, { limit = 260, label = "展开全文", inline = false, alreadyEscaped = false } = {}) {
  const raw = String(text ?? "");
  const escFn = (v) => String(v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  // inline=true：全用 span/button，可安全塞进 <span class="m"> 等行内容器。
  // 默认 div 版用于块级容器。两种模式结构一致，展开按钮的委托只认 data-expand/data-msg-tail。
  const tag = inline ? "span" : "div";
  const safeLabel = escFn(label);
  if (alreadyEscaped) {
    // 兼容已转义调用方：避免在 HTML 实体（&amp; / &quot; 等）中间切断
    if (raw.length <= limit) return `<${tag} class="msg-body">${raw}</${tag}>`;
    let cut = limit;
    const amp = raw.lastIndexOf("&", cut);
    if (amp >= 0 && raw.indexOf(";", amp) >= cut) cut = amp;
    const head = raw.slice(0, cut);
    const tail = raw.slice(cut);
    return `<${tag} class="msg-expand" data-expand>
      <${tag} class="msg-body">${head}<span class="msg-tail" hidden>${tail}</span>
        <button class="msg-more" type="button" data-act="toggleExpand" data-label="${safeLabel}">${safeLabel} ▼</button>
      </${tag}>
    </${tag}>`;
  }
  if (raw.length <= limit) return `<${tag} class="msg-body">${escFn(raw)}</${tag}>`;
  const head = escFn(raw.slice(0, limit));
  const tail = escFn(raw.slice(limit));
  return `<${tag} class="msg-expand" data-expand>
    <${tag} class="msg-body">${head}<span class="msg-tail" hidden>${tail}</span>
      <button class="msg-more" type="button" data-act="toggleExpand" data-label="${safeLabel}">${safeLabel} ▼</button>
    </${tag}>
  </${tag}>`;
}

// 由 app-core.js 的 ACTIONS 表调用，或直接在 ui-kit.js 里挂委托。
document.addEventListener("click", (e) => {
  const btn = e.target && e.target.closest ? e.target.closest("[data-act='toggleExpand']") : null;
  if (!btn) return;
  const box = btn.closest("[data-expand]");
  if (!box) return;
  const tail = box.querySelector(".msg-tail");
  if (!tail) return;
  const open = tail.hidden;
  tail.hidden = !open;
  const base = btn.dataset.label || "展开全文";
  btn.textContent = open ? "折叠 ▲" : `${base} ▼`;
  // 阻止后续 [data-act] 委托处理：两个监听器都挂在 document 上，
  // 单纯 stopPropagation 挡不住「同一元素上的其他监听器」，必须 immediate。
  // ui-kit 先于 app-core 加载，所以这里先执行；app-core 的全局分发会被跳过，
  // 避免它在 ACTIONS 表里找不到 toggleExpand 而刷 console.warn / 将来双触发。
  if (e.stopImmediatePropagation) e.stopImmediatePropagation();
  else e.stopPropagation();
});

/* ---------------- 5. 焦点陷阱（模态框键盘可达） ---------------- */
// 打开模态后：Tab 在框内循环，Esc 关闭（关闭交给调用方回调）。
const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
let _trapCleanup = null;

function trapFocus(container, onEscape) {
  releaseFocusTrap();
  if (!container) return () => {};
  const focusables = () => Array.from(container.querySelectorAll(FOCUSABLE))
    .filter((el) => !el.hidden && el.offsetParent !== null);
  const first = focusables()[0];
  if (first) first.focus();
  const onKey = (e) => {
    if (e.key === "Escape") {
      if (typeof onEscape === "function") onEscape();
      return;
    }
    if (e.key !== "Tab") return;
    const items = focusables();
    if (!items.length) return;
    const head = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === head) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); head.focus(); }
  };
  document.addEventListener("keydown", onKey, true);
  _trapCleanup = () => {
    document.removeEventListener("keydown", onKey, true);
    _trapCleanup = null;
  };
  return _trapCleanup;
}

function releaseFocusTrap() {
  if (_trapCleanup) { _trapCleanup(); _trapCleanup = null; }
}

/* ---------------- 7. 空状态 ---------------- */
function emptyStateHtml({ icon = "doc", title = "暂无数据", hint = "", action = "", act = "" } = {}) {
  const button = action && act
    ? `<button class="btn primary" type="button" data-act="${act}">${action}</button>` : "";
  return `<div class="empty-state">
    <div class="empty-ico">${icon}</div>
    <div class="empty-title">${title}</div>
    ${hint ? `<div class="empty-hint">${hint}</div>` : ""}
    ${button}
  </div>`;
}

/* ---------------- 8. SSE 连接状态（供轮询收敛使用） ---------------- */
// app-boot.js 的兜底轮询读这里：SSE 活着就不做高频轮询。
const StreamState = { connected: false, lastEventAt: 0 };

/* ---------------- 9. 打字机式流式渲染（#6 前端部分） ----------------
 * 现状：后端目前没有逐 token 事件源（master.thinking 无发布方，桥的
 * stream-json 只取末尾 result）。所以这里不编造数据源，只提供「文本到达后
 * 逐字呈现」的渲染器：将来后端真推 delta 时直接喂 append 即可；现在收到
 * 整段文本也能平滑显示，而不是一整块「啪」地蹦出来。
 */
function createTypewriter(el, { speed = 12 } = {}) {
  if (!el) return { append() {}, set() {}, sync() {}, stop() {}, target: "" };
  let queue = "";
  let timer = null;
  let stopped = false;
  const api = {
    target: "",           // 期望显示的完整文本（不是正在打字的中间态）
    append(text) {
      const s = String(text ?? "");
      this.target += s;
      queue += s;
      if (!timer) timer = setTimeout(tick, speed);
    },
    set(text) {           // 整段替换（清空/新会话/整段改写）
      const s = String(text ?? "");
      this.target = s;
      queue = s; el.textContent = "";
      if (timer) { clearTimeout(timer); timer = null; }
      if (s) timer = setTimeout(tick, speed);
    },
    // 把一个完整的期望文本同步进来：是 target 的延长就增量追加，否则整段重设。
    // 用 target 而非 el.textContent 比较，避免打字打到一半时重复追加。
    sync(text) {
      const s = String(text ?? "");
      if (s === this.target) return;
      if (s.startsWith(this.target)) this.append(s.slice(this.target.length));
      else this.set(s);
    },
    stop() { stopped = true; if (timer) { clearTimeout(timer); timer = null; } },
  };
  function tick() {
    if (stopped || !queue.length) { timer = null; return; }
    const step = Math.max(1, Math.min(queue.length, 3));
    el.textContent += queue.slice(0, step);
    queue = queue.slice(step);
    if (typeof el.scrollTop !== "undefined") el.scrollTop = el.scrollHeight;
    timer = setTimeout(tick, speed);
  }
  return api;
}

window.UiKit = {
  debounce, skeletonHtml, showSkeleton, optimisticRemove, expandableHtml,
  trapFocus, releaseFocusTrap, emptyStateHtml, StreamState, createTypewriter,
};
