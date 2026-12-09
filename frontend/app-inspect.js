/* app-inspect.js — 由 app.js 按函数边界物理拆分（2026-11-16）
   代码一行未改，仅分段加载；顺序由 index.html 保证。 */
"use strict";
function paintRing(doneFrac, runFrac) {
  const a = $("#aggDone"), b = $("#aggRun");
  cancelAnimationFrame(RING.raf);
  if (!a || !b) { RING.d = doneFrac; RING.r = runFrac; return; }
  // 尊重系统「减少动态效果」：直接落到终值，不做插值
  const d0 = REDUCED_MOTION ? doneFrac : RING.d;
  const r0 = REDUCED_MOTION ? runFrac : RING.r;
  const t0 = performance.now();
  const step = (now) => {
    const k = Math.min(1, (now - t0) / 480);
    const e = 1 - Math.pow(1 - k, 3);
    RING.d = d0 + (doneFrac - d0) * e;
    RING.r = r0 + (runFrac - r0) * e;
    a.setAttribute("stroke-dasharray", arcDash(RING.d));
    a.style.strokeLinecap = arcCap(RING.d);
    b.setAttribute("stroke-dasharray", arcDash(RING.r));
    b.setAttribute("stroke-dashoffset", String(RING.r >= 0.9995 ? 0 : -CIRC * RING.d));
    b.style.strokeLinecap = arcCap(RING.r);
    if (k < 1) RING.raf = requestAnimationFrame(step);
  };
  RING.raf = requestAnimationFrame(step);
}

// 虚线连线：执行者卡右缘 → 分析整合卡内对应输入行；整合卡右缘 → 结果卡左缘
let _needsRedraw = false;   // 本帧有元素还没布局好 → 稍后补画一次
let _boardRo = null;        // 当前绑定的 ResizeObserver（随 #board 重建更换）

function drawWires() {
  const board = $("#board");
  const svg = $("#wires");
  if (!board || !svg) return;

  // 每次 #board 重建时重新绑定尺寸监听，避免监听停留在已销毁的旧 DOM 上
  if (!board.dataset.roBound && typeof ResizeObserver !== "undefined") {
    board.dataset.roBound = "1";
    if (_boardRo) _boardRo.disconnect();
    let roTimer = 0;
    _boardRo = new ResizeObserver(() => {
      clearTimeout(roTimer);
      roTimer = setTimeout(drawWires, 60);
    });
    _boardRo.observe(board);
  }
  const br = board.getBoundingClientRect();
  if (!br.width) return;
  svg.setAttribute("width", br.width);
  svg.setAttribute("height", br.height);
  svg.setAttribute("viewBox", `0 0 ${br.width} ${br.height}`);
  // 用 meet 不用 none：none 允许 x/y 独立缩放，一旦 CSS 尺寸与 attribute 差一点点，
  // 2px 的虚线就会被拉成一边 1px 一边 3px 的糊边（预览页早先也踩过这个坑）。
  svg.setAttribute("preserveAspectRatio", "xMidYMid meet");

  /**
   * 取元素相对 board 的几何。**不可用时返回 null** —— 这是关键。
   *
   * 背景：曾出现「两条竖线从画布顶边斜穿下来」的 bug —— 画线时卡片还没完成布局，
   * getBoundingClientRect() 返回 height=0，于是 y1 = a.y + a.h/2 退化成 a.y，
   * 甚至算出负数，SVG 就照着这些错误坐标画出了从顶边出发的怪线。
   * 静态检查抓不到（标签合法、引号成对），只有真渲染才看得见。
   *
   * 所以这里宁可返回 null 让整次绘制跳过，也不拿错坐标画错线：
   * 少画一帧线，比画出穿透卡片的怪线体面得多。调用方会安排一次重绘。
   */
  const rel = (el) => {
    const r = el.getBoundingClientRect();
    const w = r.width, h = r.height;
    // 没尺寸 = 还没布局（display:none / 刚插入还没计算）
    if (!w || !h) {
      if (!window.__wireWarned) {
        window.__wireWarned = true;
        console.warn("[wires] 元素尚无尺寸，跳过本次连线绘制：", el.className, el.dataset?.node || "");
      }
      return null;
    }
    const box = { x: r.left - br.left, y: r.top - br.top, w, h };
    // 越界 = 坐标不可信（滚动容器未就绪时常见）。允许一点余量容错。
    if (box.y < -8 || box.y > br.height + 8 || box.x < -8 || box.x > br.width + 8) {
      if (!window.__wireWarned) {
        window.__wireWarned = true;
        console.warn("[wires] 元素坐标越界，跳过本次绘制：", { box, board: { w: br.width, h: br.height } });
      }
      return null;
    }
    return box;
  };
  // 加深一档：#5ec98a / #6d8ef5 在白底上对比度太低，配合半透明就成了「雾线」。
  const colorOf = (status) => ({
    Completed: "#2e9e6b", Running: "#2f6bed", Assigned: "#2f6bed", Retrying: "#c8861c",
    "Waiting Approval": "#c8861c", Reviewing: "#7257d6", Failed: "#d5554b",
  }[status] || "#9aa7b8");

  const paths = [];
  const dots = [];
  const sparks = [];          // 恒为空：SMIL 光点方案已撤回，保留变量以免改动拼接处
  const aggRows = $$("#aggCard .agg-item");

  $$("#colExec .node").forEach((node, i) => {
    const nid = node.dataset.node;
    const target = aggRows.find((r) => r.dataset.agg === nid) || $("#aggCard");
    if (!target) return;
    const a = rel(node);
    const b = rel(target);
    if (!a || !b) { _needsRedraw = true; return; }
    const status = (STATE.dag?.nodes || []).find((n) => n.id === nid)?.status;
    const stroke = colorOf(status);
    const x1 = a.x + a.w, y1 = a.y + a.h / 2;
    const x2 = b.x - 2, y2 = b.y + b.h / 2;
    const dx = Math.max(18, (x2 - x1) * 0.55);
    const d = `M${x1} ${y1} C${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
    paths.push(`<path class="flow" d="${d}" stroke="${stroke}" opacity="${status === "Completed" ? 1 : 0.92}"/>`);
    dots.push(`<circle cx="${x1}" cy="${y1}" r="3" fill="${stroke}"/>`);
    dots.push(`<circle cx="${x2}" cy="${y2}" r="3" fill="${stroke}"/>`);
    // 连线游走光点**已撤回**（2026-11-06）。
    // 用 SMIL <animateMotion path="..."> 实现，结果在画布上画出两条贯穿卡片区的
    // 竖线 —— <circle> 不带 cx/cy 时默认落在 (0,0)，一旦 animateMotion 没按预期
    // 接管，圆点就会退化成异常图形，而且随状态变色（深蓝/浅紫），非常显眼。
    // 教训：往会被反复重建的 SVG 里塞 SMIL 动画，失败模式是"画错"而不是"不动"，
    // 代价比收益大。连线本身的流动交给 CSS 的 dash 动画（见 style.css），够了。
    void d;
  });

  const agg = $("#aggCard");
  if (agg) {
    const a = rel(agg);
    if (!a) { _needsRedraw = true; return; }
    const outs = $$("#colOut .res");
    outs.forEach((res, i) => {
      const b = rel(res);
      if (!b) { _needsRedraw = true; return; }
      // 起点高度**对齐终点**，不要按卡片高度百分比铺开。
      // 按百分比（0.32+i*0.2）是为 400px 的短卡片设计的；整合列改成完整展开后
      // 卡片能到 865px，同一条线就从卡片很低的位置斜着往上拉到右上角的卡片，
      // 中间横穿一大片空白，看起来像「飘在空中没连上」。
      // 现在从卡片右缘、与目标同高的位置水平出发，视觉上就是从卡里伸出来的。
      // 起点落在整合卡的**中部区间**（30%~68% 高度）内均匀铺开：
      // 既不是全部挤在同一个点上（那样像一把扇子收得太死），
      // 也不是铺满整张卡（那样五条变平行线，没有「从中间散出去」的感觉）。
      const x1 = a.x + a.w;
      const x2 = b.x - 2, y2 = b.y + Math.min(46, b.h / 2);
      const spreadN = Math.max(1, outs.length - 1);
      const y1 = a.y + a.h * (0.40 + (i / spreadN) * 0.28);   // 40% ~ 68%
      // 标准 S 曲线：控制点水平延伸，落差交给起止点自己决定。
      // 从同一个点出发 + 各自不同的终点高度，自然就成了扇形。
      const dx = Math.max(40, (x2 - x1) * 0.55);
      const stroke = ["#7257d6", "#2f6bed", "#2e9e6b"][i % 3];
      const d = `M${x1} ${y1} C${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      paths.push(`<path class="flow" d="${d}" stroke="${stroke}" opacity="0.85"/>`);
      dots.push(`<circle cx="${x1}" cy="${y1}" r="3" fill="${stroke}"/>`);
      dots.push(`<circle cx="${x2}" cy="${y2}" r="3" fill="${stroke}"/>`);
    });
  }

  svg.innerHTML = paths.join("") + dots.join("") + sparks.join("");

  // 有元素当时还没布局好 → 下一帧补画一次。
  // 只补一次：如果下一帧仍不可用，说明是持续性状态（比如隐藏的列），
  // 再补也是白补，还会变成每帧重绘的死循环。
  if (_needsRedraw) {
    _needsRedraw = false;
    requestAnimationFrame(() => drawWires());
  }
}

