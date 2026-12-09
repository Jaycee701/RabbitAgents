/* 主 Agent · 编排会话（steer）
   左侧会话树（主 Agent / Planner / Workers），右侧消息气泡，
   底部「给主 Agent 发消息，引导探索方向…」。
   独立模块，只在 #/chat 路由工作；不改动 app.js 的既有视图逻辑。 */
(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
  const nl = (s) => esc(s).replace(/\n/g, "<br>");
  const hhmm = (ts) => (String(ts || "").match(/T(\d{2}:\d{2})/) || [])[1] || "";

  async function api(path, options = {}) {
    // 与 app-core.js 的 api() 同口径（超时 + 404 翻译）：这里是它的副本，
    // 改一边漏一边会让两个页面的错误体感分裂（2026-12-02 评审）。
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 15000);
    const opts = {
      headers: { "Content-Type": "application/json" }, ...options,
      signal: ctrl.signal,
    };
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    try {
      const res = await fetch(path, opts);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (res.status === 404) throw new Error("后端接口不存在，请重启后台服务");
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      return data;
    } catch (err) {
      if (err.name === "AbortError") throw new Error("请求超时（15s）");
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  const S = {
    projects: [], projectId: "", data: null, sending: false,
    timer: null, seq: 0, error: "",
    mode: "ask",   // ask=纯问答（不改项目状态/不出新报告），task=派新任务
  };

  const ACTIVE = ["Planning", "Running", "Reviewing"];

  function statusText(s) {
    return ({ Planning: "规划中", Running: "运行中", Reviewing: "审查中",
      Completed: "已完成", Draft: "草稿", Failed: "失败",
      Cancelled: "已取消", Paused: "已暂停", "Partially Completed": "部分完成" })[s] || s || "—";
  }

  function skeleton() {
    return `<div class="mchat" id="mchatRoot">
      <div class="mchat-top">
        <div class="mchat-proj">
          <label>当前项目</label>
          <select id="mchatProject" aria-label="选择项目"></select>
        </div>
        <div class="mchat-meta" id="mchatMeta"><span class="mchat-pill">连接中…</span></div>
      </div>
      <div class="mchat-body">
        <aside class="mchat-sessions">
          <div class="mchat-sec">主会话</div>
          <div id="mchatMainSessions"></div>
          <div class="mchat-sec" id="mchatWorkerSec">Workers</div>
          <div id="mchatWorkers"></div>
        </aside>
        <section class="mchat-stream">
          <div class="mchat-stream-head">
            <b>主 Agent · 编排会话</b>
            <span id="mchatStreamHint">引导会作为一条预指派任务送到主 Agent</span>
          </div>
          <div class="mchat-msgs" id="mchatMsgs"></div>
        </section>
      </div>
      <div class="mchat-compose">
        <div class="mchat-modes" id="mchatModes" role="group" aria-label="发送模式">
          <button type="button" class="mchat-mode on" data-mode="ask"
            title="只问答：不派新任务、不改项目状态、不生成新报告">
            纯问答
          </button>
          <button type="button" class="mchat-mode" data-mode="task"
            title="派新任务：项目会重新进入运行态，跑完生成新版本报告">
            派任务
          </button>
        </div>
        <textarea id="mchatInput" rows="2" placeholder="追问上一次的报告，或下达新任务…"></textarea>
        <button class="btn primary" id="mchatSend">发送</button>
      </div>
      <div class="mchat-foot" id="mchatFoot"></div>
    </div>`;
  }

  let _msgsSig = "";
  function renderMessages(data) {
    const box = $("#mchatMsgs");
    if (!box) return;
    // 后端已按时间正序返回；这里再按 at 兜底排一次 —— 老版本后端（DESC）
    // 或手工写库的脏数据也不会让聊天流出现「新消息在上面」的倒序。
    const at = (m) => {
      const t = Date.parse(String((m && m.at) || ""));
      return Number.isFinite(t) ? t : 0;
    };
    const msgs = ((data && data.messages) || []).slice().sort((a, b) => at(a) - at(b));
    if (!msgs.length) {
      box.innerHTML = `<div class="mchat-empty">
        还没有引导消息。<br>可以问「先集中测登录接口」「停下端口扫描」或直接下达新任务，
        主 Agent 会带着项目态势与编排 API 收到这条引导。
      </div>`;
      return;
    }
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    // 内容签名：轮询每 1–2.5s 一跳，内容没变还整块重写 innerHTML 会把
    // 正在选中的文字、图片加载、滚动伪类全部重置（体感就是“一直在闪”）。
    const sig = msgs.map((m) => [m.id || m.at || "", m.status || "",
      (m.text || "").length, (m.reply || "").length, m.error ? 1 : 0].join(":")).join("|");
    if (sig === _msgsSig) return;
    _msgsSig = sig;
    box.innerHTML = msgs.map((m) => {
      const user = `<div class="mchat-row mine">
          <div class="mchat-bubble">${nl(m.text)}</div>
          <div class="mchat-time">${hhmm(m.at)}</div>
        </div>`;
      let reply;
      if (m.reply) {
        reply = `<div class="mchat-row theirs">
            <div class="mchat-who">${esc((data.master && data.master.name) || "主 Agent")}</div>
            <div class="mchat-bubble">${nl(m.reply)}</div>
            <div class="mchat-time">${hhmm(m.reply_at)}</div>
          </div>`;
      } else if (m.error) {
        reply = `<div class="mchat-row theirs"><div class="mchat-bubble err">执行失败：${nl(m.error)}</div></div>`;
      } else {
        reply = `<div class="mchat-row theirs">
            <div class="mchat-bubble pending">等待主 Agent 响应… <i></i></div>
            <div class="mchat-time">${esc(statusText(m.status))}</div>
          </div>`;
      }
      return user + reply;
    }).join("");
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  function renderSessions(data) {
    const main = $("#mchatMainSessions"), workers = $("#mchatWorkers");
    if (!main || !workers) return;
    const sessions = (data && data.sessions) || [];
    const primary = sessions.filter((s) => s.kind === "master" || s.kind === "planner");
    const list = sessions.filter((s) => s.kind === "worker");
    main.innerHTML = primary.map((s, i) => `<div class="mchat-session ${i === 0 ? "active" : ""}">
        <span class="mchat-sdot ${s.kind}"></span>
        <span class="mchat-stitle">${esc(s.title)}</span>
        <span class="mchat-scount">${s.count != null ? s.count : ""}</span>
      </div>`).join("") || `<div class="mchat-empty small">暂无会话</div>`;
    $("#mchatWorkerSec").textContent = `${list.length} 个 Workers`;
    workers.innerHTML = list.map((s) => `<div class="mchat-session worker" title="${esc(s.title)}">
        <span class="mchat-sdot worker"></span>
        <span class="mchat-stitle">${esc(s.title)}</span>
        <span class="mchat-sstate">${esc(statusText(s.status))}</span>
      </div>`).join("") || `<div class="mchat-empty small">还没有执行者任务</div>`;
  }

  function renderMeta(data) {
    const meta = $("#mchatMeta");
    if (!meta) return;
    const p = data && data.project, m = data && data.master;
    meta.innerHTML = `<span class="mchat-pill ${p && ACTIVE.includes(p.status) ? "live" : ""}">${esc(statusText(p && p.status))}</span>
      <span class="mchat-master">主 Agent：${esc((m && m.name) || "未设置")}</span>`;
    const input = $("#mchatInput"), send = $("#mchatSend"), foot = $("#mchatFoot");
    const can = !!(data && data.can_send) && !S.sending;
    if (input) { input.disabled = !can; }
    if (send) { send.disabled = !can; send.textContent = S.sending ? "发送中…" : "发送"; }
    if (foot) {
      const modeTip = S.mode === "ask"
        ? "纯问答：只基于会话与已归档报告回答，不派新任务、不生成新报告"
        : "派任务：主 Agent 会规划并执行，产出进入新版本报告";
      const reopenTip = S.mode === "task" && data && data.will_revive
        ? `项目当前${statusText(data.project_status)}；发送后会重新进入运行态，任务跑完再收尾`
        : "回复由桥回传后显示在这里";
      foot.textContent = S.error
        ? S.error
        : (!data || !data.master)
          ? "尚未设置主 Agent：到「Agent 池」指定一个终端为主 Agent 后才能发引导"
          : !data.can_send
            ? "这个项目还不能对话（草稿状态），请先启动项目"
            : `${modeTip} · ${reopenTip}`;
      foot.className = "mchat-foot" + (S.error ? " err" : "");
    }
  }

  async function refresh() {
    if (!S.projectId || !$("#mchatRoot")) return;
    const reqSeq = ++S.seq;
    const pid = S.projectId;
    try {
      const data = await api(`/api/projects/${encodeURIComponent(pid)}/steer?limit=50`);
      if (reqSeq !== S.seq || pid !== S.projectId || !$("#mchatRoot")) return;
      S.data = data;
      renderMessages(data);
      renderSessions(data);
      renderMeta(data);
    } catch (e) {
      if (reqSeq !== S.seq) return;
      const box = $("#mchatMsgs");
      if (box) box.innerHTML = `<div class="mchat-empty">读取会话失败：${esc(e.message)}</div>`;
    }
  }

  async function loadProjects() {
    try {
      const r = await api("/api/projects");
      // 收尾项目也列出来：用户要在任务结束后继续追问/追加任务（2026-11-20 需求）。
      // 发送时后端会把项目拉回 Running，所以这里不再过滤状态。
      const all = r.projects || [];
      // 运行中的排前面，收尾的排后面 —— 常用场景优先
      S.projects = [
        ...all.filter((p) => ACTIVE.includes(p.status)),
        ...all.filter((p) => !ACTIVE.includes(p.status)),
      ];
    } catch (e) {
      S.projects = [];
      S.error = `项目列表读取失败：${e.message}`;
    }
    const sel = $("#mchatProject");
    if (!sel) return;
    if (!S.projects.length) {
      sel.innerHTML = `<option value="">（暂无项目）</option>`;
      return;
    }
    let preferred = "";
    try { preferred = (typeof STATE !== "undefined" && STATE.projectId) || ""; } catch (e) { /* 解耦 */ }
    if (preferred && S.projects.some((p) => p.id === preferred)) {
      S.projectId = preferred;
    } else if (!S.projects.some((p) => p.id === S.projectId)) {
      S.projectId = S.projects[0].id;
    }
    sel.innerHTML = S.projects.map((p) => {
      const done = !ACTIVE.includes(p.status);
      const suffix = done ? ` · ${statusText(p.status)}` : "";
      return `<option value="${esc(p.id)}" ${p.id === S.projectId ? "selected" : ""}>${esc(p.name)}${suffix}</option>`;
    }).join("");
  }

  async function send() {
    const input = $("#mchatInput");
    if (!input || S.sending || !S.projectId) return;
    const text = input.value.trim();
    if (!text) return;
    S.sending = true; S.error = "";
    renderMeta(S.data);
    try {
      await api(`/api/projects/${encodeURIComponent(S.projectId)}/steer`, {
        method: "POST", body: { text, mode: S.mode },
      });
      input.value = "";
      await refresh();
      schedule();  // 新消息处于 pending，立刻切到 1s 快轮询
    } catch (e) {
      S.error = `发送失败：${e.message}`;
    } finally {
      S.sending = false;
      renderMeta(S.data);
    }
  }

  function bind() {
    const sel = $("#mchatProject"), input = $("#mchatInput"), sendBtn = $("#mchatSend");
    if (sel) sel.addEventListener("change", () => {
      S.projectId = sel.value; S.error = "";
      _msgsSig = "";
      refresh().then(schedule);
    });
    if (sendBtn) sendBtn.addEventListener("click", send);
    const modes = $("#mchatModes");
    if (modes) modes.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-mode]");
      if (!btn) return;
      S.mode = btn.dataset.mode === "task" ? "task" : "ask";
      $$(".mchat-mode", modes).forEach((b) => b.classList.toggle("on", b === btn));
      // 模式切换后底部提示要跟着变（纯问答 vs 重新激活）
      renderMeta(S.data);
    });
    if (input) input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
    });
  }

  function hasPending() {
    // 有消息还没回（排队/执行中）时快轮询：体感延迟里最容易省掉的就是这 2.5s。
    const msgs = (S.data && S.data.messages) || [];
    return msgs.some((m) => !m.reply && !m.error
      && !["Completed", "Failed", "Cancelled"].includes(String(m.status || "")));
  }

  function schedule() {
    if (S.timer) clearTimeout(S.timer);
    S.timer = setTimeout(async () => {
      if (location.hash.replace(/^#\/?/, "").split("/")[0] !== "chat" || !$("#mchatRoot")) {
        S.timer = null;
        return;
      }
      // 切到别的浏览器页签时不必继续轮询：回来时 render()/refresh() 会补上。
      if (document.hidden) { schedule(); return; }
      await refresh();
      schedule();
    }, hasPending() ? 1000 : 2500);
  }

  async function render() {
    const view = $("#view");
    if (!view) return;
    _msgsSig = "";   // 整个 DOM 要重建：签名缓存必须失效，否则会跳过首次渲染
    view.innerHTML = skeleton();
    await loadProjects();
    const sel = $("#mchatProject");
    if (sel && S.projects.length) {
      S.projectId = sel.value || S.projects[0].id;
      sel.value = S.projectId;
    }
    bind();
    if (!S.projectId) {
      const box = $("#mchatMsgs");
      if (box) box.innerHTML = `<div class="mchat-empty">还没有运行中的项目。<br>先新建一个项目并启动，才能给主 Agent 发引导。</div>`;
      renderMeta({ can_send: false });
      return;
    }
    await refresh();
    schedule();
  }

  window.MasterChat = { render, refresh };
})();
