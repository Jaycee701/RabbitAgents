/* app-ops.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
function nextRunText(ts) {
  if (!ts) return "—";
  const m = String(ts).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/);
  return m ? `${m[2]}-${m[3]} ${m[4]}` : String(ts).slice(0, 16);
}

async function renderSkillsPane(pane) {
  let items = [];
  try {
    const d = await api("/api/skills");
    items = d.skills || [];
    STATE.skills = items;
  } catch (e) {
    pane.innerHTML = `<div class="card"><div class="empty">读取技能包失败：${esc(e.message)}</div></div>`;
    return;
  }
  const cards = items.map((s) => `
    <div class="card" style="margin-bottom:9px">
      <div class="row" style="margin-bottom:5px">
        <b style="font-size:12.5px">${esc(s.name)}</b>
        <span class="tag ${s.source === "custom" ? "purple" : (s.source === "pack" ? "info" : "mute")}">${
          s.source === "custom" ? "自定义" : (s.source === "pack" ? "技能包" : "内置")}</span>
        <div class="spacer"></div>
        <span class="muted mono" style="font-size:10.5px">${esc(s.file || "")}</span>
      </div>
      <div class="muted" style="font-size:12px;line-height:1.7">${esc(s.description || "（无描述）")}</div>
      <div class="row" style="gap:4px;margin-top:7px">
        ${(s.capabilities || []).map((c) => `<span class="tag info">${esc(c)}</span>`).join("")
          || `<span class="muted" style="font-size:11px">未绑定能力</span>`}
      </div>
    </div>`).join("");
  // 零限制模式下 engine 不做按能力注入，光列清单会让人误以为它在生效
  const injected = !freedomOn();
  pane.innerHTML = `
    ${injected ? "" : `<div class="card" style="margin-bottom:12px;border-color:#d97706">
      <div class="card-body">
        <b style="color:#d97706;font-size:12.5px">当前零限制模式：技能包不会注入任务上下文</b>
        <div class="muted" style="font-size:11.5px;margin-top:4px">
          下面只是本机可用的方法论清单。要让执行者真的拿到这些 playbook，
          需要设 <span class="mono">agent.freedom=false</span>。
        </div>
      </div>
    </div>`}
    <div class="card" style="margin-bottom:12px">
      <div class="card-body" style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
        <span class="muted" style="font-size:12px">
          共 <b>${items.length}</b> 个技能包${injected ? "，按能力匹配注入任务上下文" : ""}。
        </span>
        <div class="spacer"></div>
        <span class="muted mono" style="font-size:11px">skills/*.md · skills/custom/ 覆盖同名内置</span>
      </div>
    </div>
    ${cards || `<div class="card"><div class="empty">skills/ 下还没有 .md 技能包。</div></div>`}`;
}

async function savePolicyQuick() {
  const ports = $("#pol-ports").value.split(",").map((x) => x.trim()).filter(Boolean).map(Number).filter((n) => !isNaN(n));
  const tools = $("#pol-tools").value.split(",").map((x) => x.trim()).filter(Boolean);
  const patch = {
    rate: { active_per_minute: Number($("#pol-rate").value) || 0 },
    approval: { valid_hours: Number($("#pol-valid").value) || 24 },
    targets: { deny_ports: ports },
    tools: { deny: tools },
    window: { enabled: $("#pol-window").value === "true", start: $("#pol-start").value.trim(), end: $("#pol-end").value.trim() },
  };
  try {
    await api("/api/policy", { method: "PUT", body: patch });
    toast("策略已保存");
    await renderSettings();
  } catch (e) { toast(e.message, "err"); }
}

async function savePolicyJson() {
  let parsed;
  try {
    parsed = JSON.parse($("#pol-json").value);
  } catch (e) {
    toast("JSON 解析失败：" + e.message, "err");
    return;
  }
  try {
    await api("/api/policy", { method: "PUT", body: parsed });
    toast("策略已保存");
    await renderSettings();
  } catch (e) { toast(e.message, "err"); }
}

async function saveQuota() {
  const body = { "report.default_template": $("#quota-tpl").value };
  // 零限制模式下预算输入框被隐藏，不能再去取 .value（会 null 报错）
  const budget = $("#quota-budget");
  if (budget) body["quota.project_token_budget"] = budget.value;
  try {
    await api("/api/settings", { method: "PUT", body });
    toast("报告设置已保存");
    await renderSettings();
  } catch (e) { toast(`保存失败：${e.message || e}`, "err"); }
}

// 每个 MCP Server 一张卡，工具默认收起、点一下展开（137 个工具平铺会糊成一片）。
// 展开状态用 id 集合记住，SSE 重绘不丢。
STATE.MCP_EXPANDED = new Set();
STATE.MCP_OPEN_DEFAULT = false;
STATE.MCP_ALLOW_SID = "";   // 哪个 Server 的卡展开了白名单编辑区（同时只开一个）

function mcpEndpoint(s) {
  return s.transport === "stdio"
    ? (s.command || "") + " " + (s.args || []).join(" ")
    : s.url;
}

// 白名单编辑区：**每个 Server 一份**，放在该 Server 卡内，默认收起。
// 2026-11-19 之前是全局一份 —— 改 burp 卡会连带改掉所有 Server 的可见清单。
// 现在存到 `mcp.tool_allowlist.<server名>`，留空则回落到全局 → 内置默认。
function allowlistKey(sname) {
  return sname ? `mcp.tool_allowlist.${sname}` : "mcp.tool_allowlist";
}

function mcpAllowHtml(allow, srv) {
  if (!allow) return "";
  const total = (srv && srv.tools ? srv.tools.length : 0);
  const hidden = Math.max(0, total - allow.count);
  const sname = (srv && srv.name) || "";
  const scope = allow.source === "server" ? "本 Server 单独配置"
    : allow.source === "global" ? "继承全局默认" : "内置默认";
  return `<div class="mcp-allow">
    <div class="mcp-allow-note">
      <div class="mcp-allow-title">
        白名单 ${allow.count} 个 · ${scope}
        ${total ? `· 该 Server 全量 ${total} 个` : ""}
      </div>
      <p>
        这份清单<b>只作用于 ${esc(sname || "当前 Server")}</b>，改它不影响其它 Server。
        白名单<b>不是禁用开关</b>，只决定一件事：<b>主 Agent 规划时能看见哪些工具名</b>。
        在清单里的会列进它的可选项，它可能自己排进计划去调用；${
          hidden ? `不在清单里的 ${hidden} 个<b>不主动告诉它</b>` : "其余工具不主动告诉它"
        }，但工具本身<b>没被禁用</b> —— 手动建任务写
        <code>mcp:${esc(sname || "server")}:工具名</code> 照样能执行，仍要过黑名单、限速与风险审批。
      </p>
      <p class="muted">
        这么做的原因：${total || "上百"} 个工具全塞进提示词约 3K+ token，
        还混着关服务、改全局配置这类工具 —— Agent 看见了真会试。
        清空保存 = 回到上一层（先继承全局，再回落到内置默认）。
      </p>
    </div>
    <textarea id="mcpAllow" class="policy-editor mono" spellcheck="false" style="min-height:110px">${esc(allow.allowlist.join("\n"))}</textarea>
    <div class="row" style="margin-top:7px">
      <button class="btn small primary" ${actAttr("saveMcpAllowlist", [sname])}>保存</button>
      <button class="btn small" ${actAttr("allowAllMcpTools", [sname])}>放行实用工具</button>
      ${
        allow.source === "server"
          // 只有本 Server 真有一份独立配置时，「恢复默认」才有东西可清
          ? `<button class="btn small" ${actAttr("resetMcpAllowlist", [sname])}>恢复默认</button>`
          : `<span class="muted" style="font-size:11.5px;align-self:center">
               当前${allow.source === "global" ? "继承全局" : "走内置默认"}，保存后会生成本 Server 的独立清单
             </span>`
      }
    </div>
  </div>`;
}

function mcpServerCard(s, allow) {
  const tools = s.tools || [];
  const open = STATE.MCP_EXPANDED.has(s.id);
  const allowOpen = allow && STATE.MCP_ALLOW_SID === s.id;
  // 本 Server 自己那份：优先 servers[名字]，再回落全局，最后 null（不显示按钮）
  const mine = allow
    ? ((allow.servers || {})[s.name] || allow.global || null)
    : null;
  return `<div class="mcp-card">
    <div class="mcp-card-head" ${actAttr("toggleMcpCard", [s.id])} title="展开 / 收起工具列表">
      <span class="mcp-chev">${open ? "▾" : "▸"}</span>
      <span class="mcp-name">${esc(s.name)}</span>
      <span class="tag ${s.enabled ? "ok" : "mute"}">${s.enabled ? "启用" : "停用"}</span>
      <span class="tag info">${esc(s.transport || "http")}</span>
      <span class="spacer"></span>
      <span class="muted" style="font-size:11px">${tools.length} 个工具</span>
    </div>
    <div class="mcp-card-meta">
      <span class="mono" style="overflow-wrap:anywhere">${esc(mcpEndpoint(s))}</span>
      <span class="muted">${esc(s.last_status || "未探测")}</span>
    </div>
    ${open ? `<div class="mcp-tools">${tools.length
      ? tools.map((t) => `<div class="mcp-tool" title="${esc((t.description||"").slice(0,200))}">
          <span class="mono">${esc(t.name)}</span>
          <span class="muted">${esc((t.description || "").slice(0, 70))}</span>
          <button class="btn small ghost" style="margin-left:auto;flex:none"
            ${actAttr("mcpTestCallModal", [s.id, s.name, t.name])}
            title="带自定义参数调一次（仍走黑名单 / 限速 / 风险审批）">试调用</button>
        </div>`).join("")
      : `<div class="empty">没有发现工具</div>`}</div>` : ""}
    ${allowOpen ? mcpAllowHtml(mine, s) : ""}
    <div class="mcp-card-foot">
      ${mine ? `<button class="btn small${allowOpen ? " active" : ""}" title="主 Agent 规划时能看见的工具清单（仅此 Server）" ${actAttr("toggleMcpAllow", [s.id])}>Agent 可见 ${mine.count}${allowOpen ? " ▴" : " ▾"}</button>` : ""}
      <span class="spacer"></span>
      <button class="btn small" ${actAttr("refreshMcp", [s.id])}>刷新</button>
      <button class="btn small" ${actAttr("toggleMcpEnabled", [s.id, !s.enabled])}
        title="停用后它的工具不再提供给主 Agent，但仍保留登记（可随时启用）">${s.enabled ? "停用" : "启用"}</button>
      <button class="btn small" ${actAttr("removeMcp", [s.id])}>移除</button>
    </div>
  </div>`;
}

function toggleMcpAllow(sid) {
  STATE.MCP_ALLOW_SID = STATE.MCP_ALLOW_SID === sid ? "" : sid;
  refreshMcpView();
}

// 接入表单：设置页与左侧栏全页共用，避免两处的传输方式选项漂移。
function mcpAddFormHtml() {
  return `
          <div class="form-row">
            <div class="field"><label>服务器名</label><input id="mcp-name" placeholder="例如 filesystem" /></div>
            <div class="field"><label>传输方式</label>
              <select id="mcp-transport" data-mcp-transport>
                <option value="http">HTTP（JSON-RPC 端点）</option>
                <option value="sse">SSE（旧式长连接，如 BurpMCP）</option>
                <option value="stdio">stdio（本地进程）</option>
              </select>
            </div>
          </div>
          <div class="form-row" id="mcp-http-row">
            <div class="field"><label>JSON-RPC 端点</label><input id="mcp-url" placeholder="http://127.0.0.1:8901/" /></div>
          </div>
          <div class="form-row" id="mcp-stdio-row" style="display:none">
            <div class="field"><label>启动命令</label><input id="mcp-command" placeholder="例如 filesystem-mcp" /></div>
            <div class="field"><label>参数（空格分隔）</label><input id="mcp-args" placeholder="例如 --root D:/data" /></div>
          </div>
          <div class="row" style="margin-bottom:4px">
            <button class="btn primary" ${actAttr("addMcp")}>接入并发现工具</button>
            <span class="muted" style="font-size:11px">工具自动纳入能力策略（黑名单 / 限速 / 风险分级）</span>
          </div>`;
}

function toggleMcpCard(id) {
  if (STATE.MCP_EXPANDED.has(id)) STATE.MCP_EXPANDED.delete(id);
  else STATE.MCP_EXPANDED.add(id);
  refreshMcpView();
}

// 刷新分流：全页 #/mcp 重画整页，设置页里还是重画设置标签。
function refreshMcpView() {
  if (typeof STATE !== "undefined" && STATE.route === "mcp") renderMcpPage();
  else renderSettings();
}

async function renderIntegrationsPane(pane) {
  // allowlist 必须一起取：mcpServerCard(s, allow) 的第二个参数是白名单数据，
  // 直接 servers.map(mcpServerCard) 会把数组下标当成 allow 传进去，
  // 结果「Agent 可见」按钮在设置页永远不出现。
  const [mcpData, workerData, allow] = await Promise.all([
    api("/api/mcp"), api("/api/workers"),
    api("/api/mcp/allowlist").catch(() => null),
  ]);
  const servers = mcpData.servers || [];
  const workers = workerData.workers || [];
  const serverRows = servers.map((s) => mcpServerCard(s, allow)).join("");
  const workerRows = workers.map((w) => `
    <div class="user-row">
      <span class="avatar" style="width:26px;height:26px;font-size:10px">${esc((w.name || "?").slice(0, 2))}</span>
      <div style="min-width:0;flex:1">
        <div style="font-size:12.5px">${esc(w.name)}</div>
        <div class="muted" style="font-size:10.5px">
          ${(w.capabilities || []).length} 项能力 · 最近心跳 ${w.last_heartbeat ? hhmmss(w.last_heartbeat) : "无"}
        </div>
      </div>
      ${tag(w.status)}
      <button class="btn" style="padding:4px 9px;font-size:11px" ${actAttr("removeWorker", [w.id])}>移除</button>
    </div>`).join("");
  pane.innerHTML = `
    <div class="split">
      <div class="card">
        <div class="card-head"><h3>MCP 工具网关</h3><span class="sub">外部工具与内建能力同策略</span></div>
        <div class="card-body">
          ${mcpAddFormHtml()}
          <div style="margin-top:8px">${serverRows || `<div class="empty">还没有接入 MCP Server</div>`}</div>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><h3>拉取模式 Worker</h3><span class="sub">心跳 ${workerData.heartbeat_timeout}s 超时</span></div>
        <div class="card-body">
          <div class="row" style="margin-bottom:8px">
            <span class="tag info">在线 ${workerData.online}</span>
            <span class="tag mute">共 ${workerData.total}</span>
            <div class="spacer"></div>
            <span class="muted" style="font-size:11px">启动命令：<code>python tools/demo_worker.py --url ${esc(location.origin)}</code></span>
          </div>
          <div>${workerRows || `<div class="empty">还没有 Worker 接入。Worker 会主动 claim 任务，平台不需要能访问它。</div>`}</div>
        </div>
      </div>
    </div>`;
}

// -------- 左侧栏：MCP 工具网关（全页） --------
// 与「系统设置 → MCP 与终端」共用同一套卡片渲染；这里单独成页，
// 一个 server 一格，工具默认收起，点卡片头部展开。
async function renderMcpPage() {
  const box = $("#view");
  if (!box) return;
  const gen = ++_mcpGen;
  box.innerHTML = `<div class="card"><div class="empty">正在读取 MCP Server…</div></div>`;
  let data, allow;
  try {
    [data, allow] = await Promise.all([api("/api/mcp"), api("/api/mcp/allowlist")]);
  } catch (e) {
    if (gen !== _mcpGen) return;
    box.innerHTML = `<div class="card"><div class="empty">读取失败：${esc(e.message)}</div></div>`;
    return;
  }
  if (gen !== _mcpGen) return;
  const servers = data.servers || [];
  const caps = data.capabilities || [];
  box.innerHTML = `
    <div class="card" style="margin-bottom:12px">
      <div class="card-head"><h3>接入新 Server</h3><span class="sub">填完点「接入并发现工具」</span></div>
      <div class="card-body">${mcpAddFormHtml()}</div>
    </div>
    <div class="card">
      <div class="card-head">
        <h3>已接入 Server</h3>
        <span class="sub">${servers.length} 个 Server · ${caps.length} 个能力 · 点卡头展开工具</span>
      </div>
      <div class="card-body">
        ${servers.length ? servers.map((srv) => mcpServerCard(srv, allow)).join("")
          : `<div class="empty">还没有接入 MCP Server。用上面的表单添加第一个。</div>`}
      </div>
    </div>`;
}

// 保存只写当前 Server 的 key（`mcp.tool_allowlist.<名字>`），不动其它 Server。
// 清空 = 删掉这个 key，让它回落到全局 → 内置默认。
async function saveMcpAllowlist(sname) {
  const raw = ($("#mcpAllow")?.value || "");
  const names = [...new Set(raw.split(/[\n,;]/).map((s) => s.trim()).filter(Boolean))];
  try {
    await api("/api/settings", {
      method: "PUT",
      body: { [allowlistKey(sname)]: names.length ? JSON.stringify(names) : "" },
    });
    toast(names.length
      ? `「${sname || "全局"}」白名单已保存（${names.length} 个）`
      : `「${sname || "全局"}」已恢复上一层默认`);
    await renderMcpPage();
  } catch (e) { toast(e.message, "err"); }
}

// 放行实用工具：默认 41 安全工具 + 危险但实战有用的工具（约 89 个）。
// 排除纯噪音（检查器 CRUD / 事件订阅 / 配置导入导出 / 日志 / shell 执行）。
// 点名确认高危项 —— 手滑放开 fuzz 类工具太吓人。
async function allowAllMcpTools(sname) {
  const d = await api("/api/mcp/allowlist").catch(() => ({}));
  const all = d.practical || [];
  if (!all.length) { toast("没有可放行的工具", "warn"); return; }
  const risky = ["http_fuzz", "http_race", "scanner_start_audit", "intruder_send"];
  const hit = risky.filter((r) => all.includes(r));
  const warn = hit.length
    ? `\n\n包含 ${hit.length} 个主动攻击工具：${hit.join("、")}。\n调用时仍走风险策略，但零限制模式下平台不拦。`
    : "";
  if (!confirm(`给「${sname || "全局"}」放行 ${all.length} 个实用工具？`
    + `\n（已排除元操作/配置/日志等噪音工具；只影响这个 Server）${warn}`)) return;
  const box = document.getElementById("mcpAllow");
  if (box) box.value = all.join("\n");
  await saveMcpAllowlist(sname);
}

async function resetMcpAllowlist(sname) {
  if (!confirm(`把「${sname || "全局"}」的白名单清空？\n清空后它会继承上一层（全局 → 内置默认），其它 Server 不受影响。`)) return;
  try {
    await api("/api/settings", { method: "PUT", body: { [allowlistKey(sname)]: "" } });
    toast(`「${sname || "全局"}」已恢复默认`);
    await renderMcpPage();
  } catch (e) { toast(e.message, "err"); }
}
let _mcpGen = 0;

function toggleMcpTransport() {
  const mode = $("#mcp-transport")?.value || "http";
  const httpRow = $("#mcp-http-row"), stdioRow = $("#mcp-stdio-row");
  // HTTP 与 SSE 都填 URL（SSE 是旧式长连接），共用同一个输入框
  if (httpRow) httpRow.style.display = mode === "stdio" ? "none" : "";
  if (stdioRow) stdioRow.style.display = mode === "stdio" ? "" : "none";
}

// 传输方式切换：改用 document 级 change 委托，替掉原先的内联 onchange。
// CSP script-src 'self' 会拦截内联 handler，导致切 stdio 时表单项不联动。
// 委托到 document 上，表单经 innerHTML 反复重绘后依然生效。
document.addEventListener("change", (e) => {
  if (e.target && e.target.matches && e.target.matches("[data-mcp-transport]")) {
    toggleMcpTransport();
  }
});

// 按空白切分命令行参数，但尊重引号（"a b" 算一个）。
// 后端 add_server 收的是 string[]，不拆的话 "--root D:/data" 会变成
// 一个带着空格的单一参数，stdio MCP 直接起不来。
function splitCliArgs(text) {
  const out = [];
  let buf = "";
  let quote = "";
  for (const ch of String(text || "")) {
    if (quote) {
      if (ch === quote) quote = "";
      else buf += ch;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (/\s/.test(ch)) {
      if (buf) { out.push(buf); buf = ""; }
    } else {
      buf += ch;
    }
  }
  if (buf) out.push(buf);
  return out;
}

async function addMcp() {
  const name = $("#mcp-name").value.trim();
  const mode = $("#mcp-transport")?.value || "http";
  const body = { name, transport: mode };
  if (mode === "stdio") {
    const command = $("#mcp-command")?.value.trim() || "";
    const args = $("#mcp-args")?.value.trim() || "";
    if (!name || !command) { toast("服务器名与启动命令都要填", "warn"); return; }
    body.command = command;
    body.args = splitCliArgs(args);
  } else {
    // HTTP 与 SSE 都用 URL；SSE 端点填根路径（如 http://127.0.0.1:9876/），
    // sessionId 由网关自动从 SSE 流里的 endpoint 事件获取。
    const url = $("#mcp-url")?.value.trim() || "";
    if (!name || !url) { toast("服务器名与端点都要填", "warn"); return; }
    body.url = url;
  }
  try {
    const { server } = await api("/api/mcp", { method: "POST", body });
    toast(`已接入，${(server.tools || []).length} 个工具：${server.last_status}`);
    await refreshMcpView();
  } catch (e) { toast(e.message, "err"); }
}

async function refreshMcp(id) {
  try {
    const { server } = await api(`/api/mcp/${id}/refresh`, { method: "POST", body: {} });
    toast(server.last_status || "已刷新");
    await refreshMcpView();
  } catch (e) { toast(e.message, "err"); }
}

/** 启用 / 停用 MCP Server（PATCH /api/mcp/{id}）。 */
async function toggleMcpEnabled(id, enabled) {
  try {
    const { server } = await api(`/api/mcp/${encodeURIComponent(id)}`, {
      method: "PATCH", body: { enabled: !!enabled },
    });
    toast(server && server.enabled ? "已启用" : "已停用（工具不再提供给主 Agent）",
      server && server.enabled ? "ok" : "warn");
    await refreshMcpView();
  } catch (e) {
    toast(`切换失败：${e.message || e}`, "err");
  }
}