let _wireTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(_wireTimer);
  _wireTimer = setTimeout(drawWires, 120);
});

// 视图切换 / 从别的页面跳回来时补画一次。
// 为什么需要：board 如果在「还没显示」的时刻渲染，元素的 rect 会是 0，
// drawWires 只能跳过（见 rel() 里的校验）。切回来之后没有新事件触发重绘，
// 线就一直缺着 —— 表现为"这个项目没有连线"。
// 用两段延迟：hashchange 时 DOM 往往还没换完，80ms 后再补一次更保险。
window.addEventListener("hashchange", () => {
  clearTimeout(_wireTimer);
  _wireTimer = setTimeout(drawWires, 80);
  setTimeout(drawWires, 300);
});

/* 尺寸监听**不能在模块顶层绑**：#board 是 renderBoard 动态生成的，
   脚本执行到这一行时它还不存在，document.getElementById 拿到 null，
   于是绑了个寂寞 —— 这正是「连线被纵向拉伸成斜线」的真凶：
   board 后来变高了，viewBox 还停在旧高度，当时 preserveAspectRatio="none"
   允许 x/y 各按各的比例拉伸，横向的弧线就被拉成了穿卡片的斜线。
   两处都已修：绑定挪进 drawWires（见那里的 _roBound），首绘时 board 一定存在；
   且改用 xMidYMid meet 等比缩放，虚线不会再被拉成忽粗忽细的糊边。 */

function agentName(id) {
  const a = STATE.agents.find((x) => x.id === id);
  return a ? a.name : id ? id : "-";
}


// ---------------- Agent Center ----------------
function renderAgents() {
  const agents = STATE.agents || [];
  const cards = agents.map((a) => {
    const m = a.metrics || {};
    const loadPct = Math.round((a.running / Math.max(1, a.max_concurrency)) * 100);
    const successPct = (m.total || 0) > 0 ? Math.round((m.success_rate || 0) * 100) : -1;   // -1 = 无执行记录
    const speedPct = m.avg_latency_ms ? Math.max(8, 100 - Math.min(100, m.avg_latency_ms / 60)) : 70;
    const bars = [
      ["成功率", successPct, successPct < 0 ? "—" : `${successPct}%`, "#34c07a"],
      ["当前负载", loadPct, `${a.running}/${a.max_concurrency}`, loadPct > 66 ? "#e0a94a" : "#6d8ef5"],
      ["响应速度", Math.round(speedPct), dur(m.avg_latency_ms), "#5cb8d8"],
    ].map(([label, pct, val, color]) => `
      <div class="score-row"><span>${label}</span>
        <span class="track"><i style="width:${pct < 0 ? 0 : Math.min(100, Math.max(4, pct))}%;background:${color}"></i></span>
        <span class="num">${val}</span></div>`).join("");
    const isMaster = (a.role || "") === "master";
    const apiProvider = agentApiProvider(a);
    return `
      <div class="card agent-card${isMaster ? " is-master" : ""}${a.id === STATE.focusAgent ? " focus" : ""}"${a.id === STATE.focusAgent ? ` id="agent-${esc(a.id)}"` : ""}>
        <div class="head">
          <span class="avatar">${assistIconFor(a.name)
            ? `<img src="${assistIconFor(a.name)}" alt="" draggable="false" />`
            : esc(a.name.slice(0, 2))}</span>
          <div class="meta" style="flex:1">
            <b>${esc(a.name)}${isMaster ? `<span class="master-badge">主 Agent</span>` : ""}</b>
            <small>${esc(a.kind)} · 并发 ${a.running}/${a.max_concurrency} · ${esc(a.endpoint || "内置运行时")}</small>
          </div>
          ${tag(a.status)}
        </div>
        <div>${bars}</div>
        <div class="row" style="font-size:11px;color:var(--muted)">
          <span>执行 <b style="color:var(--text)">${m.total || 0}</b></span>
          <span>成功 <b style="color:var(--ok)">${m.success || 0}</b></span>
          <span>失败 <b style="color:var(--err)">${m.failed || 0}</b></span>
          <span>均值 <b style="color:var(--text)">${dur(m.avg_latency_ms)}</b></span>
        </div>
        <div class="row">
          ${isMaster
            ? `<button class="btn small" data-agent-act="clear-master">取消主 Agent</button>`
            : `<button class="btn small primary" data-agent-act="master" data-agent-id="${esc(a.id)}">设为主 Agent</button>`}
          <button class="btn small" data-agent-act="edit" data-agent-id="${esc(a.id)}">编辑</button>
          ${apiProvider ? `<button class="btn small" data-agent-act="api" data-agent-id="${esc(a.id)}"
              title="只配置 ${esc(a.name)} 使用的 ${esc(apiProvider)} 通道；写入项目 .env">API 配置</button>` : ""}
        </div>
        <div class="row">
          <button class="btn small" data-agent-act="scan" data-agent-id="${esc(a.id)}"
                  title="扫描本地 CLI 是否存在；路径不对可直接去 API 配置改">扫描</button>
          <button class="btn small" data-agent-act="health" data-agent-id="${esc(a.id)}">健康检查</button>
          <button class="btn small" data-agent-act="toggle" data-agent-id="${esc(a.id)}">
            ${a.status === "offline" ? "上线" : "下线"}
          </button>
          <button class="btn small danger" data-agent-act="delete" data-agent-id="${esc(a.id)}">删除</button>
        </div>
      </div>`;
  }).join("");

  // 顶部状态条：主 Agent 是谁、没有主 Agent 时该干什么。
  // 「主 Agent 可随时切换」是用户明确要求的能力，那就得让当前状态一眼可见 ——
  // 藏在某张卡片里等于没显示（卡片可能滚出视野）。
  const master = (STATE.agents || []).find((a) => (a.role || "") === "master");
  const masterBar = master
    ? `<div class="master-bar ok">
         <b>主 Agent：${esc(master.name)}</b>
         <span class="muted">汇总与最终输出由它承接；切换后新派发的任务会走新的职责划分，在飞任务不打断。</span>
         <div class="spacer"></div>
         <button class="btn small" data-agent-act="clear-master">取消指定</button>
       </div>`
    : `<div class="master-bar warn">
         <b>尚未指定主 Agent</b>
         <span class="muted">汇总与最终输出类任务将无处可派，项目会在收尾阶段报错。任选一个 Agent 点「设为主 Agent」即可。</span>
       </div>`;

  $("#view").innerHTML = `
    ${masterBar}
    <div class="row" style="margin-bottom:14px">
      <span class="muted" style="font-size:12px" title="任务归谁由主 Agent 分析后分配决定，平台不按能力标签匹配；加权评分只用于推模式兜底">分工由主 Agent 分析后分配，平台不按标签匹配</span>
      <div class="spacer"></div>
      <button class="btn small" ${actAttr("healthAll")}>全部健康检查</button>
      <button class="btn small" ${actAttr("catalogRestart")}>重启桥</button>
      <button class="btn small ghost" ${actAttr("purgeOfflineAgents")}
              title="移除接入项后遗留的离线 Worker 卡片；有在飞任务的会被后端拒绝删除">清理离线卡片</button>
      <button class="btn small" ${actAttr("catalogOpen")}>发现与接入</button>
      <button class="btn primary small" ${actAttr("registerAgentModal")}>+ 注册 Agent</button>
    </div>
    ${catalogPanelHtml()}
    <div class="grid cols-2">${cards || `<div class="empty">
      还没有添加任何 Agent。<br/><br/>
      平台不内置执行器，任务全部由你添加的 Agent 完成。<br/><br/>
      <button class="btn primary" ${actAttr("registerAgentModal")}>+ 注册 Agent</button>
    </div>`}</div>`;
  // 从底栏协作助手点过来的：把那张卡滚进视野，否则跳过去还要自己找
  if (STATE.focusAgent) {
    const el = document.getElementById(`agent-${STATE.focusAgent}`);
    if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
    // 只跳一次：SSE 现在也会重绘本页，不清掉会每次事件都把页面滚回来
    STATE.focusAgent = null;
  }
  loadCatalog();
}

// ---------------- Agent 目录：发现与接入 ----------------
// 平台不内置执行器，别人拿到的空池最难跨过去。这里把「本机装了什么 →
// 一键写进 bridges.json → 重启桥自动注册」做成可点的一条路。
// 刻意不代下载/安装：安装命令会写系统目录，控制台又是本机无鉴权 admin。
// 目录默认收起：13 张卡片 + 官方文档/安装命令会占满首屏，把主 Agent 列表挤到下面。
// 顶部「发现与接入」按钮与卡片右上角的「展开」都能打开，状态记在模块级变量里，
// SSE 重绘不会把它又撑开。
STATE.CATALOG_STATE = { data: null, at: 0, notice: "", collapsed: true, filter: "" };

function catalogPanelHtml() {
  return `<div class="card catalog-panel" id="catalogPanel">
    <div class="card-head">
      <h3>发现与接入</h3>
      <span class="sub" id="catalogSummary">扫描本机 Agent…</span>
      <div class="spacer"></div>
      <input class="cat-filter" id="catalogFilter" type="search" placeholder="搜索名称 / 命令"
             value="${esc(STATE.CATALOG_STATE.filter)}" ${STATE.CATALOG_STATE.collapsed ? "disabled" : ""} />
      <button class="btn small" ${actAttr("catalogScan")}>重新扫描</button>
      <button class="btn small" ${actAttr("customCliModal")} title="接入目录里没有的本地 CLI（qwen / aider / 自研工具）">+ 自定义通用 CLI</button>
      <button class="btn small primary" ${actAttr("catalogDiscover")}>按本机安装重建</button>
      <button class="btn small cat-toggle" aria-expanded="${!STATE.CATALOG_STATE.collapsed}"
              ${actAttr("catalogToggle")}>${STATE.CATALOG_STATE.collapsed ? "▸ 展开" : "▾ 收起"}</button>
    </div>
    <div class="card-body"${STATE.CATALOG_STATE.collapsed ? " hidden" : ""}>
      <div class="catalog-notice" id="catalogNotice" hidden></div>
      <div class="catalog-grid" id="catalogBody"></div>
      <p class="muted catalog-foot">
        平台不代下载/安装：上方命令均摘自官方文档，点「复制」后请自己核对再粘进终端执行 ——
        平台只写剪贴板，绝不下载或执行。装好点「重新扫描」。
        接入只写 bridges.json，点「重启桥」后才会注册进 Agent 池；查不到权威命令的条目只给官方下载页，绝不编命令。
      </p>
    </div>
  </div>`;
}