/* ---- 试调用：带自定义 JSON 参数调一次工具 ----
   以前只能到项目里建一条 mcp: 任务才能验证工具通不通；这里给一个直接入口。
   注意它和其他调用走同一条路：黑名单 / 限速 / 风险审批都要过。 */
function mcpTestCallModal(sid, sname, tool) {
  showModal(`
    <div class="modal-head"><h2>试调用 · ${esc(tool)}</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="muted" style="font-size:11.5px;margin-bottom:10px">
        Server <b>${esc(sname || "")}</b> · 参数按工具 inputSchema 填 JSON
      </div>
      <div class="field"><label>参数（JSON 对象）</label>
        <textarea id="mtc-args" class="policy-editor mono" rows="8" spellcheck="false">{}</textarea></div>
      <div id="mtc-out" class="cat-probe-result" hidden></div>
      <p class="cat-hint">调用会记一条流量留痕；失败同样留痕（「试过但挂了」与「没试」要分得清）。</p>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>关闭</button>
      <button class="btn primary" ${actAttr("runMcpTestCall", [sid, tool])}>执行调用</button>
    </div>`);
}

async function runMcpTestCall(sid, tool) {
  const out = $("#mtc-out");
  const raw = ($("#mtc-args")?.value || "").trim() || "{}";
  let args;
  try {
    args = JSON.parse(raw);
  } catch (e) {
    toast(`参数不是合法 JSON：${e.message}`, "err");
    return;
  }
  if (Array.isArray(args) || typeof args !== "object" || args === null) {
    toast("参数必须是 JSON 对象（形如 {\"url\":\"http://…\"}）", "err");
    return;
  }
  if (out) {
    out.hidden = false;
    out.className = "cat-probe-result probing";
    out.textContent = "正在调用…（远端的慢工具可能要几十秒）";
  }
  try {
    const r = await api(`/api/mcp/${encodeURIComponent(sid)}/call`, {
      method: "POST", body: { tool, arguments: args },
    });
    if (out) {
      out.hidden = false;
      out.className = `cat-probe-result ${r && r.ok === false ? "warn" : "ok"}`;
      out.innerHTML = `<div style="font-size:11.5px;margin-bottom:6px">`
        + `结果：<b>${r && r.ok === false ? "失败（isError）" : "成功"}</b> · `
        + `${esc(String((r && r.output) || "").length)} 字符</div>`
        + `<pre style="max-height:300px;overflow:auto;white-space:pre-wrap;margin:0">${esc((r && r.output) || "（无输出）")}</pre>`;
    }
  } catch (e) {
    if (out) {
      out.hidden = false;
      out.className = "cat-probe-result err";
      out.textContent = `调用失败：${e.message || e}`;
    }
  }
}