function renderCatalog(data) {
  const body = $("#catalogBody"), sum = $("#catalogSummary"), notice = $("#catalogNotice");
  if (!body) return;
  const all = data.catalog || [];
  const q = String(STATE.CATALOG_STATE.filter || "").trim().toLowerCase();
  const items = q
    ? all.filter((it) => [it.name, it.desc, it.cli, it.provider, it.skills]
        .some((v) => String(v || "").toLowerCase().includes(q)))
    : all;
  if (sum) sum.textContent = `本机检测到 ${data.installed_count || 0} 个 · 可接入 ${data.supported_count || 0} 个`
    + (data.generic_count ? ` · 通用通道 ${data.generic_count} 个` : "")
    + ` · 共 ${all.length} 项` + (q ? ` · 匹配 ${items.length} 项` : "");
  if (notice) {
    notice.hidden = !STATE.CATALOG_STATE.notice;
    notice.innerHTML = esc(STATE.CATALOG_STATE.notice).replace(/\n/g, "<br>");
  }
  if (!items.length) {
    body.innerHTML = `<div class="empty">没有匹配「${esc(q)}」的 Agent</div>`;
    return;
  }
  body.innerHTML = items.map((it) => {
    const linked = it.added || it.generic_added;
    const providerCount = (it.same_provider_terminals || []).length;
    const connected = linked || providerCount > 0;
    const linkedCount = linked ? (it.terminals || []).length : providerCount;
    const state = connected
      ? `<span class="cat-tag ok">已接入${linkedCount ? ` ${linkedCount}` : ""}</span>`
      : it.installed ? `<span class="cat-tag run">本机已装</span>`
        : `<span class="cat-tag mute">未检测到</span>`;
    const support = it.supported ? ""
      : it.can_generic ? `<span class="cat-tag warn">需自定义命令</span>`
        : `<span class="cat-tag mute">接不了</span>`;
    // 同 provider 已存在手工终端：接入会多起一条桥抢同一 CLI，先把这件事摆到脸上。
    const dups = it.same_provider_terminals || [];
    const dup = (!linked && dups.length)
      ? `<span class="cat-tag warn" title="已有同类终端：${esc(dups.join("、"))}。再接入会出现两个 Worker 抢同一 CLI；只想让现有终端生效请点「重启桥」。">已有同类 ${dups.length} 个</span>`
      : "";
    const path = it.path ? `<span class="cat-path" title="${esc(it.path)}">${esc(it.path)}</span>` : "";
    // 安装命令逐条摆在脸上再让人复制：这是要粘进终端执行的东西，
    // 不能做成「点一下按钮不知道复制了啥」的黑盒。命令来自服务端目录，
    // 按钮只带 (id, 序号)，不把整条命令塞进 data-args 属性里。
    const installs = Array.isArray(it.install) ? it.install : [];
    const installHtml = installs.length
      ? `<div class="cat-install">
           <div class="cat-install-head" title="命令摘自官方文档；复制后请自行核对再粘进终端执行，平台不执行">官方安装命令</div>
           ${installs.map((c, i) => `<div class="cat-install-row">
             <div class="cat-install-top">
               <span class="cat-install-label">${esc(c.label)}</span>
               <button class="btn small" title="复制安装命令（只写入剪贴板，平台不执行）" ${actAttr("catalogCopyInstall", [it.id, i])}>复制</button>
             </div>
             <code class="cat-install-cmd">${esc(c.cmd)}</code>
           </div>`).join("")}
         </div>`
      : `<p class="cat-hint">暂无核实过的官方命令行安装方式，请从官方下载页取安装包。</p>`;
    const link = it.official
      ? `<a class="cat-link" href="${esc(it.official)}" target="_blank" rel="noopener noreferrer">${installs.length ? "官方文档 ↗" : "官方下载 ↗"}</a>` : "";
    let action;
    if (!it.supported && !it.can_generic) {
      action = `<button class="btn small" disabled title="${esc(it.reason)}">接不了</button>`;
    } else if (linked) {
      action = `<button class="btn small" ${actAttr("catalogRemove", [it.id])}>移除接入</button>
                <button class="btn small" ${actAttr("catalogCopy", [`python tools/start_bridges.py --only catalog-${it.id} --headless`])}>复制启动命令</button>`
        + (it.supported
          ? `<button class="btn small" ${actAttr("catalogSetPath", [it.id])}>本地路径</button>`
          : `<button class="btn small" ${actAttr("catalogGenericOpen", [it.id])}>改参数</button>`);
    } else if (it.supported) {
      action = `<button class="btn ${providerCount ? "" : "primary"} small" ${actAttr("catalogAdd", [it.id])}>
                  ${providerCount ? "再加一条" : "接入项目"}</button>
                <button class="btn small" ${actAttr("catalogSetPath", [it.id])}>本地路径</button>`;
    } else {
      action = `<button class="btn primary small" ${actAttr("catalogGenericOpen", [it.id])}>用通用通道接入</button>`;
    }
    return `<div class="cat-card ${linked ? "added" : ""}">
      <div class="cat-top"><span class="cat-ico">${brandIco(it.icon || "gpt", 18)}</span>
        <b>${esc(it.name)}</b><div class="spacer"></div>${state}${support}${dup}</div>
      <p class="cat-desc">${esc(it.desc)}</p>
      ${path}${it.install_hint ? `<p class="cat-hint">${esc(it.install_hint)}</p>` : ""}
      ${!it.supported && !it.can_generic ? `<p class="cat-hint warn">${esc(it.reason)}</p>` : ""}
      ${!it.supported && it.can_generic
        ? `<p class="cat-hint">桥没有内置它的调用协议，但它是命令行程序 —— 自己填命令就能接：
           平台照单执行，拿不到步骤树与认证提示。</p>` : ""}
      ${it.install_note ? `<p class="cat-hint">${esc(it.install_note)}</p>` : ""}
      ${installHtml}
      <div class="cat-actions">${action}${link}</div>
      <div class="cat-form" id="catForm-${esc(it.id)}" hidden></div>
    </div>`;
  }).join("");
}

function catalogGenericFormHtml(it) {
  // 关键：用 list_all 回传的已存配置预填，而不是目录里的静态默认值。
  // 否则点「改参数」看到的是默认值，一保存就把用户填过的 bin/args/格式全洗掉。
  const g = it.generic_config || {};
  const t = it.linked_terminal || {};
  const id = esc(it.id);
  // 本机已扫到的真实路径优先：CLI 装在非 PATH 目录（WinGet/Scoop/pnpm）或命中的是
  // 官方别名时，回退到 generic_bin/cli 会把表单预填成一个「现在 which 不到」的名字，
  // 保存后又变成「找不到可执行文件」。
  const bin = g.bin || it.path || it.generic_bin || it.cli || "";
  const args = (g.args || []).map((x) => String(x).includes(" ") ? `"${x}"` : String(x)).join(" ");
  const via = g.prompt_via || "argv";
  const out = g.output || "text";
  const sel = (v, cur) => (v === cur ? " selected" : "");
  return `<div class="cat-form-grid">
    <label>可执行文件
      <input id="cg-bin-${id}" value="${esc(bin)}" placeholder="opencode 或完整路径"></label>
    <label>固定参数
      <input id="cg-args-${id}" value="${esc(args)}" placeholder="run --print-logs false"></label>
    <label>提示词投递
      <select id="cg-via-${id}">
        <option value="argv"${sel("argv", via)}>追加到参数末尾</option>
        <option value="stdin"${sel("stdin", via)}>写进标准输入</option>
      </select></label>
    <label>输出格式
      <select id="cg-out-${id}">
        <option value="text"${sel("text", out)}>纯文本（整段就是正文）</option>
        <option value="json"${sel("json", out)}>单个 JSON</option>
        <option value="ndjson"${sel("ndjson", out)}>逐行 JSON（NDJSON）</option>
      </select></label>
    <label>正文路径
      <input id="cg-path-${id}" value="${esc(g.text_path || "")}" placeholder="留空自动找，如 result.text"></label>
    <label>工作目录
      <input id="cg-cwd-${id}" value="${esc(g.cwd || "")}" placeholder="留空用仓库根目录"></label>
    <label>最大并发
      <input id="cg-conc-${id}" type="number" min="1" max="16" value="${esc(t.concurrency || 2)}"></label>
    <label>能力边界 accept
      <input id="cg-accept-${id}" value="${esc(t.accept || "read,write,exec")}"></label>
    <div class="cat-form-actions">
      <button class="btn small" ${actAttr("catalogGenericProbe", [it.id])}>自动探测协议</button>
      <button class="btn primary small" ${actAttr("catalogGenericSubmit", [it.id])}>写入并接入</button>
      <button class="btn small" ${actAttr("catalogGenericClose", [it.id])}>取消</button>
    </div>
    <div id="cg-probe-${id}" class="cat-probe-result" hidden></div>
    <p class="cat-hint">「自动探测」会实际执行一次该 CLI（--help 与一句「回复两个字：就绪」），只读不改文件，约 20 秒超时。
      探测结果只填表单、不落盘，确认后再点「写入并接入」。填错时桥会把原始输出当正文回传，不会静默丢内容。
      写完只落了配置，点「重启桥」才注册进 Agent 池。</p>
  </div>`;
}

function catalogGenericOpen(id) {
  const it = ((STATE.CATALOG_STATE.data || {}).catalog || []).find((x) => x.id === id);
  if (!it) return;
  // 同时只开一个：多个表单并排容易改错行
  document.querySelectorAll(".cat-form").forEach((el) => { el.hidden = true; el.innerHTML = ""; });
  const box = document.getElementById(`catForm-${id}`);
  if (!box) return;
  box.innerHTML = catalogGenericFormHtml(it);
  box.hidden = false;
}

function catalogGenericClose(id) {
  const box = document.getElementById(`catForm-${id}`);
  if (box) { box.hidden = true; box.innerHTML = ""; }
}

async function catalogGenericProbe(id) {
  const out = document.getElementById(`cg-probe-${id}`);
  const binEl = document.getElementById(`cg-bin-${id}`);
  const bin = binEl ? String(binEl.value || "").trim() : "";
  if (!out) return;
  if (!bin) { toast("先填可执行文件，再点自动探测", "err"); return; }

  out.hidden = false;
  out.className = "cat-probe-result probing";
  out.innerHTML = `正在探测 <b>${esc(bin)}</b> …（--help + 一次最小提示词，约 20 秒内）`;
  try {
    const r = await api("/api/agent-catalog/probe", {
      method: "POST", body: { bin },
    });
    if (!r || !r.config) {
      out.className = "cat-probe-result warn";
      out.innerHTML = esc(r?.warning || r?.error || "探测没有返回配置建议");
      return;
    }
    const c = r.config;
    const set = (k, v) => {
      const el = document.getElementById(`cg-${k}-${id}`);
      if (el) el.value = v ?? "";
    };
    set("bin", c.bin || bin);
    set("args", (c.args || []).map((x) => String(x).includes(" ") ? `"${x}"` : String(x)).join(" "));
    set("via", c.prompt_via || "argv");
    set("out", c.output || "text");
    set("path", c.text_path || "");

    const level = r.confidence || "low";
    out.className = `cat-probe-result ${level}`;
    const evidence = (r.evidence || []).map((x) => `<li>${esc(x)}</li>`).join("");
    out.innerHTML = `<div class="probe-head">探测结果 · 置信度 <b>${esc(level)}</b>${r.ok ? "" : "（未拿到正文，请人工确认）"}</div>`
      + (evidence ? `<ul class="probe-evidence">${evidence}</ul>` : "")
      + (r.warning ? `<div class="probe-warning">${esc(r.warning)}</div>` : "")
      + `<div class="probe-note">已填入上方表单，确认无误后再点「写入并接入」。</div>`;
    toast(level === "high" ? "探测完成，配置已自动填入" : "探测完成，请核对表单", level === "high" ? "ok" : "err");
  } catch (e) {
    out.className = "cat-probe-result warn";
    out.innerHTML = `探测失败：${esc(e?.message || String(e))}`;
  }
}

async function catalogGenericSubmit(id) {
  const val = (k) => {
    const el = document.getElementById(`cg-${k}-${id}`);
    return el ? String(el.value || "").trim() : "";
  };
  const body = {
    id,
    bin: val("bin"),
    args: val("args"),
    prompt_via: val("via") || "argv",
    output: val("out") || "text",
    text_path: val("path"),
    cwd: val("cwd"),
    concurrency: Number(val("conc")) || 2,
    accept: val("accept") || "read,write,exec",
  };
  if (!body.bin) { toast("先填可执行文件（如 opencode，或完整路径）", "err"); return; }
  try {
    const r = await api("/api/agent-catalog/generic", { method: "POST", body });
    STATE.CATALOG_STATE.notice = r.hint
      + (r.installed ? "" : `\n⚠ 本机找不到「${body.bin}」：先装好它，或把「可执行文件」改成完整路径。`);
    await loadCatalog(true);
    toast(r.created ? "已用通用通道接入，重启桥后生效" : "配置已更新", "ok");
  } catch (e) {
    toast(e.message, "err");
  }
}

/* ---- 目录外 CLI（qwen / aider / 自研工具）----
   网页端以前只能接目录里有的条目；启动器可以「手动填写可执行文件」，
   两边口径分裂。这里补一个弹窗：填 bin → 可选自动探测 → 写入（custom-<名>）。 */