async function removeMcp(id) {
  if (!confirm("移除该 MCP Server？其工具将立即从可选能力中消失。")) return;
  try {
    await api(`/api/mcp/${id}`, { method: "DELETE" });
    STATE.MCP_EXPANDED.delete(id);
    toast("已移除", "warn");
    await refreshMcpView();
  } catch (e) { toast(`移除失败：${e.message || e}`, "err"); }
}

async function removeWorker(id) {
  if (!confirm("移除该 Worker？未完成的任务会重新排队。")) return;
  try {
    await api(`/api/workers/${id}`, { method: "DELETE" });
    toast("已移除", "warn");
    await renderSettings();
  } catch (e) { toast(`移除失败：${e.message || e}`, "err"); }
}

// -------- 交互动作 --------
function openProject(pid) {
  STATE.projectId = pid;
  if (location.hash === "#/tasks") {
    renderTasks().then(() => setActiveNav());
  } else {
    location.hash = "#/tasks";
  }
}

async function relaunch(pid) {
  try {
    const r = await api(`/api/projects/${pid}/launch`, { method: "POST", body: {} });
    toast(`已重新规划：${r.result.tasks} 个任务（${r.result.mode}）`);
    refresh(true); // 用户动作：当场看到新任务
  } catch (e) { toast(e.message, "err"); }
}

async function cancelProject(pid) {
  const input = window.prompt("取消项目原因（至少 4 个字，用于事后追溯）：", "用户手动取消");
  if (input === null) return;
  const reason = String(input || "").trim();
  if (reason.length < 4) { toast("取消原因至少需要 4 个字", "warn"); return; }
  try {
    await api(`/api/projects/${encodeURIComponent(pid)}/cancel`, { method: "POST", body: { reason } });
    toast("项目已取消", "warn");
    refresh(true); // 用户动作：看板要立刻变成 Cancelled
  } catch (e) {
    toast(`取消失败：${e.message}`, "err");
  }
}

// capability 分类词表（旧 ORCH_CAPS）已移除：子任务只写目标（goal），
// capability 退化为语义说明，由后端按默认处理，前端不再让人选分类。
function orchHtml(task, branch) {
  const kids = branch.children || [];
  const gate = branch.child_gate || "continue";
  const rows = kids.map((c) => {
    const [label, cls] = statusMeta(c.status);
    const head = c.error ? String(c.error).split("\n")[0]
      : c.output ? String(c.output).split("\n")[0]
      : "等待执行";
    return `<div class="orch-row" ${actAttr("openTask", [c.id])} title="${esc(c.title)}">
      <span class="st ${cls}"><i></i>${esc(label)}</span>
      <span class="nm">${esc(c.title)}</span>
      <span class="sub">${esc(agentName(c.agent_id))} · ${esc(head)}</span>
    </div>`;
  }).join("");

  const gateBtn = gate === "stop"
    ? `<button class="btn small" ${actAttr("taskGate", [task.id, "continue"])}>恢复放行（continue）</button>`
    : `<button class="btn small danger" ${actAttr("taskGate", [task.id, "stop"])}>急停（stop）</button>`;

  return `<div class="card" style="margin-bottom:14px">
    <div class="card-head">
      <h3>编排分支</h3>
      <span class="sub">${kids.length} 个子任务 · 门控
        <span class="tag ${gate === "stop" ? "warn" : "mute"}" style="margin-left:2px">${esc(gate)}</span>
      </span>
      <div class="spacer"></div>
      ${kids.length ? gateBtn : `<span class="muted" style="font-size:11px">该任务还没有子分支</span>`}
    </div>
    <div class="card-body">
      <div class="orch-list">${rows || `<div class="empty" style="padding:14px">还没有派生分支。可以用下面的输入框手动派生一个。</div>`}</div>
      <div class="orch-form">
        <div class="field" style="margin:0;flex:1;min-width:200px">
          <label>派生目标（goal）</label>
          <input id="orch-goal" placeholder="例如：对 /api 路径做一次未授权访问排查" />
        </div>
        <button class="btn small primary" ${actAttr("deriveChild", [task.id])}>派生子任务</button>
      </div>
      <div class="orch-form" style="margin-top:8px">
        <div class="field" style="margin:0;flex:1;min-width:200px">
          <label>给该任务留言（lead 会在下一步读到）</label>
          <input id="orch-note" placeholder="例如：跳过 8080，只测 443；已有凭据见项目凭据" />
        </div>
        <button class="btn small" ${actAttr("sendTaskMessage", [task.id])}>留言</button>
      </div>
      <p class="muted" style="font-size:11px;margin:9px 0 0;line-height:1.7">
        上限由平台硬约束：深度默认 4 层、单项目编排树 32 个、单个 lead 最多 8 个子任务；
        超限时后端返回 409，并给出「深度超限 / 树规模超限 / 子任务数超限」。<br />
        急停会<b>递归取消整棵子树</b>，并把 lead 放回 Ready 让它带着部分回传去汇总。
      </p>
    </div>
  </div>`;
}