function customCliModal() {
  showModal(`
    <div class="modal-head"><h2>接入自定义 CLI</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="field"><label>可执行文件（名称或完整路径）</label>
        <input id="cc-bin" placeholder="例如 qwen / aider，或 D:\\tools\\qwen.exe" />
        <span class="hint">不在 PATH 里也能接：填完整路径即可；本机找不到会提示</span></div>
      <div class="field"><label>显示名（可选）</label>
        <input id="cc-name" placeholder="默认用可执行文件名" /></div>
      <div class="field"><label>固定参数（可选，空格分隔，支持引号）</label>
        <input id="cc-args" placeholder="例如 run --no-tui" /></div>
      <div class="form-row">
        <div class="field"><label>提示词投递</label>
          <select id="cc-via">
            <option value="argv">argv（拼在命令末尾）</option>
            <option value="stdin">stdin（写入标准输入）</option>
          </select></div>
        <div class="field"><label>输出解析</label>
          <select id="cc-out">
            <option value="text">text（纯文本）</option>
            <option value="json">json（取结论字段）</option>
            <option value="ndjson">ndjson（事件流）</option>
          </select></div>
      </div>
      <div id="cc-probe" class="cat-probe-result" hidden></div>
      <p class="cat-hint">「自动探测」会实际执行一次该 CLI（--help + 一句「回复两个字：就绪」），
        只读不改文件，约 20 秒超时。探测只填表单，不落盘。
        写入只落配置，点「重启桥」才会注册进 Agent 池。</p>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("probeCustomCli")}>自动探测</button>
      <div class="spacer"></div>
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("submitCustomCli")}>写入并接入</button>
    </div>`);
  const bin = $("#cc-bin");
  if (bin) bin.focus();
}

async function probeCustomCli() {
  const out = $("#cc-probe");
  const bin = ($("#cc-bin")?.value || "").trim();
  if (!out) return;
  if (!bin) { toast("先填可执行文件再探测", "err"); return; }
  out.hidden = false;
  out.className = "cat-probe-result probing";
  out.innerHTML = `正在探测 <b>${esc(bin)}</b> …（约 20 秒内）`;
  try {
    const r = await api("/api/agent-catalog/probe", { method: "POST", body: { bin } });
    const cfg = (r && r.config) || {};
    if (!cfg.bin) {
      out.className = "cat-probe-result warn";
      out.innerHTML = esc((r && (r.warning || r.error)) || "探测没拿到配置建议，请手动填写");
      return;
    }
    if ($("#cc-args") && (cfg.args || []).length) $("#cc-args").value = cfg.args.join(" ");
    if ($("#cc-via") && cfg.prompt_via) $("#cc-via").value = cfg.prompt_via;
    if ($("#cc-out") && cfg.output) $("#cc-out").value = cfg.output;
    if ($("#cc-bin") && cfg.bin) $("#cc-bin").value = cfg.bin;
    out.className = "cat-probe-result ok";
    out.innerHTML = `已填入建议配置（置信度 ${esc(r.confidence || "low")}）。核对后点「写入并接入」。`;
  } catch (e) {
    out.className = "cat-probe-result err";
    out.innerHTML = esc(`探测失败：${e.message}`);
  }
}

async function submitCustomCli() {
  const bin = ($("#cc-bin")?.value || "").trim();
  if (!bin) { toast("可执行文件必填", "err"); return; }
  const body = {
    id: "",      // 空 id → 后端按 custom-<可执行文件名> 生成
    bin,
    name: ($("#cc-name")?.value || "").trim(),
    args: ($("#cc-args")?.value || "").trim(),
    prompt_via: $("#cc-via")?.value || "argv",
    output: $("#cc-out")?.value || "text",
  };
  try {
    const r = await api("/api/agent-catalog/generic", { method: "POST", body });
    closeModal();
    STATE.CATALOG_STATE.notice = (r && r.hint)
      || "已接入；点「重启桥」后才会注册进 Agent 池";
    if (r && !r.installed) {
      STATE.CATALOG_STATE.notice += `\n⚠ 本机找不到「${bin}」：先装好它，或把可执行文件改成完整路径。`;
    }
    await loadCatalog(true);
    toast(r && r.created ? "已接入自定义 CLI" : "配置已更新", "ok");
  } catch (e) {
    toast(`写入失败：${e.message || e}`, "err");
  }
}

async function loadCatalog(force = false) {
  const body = $("#catalogBody");
  if (!body) return;
  if (!force && STATE.CATALOG_STATE.data && Date.now() - STATE.CATALOG_STATE.at < 30000) {
    renderCatalog(STATE.CATALOG_STATE.data);
    return;
  }
  try {
    const data = await api("/api/agent-catalog");
    STATE.CATALOG_STATE.data = data; STATE.CATALOG_STATE.at = Date.now();
    renderCatalog(data);
  } catch (e) {
    // 后端是常驻 Python 进程：改了 api.py 不重启，新路由就是 404。
    // 给一句能直接照做的提示，别让人对着 "not found" 猜是不是功能坏了。
    const stale = /not found|HTTP 404/i.test(String(e.message || ""));
    const sum = $("#catalogSummary");
    if (sum) sum.textContent = stale ? "后端待重启" : "读取失败";
    body.innerHTML = stale
      ? `<div class="empty catalog-stale">
           <b>后端还是旧代码，/api/agent-catalog 未注册。</b><br><br>
           前端是静态文件，刷新就生效；<b>后端 Python 进程必须重启</b>：<br>
           <code>python tools/stop_all.py</code> → <code>start-platform.bat</code><br><br>
           注意先确认 8000 端口只留一个平台实例（重复双击会起出多个，
           请求随机落到旧进程）。<code>netstat -ano -p tcp | findstr :8000</code>
         </div>`
      : `<div class="empty">读取目录失败：${esc(e.message)}</div>`;
  }
}

async function catalogScan() {
  STATE.CATALOG_STATE.notice = "";
  await loadCatalog(true);
  toast("已重新扫描本机 Agent", "ok");
}

async function catalogDiscover() {
  try {
    // 先探测展示计划，确认后写入 —— 重建会重写 bridges.json，不能悄悄做
    const plan = await api("/api/agent-catalog/discover");
    const found = Object.values(plan.detected || {});
    const skipped = Object.values(plan.skipped || {});
    if (!found.length) {
      toast("本机没发现可用的 Agent CLI，先装好 dsh / claude / pi / codex 再试", "warn");
      return;
    }
    const lines = found.map(x => `  ✓ ${x.name} — ${x.path}`).concat(
      skipped.map(x => `  ✗ ${x.name} — 未安装`));
    const msg = `按本机已装 Agent 重建 bridges.json？\n\n${lines.join("\n")}\n\n`
      + `没装的终端会移除，同名重复终端会去掉（本次去掉 ${plan.removed_duplicates} 个）。`;
    if (!confirm(msg)) return;
    const r = await api("/api/agent-catalog/discover", { method: "POST", body: {} });
    STATE.CATALOG_STATE.notice = `已按本机安装重建：${r.detected ? Object.keys(r.detected).length : 0} 个终端`
      + `（去掉重复 ${r.removed_duplicates} 个）。点「重启桥」后生效。`;
    toast("已按本机安装重建终端表", "ok");
    await loadCatalog(true);
  } catch (e) {
    toast(`重新发现失败：${e.message}`, "err");
  }
}