async function deriveChild(tid) {
  const goal = val("#orch-goal").trim();
  if (!goal) { toast("先写清楚要派给子任务的目标", "warn"); return; }
  try {
    const d = await api(`/api/tasks/${tid}/children`, { method: "POST", body: { goal } });
    const child = d.task || {};
    toast(`已派生：${child.title || goal.slice(0, 30)}`);
  } catch (e) {
    // 409 的三类上限是"业务约束"而非故障，按提示语气给，别用红色报错吓人
    toast(`派生失败：${e.message}`, /超限/.test(e.message) ? "warn" : "err");
    return;
  }
  // 派生已成功，重开弹窗只是为了刷新分支列表；这步失败不该被报成"派生失败"
  await reopenTaskQuietly(tid);
  refresh(true); // 用户动作：子任务/门控结果当场可见
}

async function taskGate(tid, gate) {
  if (gate === "stop" && !confirm("急停会递归取消该任务下的整棵子分支（已在跑的执行也会作废），\n并把 lead 放回 Ready 让它带着部分回传去汇总。\n\n确定急停？")) return;
  try {
    const d = await api(`/api/tasks/${tid}/gate`, { method: "POST", body: { gate } });
    const n = (d.cancelled || []).length;
    toast(n ? `已急停，取消 ${n} 个子任务` : `门控已切到 ${d.gate || gate}`, n ? "warn" : "ok");
  } catch (e) {
    toast(`门控失败：${e.message}`, "err");
    return;
  }
  await reopenTaskQuietly(tid);
  refresh(true); // 用户动作：子任务/门控结果当场可见
}

// 重开任务弹窗：成功后顺带把路由深链里的 id 一起同步，
// 失败（任务被并发删掉等）只提示，不抛给调用方 —— 调用方的动作其实已经成功了。
async function reopenTaskQuietly(tid) {
  try {
    await openTask(tid);
  } catch (e) {
    toast(`弹窗刷新失败：${e.message}`, "warn");
  }
}

async function sendTaskMessage(tid) {
  const text = val("#orch-note").trim();
  if (!text) { toast("留言内容不能为空", "warn"); return; }
  try {
    await api(`/api/tasks/${tid}/message`, { method: "POST", body: { text } });
    const el = $("#orch-note");
    if (el) el.value = "";
    toast("已留言，任务下次被读取时会看到");
  } catch (e) {
    toast(`留言失败：${e.message}`, "err");
  }
}

// ---- Agent 工作流详情 -------------------------------
// 数据来源：GET /api/tasks/{id} 返回的 executions[].steps。
// 桥把 CLI 的事件流压成五类步骤（init/tool/result/text/done），见
// tools/bridge_agent.py: summarize_steps。
//
// 为什么要做成「每次执行一个折叠块」：一个任务可能被重试多次，用户要追溯的是
// 「第 N 次执行时它到底做了什么」。混成一条时间线会分不清哪步属于哪次尝试。
const WF_LABEL = {
  init: "起手",
  tool: "调用工具",
  result: "工具返回",
  text: "模型输出",
  done: "收尾",
};