async function catalogAdd(id, force = false) {
  try {
    const r = await api("/api/agent-catalog/add", { method: "POST", body: { id, force } });
    // 同 provider 已有手工终端：后端默认不写，把选择权交回给用户。
    if (r.needs_confirm) {
      if (!confirm(r.hint + "\n\n仍要新增一条桥吗？")) return;
      return catalogAdd(id, true);
    }
    STATE.CATALOG_STATE.notice = (r.created ? "已写入 bridges.json。" : "该 Agent 已在配置里。")
      + "\n" + r.hint + (r.installed ? "" : "\n⚠ 本机还没检测到这个 CLI，请先按官网说明安装。")
      + "\n启动命令：" + r.command;
    await loadCatalog(true);
    toast(r.created ? "已写入配置，点「重启桥」生效" : "已在配置中", "ok");
  } catch (e) {
    toast(e.message, "err");
  }
}

function catalogSetPath(id) {
  const it = (STATE.CATALOG_STATE.data?.catalog || []).find((x) => x.id === id);
  if (!it || !it.provider) { toast("这一项没有可配置的 provider", "warn"); return; }
  const key = `RABBIT_CLI_${String(it.provider).toUpperCase()}`;
  showModal(`
    <div class="modal-head"><h2>本地 CLI 路径 · ${esc(it.name)}</h2>
      <button class="x-btn" ${actAttr("closeModal")}>×</button></div>
    <div class="modal-body">
      <div class="mini-note">写入项目 <span class="mono">.env</span> 的 ${esc(key)}；预检与桥都会优先读它。
        留空并保存 = 清除这个路径。</div>
      <div class="field"><label>可执行文件完整路径</label>
        <input id="cat-cli-path" class="mono" value="${esc(it.path || "")}"
               placeholder="例如 D:\\software\\nodejs\\node_global\\dsh.CMD" />
        <span class="hint">Windows 的 .CMD / .exe 都可以；路径不对时预检会明确报找不到。</span></div>
    </div>
    <div class="modal-foot">
      <button class="btn" ${actAttr("closeModal")}>取消</button>
      <button class="btn primary" ${actAttr("catalogSavePath", [id])}>保存路径</button>
    </div>`);
}

async function catalogSavePath(id) {
  const it = (STATE.CATALOG_STATE.data?.catalog || []).find((x) => x.id === id);
  if (!it || !it.provider) { toast("找不到这个目录项", "err"); return; }
  const key = `RABBIT_CLI_${String(it.provider).toUpperCase()}`;
  const value = String($("#cat-cli-path")?.value || "").trim();
  try {
    await api("/api/api-config", {
      method: "POST",
      body: value ? { values: { [key]: value } } : { remove: [key] },
    });
    closeModal();
    toast(value ? "本地路径已保存；重新扫描后生效" : "本地路径已清除", "ok");
    await loadCatalog(true);
  } catch (e) { toast(`保存失败：${e.message}`, "err"); }
}

async function catalogRestart(force = false) {
  try {
    const r = await api("/api/agent-catalog/restart", { method: "POST", body: { force } });
    if (r.needs_confirm) {
      if (!confirm(r.hint)) return;
      return catalogRestart(true);
    }
    STATE.CATALOG_STATE.notice = r.hint;
    toast(r.started ? "桥已重启，等几秒重新注册" : r.hint, r.started ? "ok" : "warn");
    if (STATE.CATALOG_STATE.data) renderCatalog(STATE.CATALOG_STATE.data);
    // 桥是异步注册进 /api/workers 的，延迟补一次刷新，Agent 池卡片会自己亮起来
    if (r.started) setTimeout(() => refresh(true), 4000);
  } catch (e) {
    // 后端是常驻 Python 进程：改了 api.py 不重启，这个新路由就是 404。
    // 别让人对着 "not found" 猜是不是按钮坏了。
    const stale = /not found|HTTP 404/i.test(String(e.message || ""));
    toast(stale
      ? "后端还是旧代码：请重启平台（python tools/stop_all.py → start-platform.bat）后再点重启桥"
      : `重启桥失败：${e.message}`, "err");
  }
}

function catalogToggle() {
  STATE.CATALOG_STATE.collapsed = !STATE.CATALOG_STATE.collapsed;
  renderAgents();
}

function catalogOpen() {
  STATE.CATALOG_STATE.collapsed = false;
  renderAgents();
  const el = document.getElementById("catalogPanel");
  if (el) el.scrollIntoView({ block: "start", behavior: "smooth" });
}

// 移除接入项后，旧的拉取型 Worker 卡片只是转离线、不会自己消失。
// 以前只能命令行跑 tools/purge_agents.py；这里用现成的 DELETE /api/agents/{id}
// 清掉离线卡片，后端会拒绝删有在飞任务的 Agent，所以不用自己判状态。
async function purgeOfflineAgents() {
  const list = (STATE.agents || []).filter(
    (a) => String(a.kind || "").toLowerCase() === "remote" && a.status === "offline");
  if (!list.length) { toast("没有离线的 Worker 卡片", "ok"); return; }
  if (!confirm(`将删除 ${list.length} 张离线卡片：\n`
    + list.map((a) => `· ${a.name}`).join("\n")
    + "\n\n有在飞任务的 Agent 后端会拒绝删除。桥若仍在运行，重启后才会重新注册。")) return;
  let ok = 0, fail = 0;
  for (const a of list) {
    try {
      await api(`/api/agents/${encodeURIComponent(a.id)}`, { method: "DELETE" });
      ok += 1;
    } catch (e) { fail += 1; }
  }
  toast(`已清理 ${ok} 张离线卡片` + (fail ? `，${fail} 张被拒绝（可能有在飞任务）` : ""),
    fail ? "warn" : "ok");
  refresh(true);
}

async function catalogRemove(id) {
  try {
    const r = await api("/api/agent-catalog/remove", { method: "POST", body: { id } });
    STATE.CATALOG_STATE.notice = r.hint;
    await loadCatalog(true);
    toast(r.removed ? "已移除接入项" : r.hint, "ok");
  } catch (e) {
    toast(e.message, "err");
  }
}

async function catalogCopy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("启动命令已复制", "ok");
  } catch (e) {
    toast("复制失败，请手动复制：" + text, "warn");
  }
}

// 「复制安装命令」只从服务端返回的目录数据里取命令，不信任 DOM 上的字符串。
// 平台不下载、不执行、不拼接 shell —— 写完剪贴板就结束。
async function catalogCopyInstall(id, idx) {
  const items = (STATE.CATALOG_STATE.data && STATE.CATALOG_STATE.data.catalog) || [];
  const item = items.find((x) => x.id === id);
  const rows = item && Array.isArray(item.install) ? item.install : [];
  const row = rows[Number(idx)];
  if (!row || !row.cmd) { toast("这一项没有可复制的官方安装命令", "warn"); return; }
  try {
    await navigator.clipboard.writeText(row.cmd);
    toast(`已复制「${item.name}」安装命令 · 粘贴前请先核对`, "ok");
  } catch (e) {
    toast("复制失败，请手动选中命令复制：" + row.cmd, "warn");
  }
}

// Agent 卡片的动作统一走事件委托：名字不再拼进内联 onclick。
// 内联 handler 里 esc() 只做 HTML 实体转义，属性被浏览器解码后仍是 JS 源码，
// 名字里的单引号既能截断字符串（按钮全废），配合反斜杠还能注入代码。
function onAgentAction(e) {
  const btn = e.target.closest ? e.target.closest("[data-agent-act]") : null;
  if (!btn) return;
  const act = btn.dataset.agentAct;
  if (act === "clear-master") { clearMaster(); return; }
  const id = btn.dataset.agentId || "";
  const agent = (STATE.agents || []).find((x) => x.id === id);
  if (!agent) { toast("这个 Agent 已经不在了，刷新一下列表", "warn"); return; }
  if (act === "master") setMaster(agent.id, agent.name);
  else if (act === "edit") editAgentModal(agent);
  else if (act === "api") apiConfigModal(agent);
  else if (act === "scan") scanAgent(agent);
  else if (act === "health") healthCheck(agent.id);
  else if (act === "toggle") toggleAgent(agent.id, agent.status === "offline" ? "online" : "offline");
  else if (act === "delete") deleteAgent(agent.id, agent.name);
}

// ---------------- Collaboration ----------------
// ---------------- Memory ----------------
async function renderMemory(opts = {}) {
  const gen = ++renderGen;
  const kind = STATE.memoryKind;
  const url = `/api/memories?limit=200${kind !== "all" ? `&kind=${kind}` : ""}`;
  const { memories } = await api(url);
  if (staleRender(gen)) return;
  STATE.memories = memories;
  const kinds = [["all", "全部"], ["project", "项目记忆"], ["experience", "经验记忆"], ["agent", "Agent 记忆"], ["system", "系统记忆"]];
  const selCount = STATE.memorySel.size;
  const allIds = memories.map((m) => m.id);
  const allChecked = allIds.length > 0 && allIds.every((id) => STATE.memorySel.has(id));
  const outside = Math.max(0, selCount - allIds.filter((id) => STATE.memorySel.has(id)).length);
  const rows = memories.map((m) => `
    <div class="card" style="padding:12px 14px;margin-bottom:9px">
      <div class="row" style="margin-bottom:5px">
        <input type="checkbox" data-mem-check="${esc(m.id)}" ${STATE.memorySel.has(m.id) ? "checked" : ""} ${actAttr("toggleMemorySel", [m.id])}
               aria-label="选择这条记忆" style="width:14px;height:14px;flex:none;cursor:pointer;accent-color:#2f6bed">
        <span class="tag purple">${esc(m.kind)}</span>
        ${tag(m.status)}
        <b style="font-size:12.5px">${esc(m.title)}</b>
        <div class="spacer"></div>
        <span class="muted" style="font-size:10.5px">${hhmmss(m.created_at)} · 命中 ${m.hits}</span>
      </div>
      <div class="muted" style="font-size:12px;white-space:pre-wrap">${esc(String(m.content).slice(0, 320))}</div>
      <div class="row" style="margin-top:7px">
        <span class="muted mono" style="font-size:10.5px">来源 ${esc(m.source || "-")}</span>
        <div class="spacer"></div>
        ${m.status === "pending" ? `
          <button class="btn small" ${actAttr("reviewMemory", [m.id, true])}>入库</button>
          <button class="btn small danger" ${actAttr("reviewMemory", [m.id, false])}>驳回</button>` : ""}
      </div>
    </div>`).join("");

  const memHtml = `
    <div class="tabs">${kinds.map(([k, label]) => `<button class="${k === kind ? "active" : ""}" ${actAttr("setMemoryKind", [k])}>${label}</button>`).join("")}</div>
    <div class="card" style="margin-bottom:12px">
      <div class="card-body" style="display:flex;flex-direction:column;gap:10px">
        <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;flex:none">
            <input type="checkbox" id="memAllCheck" ${allChecked ? "checked" : ""} ${actAttr("toggleMemoryAll")}
                   aria-label="全选本页记忆" style="width:14px;height:14px;cursor:pointer;accent-color:#2f6bed"> 全选本页
          </label>
          <button class="btn small" ${actAttr("selectAllMemoryGlobal")} title="选中当前分类下的全部记忆（含列表外未显示的记录）">整体全选</button>
          <button class="btn small" id="memClearBtn" ${actAttr("clearMemorySel")} ${selCount ? "" : "disabled"}>清空选择</button>
          <span class="muted" id="memSelCount" style="font-size:12px;flex:none">已选 ${selCount} 条</span>
          <span id="memSelHint" style="font-size:12px;color:#2f6bed;flex:none">${outside ? `含列表外 ${outside} 条` : ""}</span>
          <div class="spacer"></div>
          <span class="muted" style="font-size:12px">记忆只影响「规划建议」，不改变「执行权限」；未审核的经验不会进入检索池。</span>
        </div>
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
          <button class="btn small" id="memApproveBtn" ${actAttr("bulkReviewMemory", [true])} ${selCount ? "" : "disabled"}>全部入库</button>
          <button class="btn small" id="memRejectBtn" ${actAttr("bulkReviewMemory", [false])} ${selCount ? "" : "disabled"}>全部驳回</button>
          <button class="btn small danger" id="memDelBtn" ${actAttr("deleteMemorySelected")} ${selCount ? "" : "disabled"}>删除选中${selCount ? ` (${selCount})` : ""}</button>
          <div class="spacer"></div>
          <button class="btn small primary" ${actAttr("memoryModal")}>+ 手动写入</button>
        </div>
      </div>
    </div>
    ${rows || `<div class="card"><div class="empty">该类暂无记忆。执行任务后，主 Agent 会自动沉淀经验候选。</div></div>`}`;

  const viewEl = $("#view");
  if (opts.soft && viewEl.firstElementChild) {
    // SSE 刷新就地打补丁：勾选框与卡片 DOM 身份保留，页面不闪
    const tmp = document.createElement("div");
    tmp.innerHTML = memHtml;
    morphChildren(viewEl, tmp);
  } else {
    viewEl.innerHTML = memHtml;
  }
}

// ---------------- Security ----------------