function wfStepHtml(s, pos) {
  const t = s.t || "text";
  const label = WF_LABEL[t] || t;
  // 显示连续步数（第几步），原始事件序号放 title —— 用 s.i 直接当编号会跳号
  // （被过滤的事件不占位置，序号却保留了），看起来像丢了几步。
  const no = typeof pos === "number" ? pos + 1 : "";
  const raw = s.i != null ? ` title="原始事件序号 #${s.i}"` : "";
  const idx = no ? `<span class="wf-i"${raw}>#${no}</span>` : "";
  if (t === "init") {
    const tools = (s.tools || []).slice(0, 12)
      .map((x) => `<span class="wf-tag">${esc(x)}</span>`).join("");
    const more = (s.tools || []).length > 12 ? `<span class="wf-tag">+${s.tools.length - 12}</span>` : "";
    return `<div class="wf-step init"><span class="wf-k">${label}</span>${idx}
      ${s.model ? `<span class="muted"> · ${esc(s.model)}</span>` : ""}
      ${tools ? `<div class="wf-tags">${tools}${more}</div>` : ""}</div>`;
  }
  if (t === "tool") {
    return `<div class="wf-step tool"><span class="wf-k">${esc(s.name || label)}</span>${idx}
      ${s.input ? stepBodyHtml(s.input, { maxLines: 12 }) : ""}</div>`;
  }
  if (t === "result") {
    return `<div class="wf-step result"><span class="wf-k">${label}</span>${idx}
      ${s.text ? stepBodyHtml(s.text) : ""}</div>`;
  }
  if (t === "done") {
    const u = s.usage || {};
    const bits = [];
    if (u.input_tokens) bits.push(`输入 ${u.input_tokens}`);
    if (u.output_tokens) bits.push(`输出 ${u.output_tokens}`);
    if (s.turns) bits.push(`${s.turns} 轮`);
    if (s.cost != null) bits.push(`$${Number(s.cost).toFixed(4)}`);
    return `<div class="wf-step done"><span class="wf-k">${label}</span>${idx}
      ${bits.length ? `<div class="wf-tags">${bits.map((b) => `<span class="wf-tag">${esc(b)}</span>`).join("")}</div>` : ""}</div>`;
  }
  return `<div class="wf-step text"><span class="wf-k">${label}</span>${idx}
    <div class="wf-txt">${esc(s.text || "")}</div></div>`;
}

/** 推进状态卡片：为什么还没跑、在等谁、从哪来。
 *  ，
 *  而不是一个光秃秃的 Blocked 状态。 */
