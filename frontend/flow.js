/* 任务流程图（独立页面 #/flow）
   ============================================================================
   和攻击图 (#/graph) 一样是项目级跳转页：主 Agent 置顶 → 任务按 layer 分层
   → 金色虚线是分派、蓝色实线是上下游依赖。深色科技画布。

   数据全部来自 STATE.dag / STATE.agents（项目页或 renderProjectSubView 已加载），
   不额外请求后端。渲染做成纯函数：进入页面调 render()，SSE tick 时调 tick()
   只重画 SVG，不重建整页 DOM。
   ========================================================================= */
(function () {
  "use strict";

  let lastSignature = "";

  function masterName() {
    const m = (typeof masterAgentOf === "function" && masterAgentOf()) || {};
    return m.name || (STATE.master && STATE.master.planner_name) || "主 Agent";
  }

  function collect() {
    const dag = STATE.dag;
    if (!dag || !Array.isArray(dag.nodes)) return null;
    const edges = dag.edges || [];
    const nodes = dag.nodes.filter((n) =>
      n.capability !== "planning" &&
      edges.some((e) => e.from === n.id || e.to === n.id));
    const ids = new Set(nodes.map((n) => n.id));
    return {
      nodes,
      edges: edges.filter((e) => ids.has(e.from) && ids.has(e.to)),
    };
  }

  /* 颜色全部读 CSS 变量（style.css 里 :root 浅色 / dark 深色各一套），
     这样画布和节点都随主题切换 —— 以前硬编码深色，切到浅色主题时
     浅背景配深卡片，很突兀。 */
  function cv(name, fallback) {
    try {
      const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
      return v || fallback;
    } catch (e) { return fallback; }
  }
  // 完成=绿(低危同色系)、失败/取消=红、进行中=蓝
  function glow(st) {
    return st === "Completed" ? cv("--cvs-low-line", "#34d399")
      : (st === "Failed" || st === "Cancelled") ? cv("--cvs-vuln-line", "#fb7185")
        : cv("--cvs-node-line", "#60a5fa");
  }
  function fill(st) {
    return st === "Completed" ? cv("--cvs-low-bg", "#0d2b26")
      : (st === "Failed" || st === "Cancelled") ? cv("--cvs-vuln-bg", "#2d1420")
        : cv("--cvs-node-bg", "#122036");
  }
  function txt(st) {
    return st === "Completed" ? cv("--cvs-low-title", "#a7f3d0")
      : (st === "Failed" || st === "Cancelled") ? cv("--cvs-vuln-title", "#fecdd3")
        : cv("--cvs-node-title", "#bfdbfe");
  }

  function buildSvg() {
    const data = collect();
    if (!data || !data.nodes.length) return "";
    const { nodes, edges } = data;
    const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));

    const NW = 190, NH = 66, GAP = 32, LGAP = 96, PAD = 44;
    const ROW_GAP = 14;
    // 每层每行最多放几个。实测 22 个任务时 L1 有 13 个平行任务，
    // 一字排开让 viewBox 宽到 2942px（画布才 1180），右边全被裁；
    // 限制成 6 个一行、超出向下换行，图宽压到约 1300，布局也不再是
    // 「上面一条长横带 + 下面一大片空白」。
    const PER_ROW = 6;
    const MASTER_H = 58;
    const groups = {};
    nodes.forEach((n) => { const L = Number(n.layer || 0); (groups[L] ||= []).push(n); });
    const layers = Object.keys(groups).map(Number).sort((a, b) => a - b);
    const maxCols = Math.min(PER_ROW, Math.max(...layers.map((L) => groups[L].length), 1));
    const W = Math.max(760, PAD * 2 + maxCols * NW + (maxCols - 1) * GAP);
    const topY = PAD + 10;
    const firstTaskY = topY + MASTER_H + 84;

    // 逐层排：每层按 PER_ROW 换行，累计 Y 往下推
    let accY = firstTaskY;
    const bands = layers.map((L) => {
      const list = groups[L];
      const rows = Math.ceil(list.length / PER_ROW);
      const top = accY;
      accY += rows * NH + (rows - 1) * ROW_GAP + LGAP;
      return { L, list, rows, top };
    });
    const H = accY - LGAP + PAD + 30;
    const mx = W / 2 - 124;

    bands.forEach(({ list, top }) => {
      list.forEach((n, i) => {
        const r = Math.floor(i / PER_ROW);
        const c = i % PER_ROW;
        const inRow = Math.min(PER_ROW, list.length - r * PER_ROW);
        n._x = PAD + c * (NW + GAP) + (maxCols - inRow) * (NW + GAP) / 2;
        n._y = top + r * (NH + ROW_GAP);
      });
    });

    const dispatch = groups[layers[0]].map((n) =>
      `<path d="M${W / 2} ${topY + MASTER_H} C${W / 2} ${topY + MASTER_H + 38},${n._x + NW / 2} ${n._y - 38},${n._x + NW / 2} ${n._y}"
         fill="none" stroke="${cv("--cvs-edge-gold","#fbbf24")}" stroke-width="1.7" stroke-dasharray="6 4" marker-end="url(#tfArrowGold)"/>`).join("");

    const conn = edges.map((e) => {
      const a = byId[e.from], b = byId[e.to];
      if (!a || !b) return "";
      const x1 = a._x + NW / 2, y1 = a._y + NH;
      const x2 = b._x + NW / 2, y2 = b._y;
      const mid = (y1 + y2) / 2;
      return `<path d="M${x1} ${y1} C${x1} ${mid},${x2} ${mid},${x2} ${y2}" fill="none"
        stroke="${cv("--cvs-edge","#38bdf8")}" stroke-width="1.7" marker-end="url(#tfArrowBlue)" opacity="0.85"/>`;
    }).join("");

    const masterBox = `
      <g>
        <rect x="${mx}" y="${topY}" width="248" height="${MASTER_H}" rx="15"
          fill="${cv("--cvs-root-bg","#2a1f08")}" stroke="${cv("--cvs-root-line","#fbbf24")}" stroke-width="1.4"/>
        <circle cx="${mx + 26}" cy="${topY + MASTER_H / 2}" r="14" fill="${cv("--cvs-root-line","#fbbf24")}" opacity="0.18"/>
        <text x="${mx + 26}" y="${topY + MASTER_H / 2}" text-anchor="middle" font-size="16"
          fill="${cv("--cvs-root-line","#fbbf24")}" dominant-baseline="central">★</text>
        <text x="${mx + 50}" y="${topY + 23}" font-size="13" font-weight="600"
          fill="${cv("--cvs-root-title","#fde68a")}" dominant-baseline="central">主 Agent · 规划与分派</text>
        <text x="${mx + 50}" y="${topY + 41}" font-size="11" fill="${cv("--cvs-root-line","#fbbf24")}" opacity="0.85"
          dominant-baseline="central">${esc(String(masterName()).slice(0, 20))}</text>
      </g>`;

    const boxes = nodes.map((n) => `
      <g>
        <rect x="${n._x}" y="${n._y}" width="${NW}" height="${NH}" rx="12"
          fill="${fill(n.status)}" stroke="${glow(n.status)}" stroke-width="1.1"/>
        <circle cx="${n._x + 17}" cy="${n._y + 19}" r="4.5" fill="${glow(n.status)}"/>
        <text x="${n._x + 28}" y="${n._y + 19}" font-size="12" font-weight="500"
          fill="${txt(n.status)}" dominant-baseline="central">${esc(String(n.title || "").slice(0, 12))}</text>
        <line x1="${n._x + 12}" y1="${n._y + 33}" x2="${n._x + NW - 12}" y2="${n._y + 33}"
          stroke="${glow(n.status)}" stroke-width="0.6" opacity="0.3"/>
        <text x="${n._x + 13}" y="${n._y + 50}" font-size="10.5"
          fill="${txt(n.status)}" opacity="0.9" dominant-baseline="central">${esc(String(n.agent || "未指派").slice(0, 16))}</text>
        <text x="${n._x + NW - 13}" y="${n._y + 50}" text-anchor="end" font-size="10"
          fill="${glow(n.status)}" dominant-baseline="central">${esc(n.status || "-")}</text>
      </g>`).join("");

    const layerLabels = bands.map(({ L, rows, top }) => {
      // 多行时标签对准整块的中心，不再固定在第一行
      const cy = top + (rows * NH + (rows - 1) * ROW_GAP) / 2;
      return `<text x="12" y="${cy}" font-size="11" fill="${cv("--cvs-label","#64748b")}"
        dominant-baseline="central">L${L + 1}</text>`;
    }).join("");

    const done = nodes.filter((n) => n.status === "Completed").length;
    const failed = nodes.filter((n) => n.status === "Failed" || n.status === "Cancelled").length;

    return {
      W, H,
      signature: nodes.map((n) => n.id + n.status).join("|") + "#" + edges.length,
      stats: `<span>${nodes.length} 个任务 · ${edges.length} 条依赖 · 完成 ${done} · 失败 ${failed}</span>`,
      svg: `<svg viewBox="0 0 ${W} ${H}" width="${W}" role="img" style="display:block">
        <title>项目任务流程图</title>
        <desc>主 Agent 分派任务，任务按层级排布，箭头表示上下游依赖</desc>
        <defs>
          <marker id="tfArrowBlue" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
            markerHeight="6" orient="auto-start-reverse"><path d="M2 1L8 5L2 9" fill="none"
            stroke="${cv("--cvs-edge","#38bdf8")}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></marker>
          <marker id="tfArrowGold" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
            markerHeight="6" orient="auto-start-reverse"><path d="M2 1L8 5L2 9" fill="none"
            stroke="${cv("--cvs-edge-gold","#fbbf24")}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></marker>
        </defs>
        ${layerLabels}${dispatch}${conn}${masterBox}${boxes}
      </svg>`,
    };
  }

  function shell(inner) {
    return `
      <div class="card" style="margin-bottom:12px">
        <div class="card-body" style="display:flex;gap:18px;align-items:center;flex-wrap:wrap">
          <b style="font-size:14px">任务流程图</b>
          <span class="muted" style="font-size:12px" id="tfStats">${inner.stats}</span>
          <div class="spacer"></div>
          <span class="muted" style="display:flex;align-items:center;gap:12px;font-size:11px">
            <span><i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${cv("--cvs-low-line","#34d399")};margin-right:4px"></i>完成</span>
            <span><i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${cv("--cvs-vuln-line","#fb7185")};margin-right:4px"></i>失败</span>
            <span><i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${cv("--cvs-node-line","#60a5fa")};margin-right:4px"></i>进行中</span>
            <span style="color:${cv("--cvs-edge-gold","#fbbf24")}">┄ 分派</span>
            <span style="color:${cv("--cvs-edge","#38bdf8")}">— 依赖</span>
          </span>
          <span class="ag-zoombar">
            <button class="btn small" id="tfZoomOut" title="缩小">−</button>
            <span class="ag-pct" id="tfZoomPct">100%</span>
            <button class="btn small" id="tfZoomIn" title="放大">+</button>
            <button class="btn small" id="tfZoomFit" title="缩到整张图一眼可见">整图</button>
          </span>
        </div>
      </div>
      <div class="tech-flow" id="tfCanvas">
        ${inner.svg}
      </div>`;
  }

  /* ---------------- 缩放 ---------------- */
  // 图太宽（22 个任务时 viewBox 可到 1300+，画布约 1180）时，
  // 只靠滚动看不清全貌。这里给三档：可读 / 整图 / 手动。
  const ZOOM = { mode: "fit", scale: 1, W: 0, H: 0 };
  const STEPS = [0.62, 0.75, 0.9, 1, 1.15, 1.3, 1.5, 1.75, 2];
  const MIN_READ = 0.62;   // 12px 字 × 0.62 ≈ 7.4px，再加一点就是硬下限

  function applyZoom() {
    const svg = document.querySelector("#tfCanvas svg");
    const canvas = document.getElementById("tfCanvas");
    if (!svg || !canvas || !ZOOM.W) return;
    const avail = Math.max(240, canvas.clientWidth - 2);
    const rawFit = avail / ZOOM.W;
    const readable = Math.max(MIN_READ, Math.min(1, rawFit));
    const scale = ZOOM.mode === "fit" ? readable
      : ZOOM.mode === "all" ? Math.max(0.1, Math.min(1, rawFit))
        : Math.max(MIN_READ, Math.min(2, ZOOM.scale));
    ZOOM.scale = scale;
    svg.setAttribute("width", Math.round(ZOOM.W * scale));
    svg.setAttribute("height", Math.round(ZOOM.H * scale));
    const pct = document.getElementById("tfZoomPct");
    if (pct) {
      pct.textContent = Math.round(scale * 100) + "%";
      pct.title = ZOOM.mode === "fit"
        ? `可读优先：横向滚动看全图（整宽 ${ZOOM.W}px）`
        : ZOOM.mode === "all" ? "整图可见（字会很小，点 + 放大）" : "当前缩放";
    }
  }

  function stepZoom(dir) {
    const cur = ZOOM.scale;
    const next = dir > 0
      ? (STEPS.find((v) => v > cur + 0.001) || 2)
      : ([...STEPS].reverse().find((v) => v < cur - 0.001) || MIN_READ);
    ZOOM.mode = "manual";
    ZOOM.scale = next;
    applyZoom();
  }

  function bindZoom() {
    const zin = document.getElementById("tfZoomIn");
    if (zin) zin.onclick = () => stepZoom(1);
    const zout = document.getElementById("tfZoomOut");
    if (zout) zout.onclick = () => stepZoom(-1);
    const zfit = document.getElementById("tfZoomFit");
    if (zfit) {
      zfit.onclick = () => {
        ZOOM.mode = ZOOM.mode === "all" ? "fit" : "all";
        applyZoom();
      };
    }
    const canvas = document.getElementById("tfCanvas");
    if (canvas && !canvas.dataset.zoomBound) {
      canvas.dataset.zoomBound = "1";
      canvas.addEventListener("wheel", (ev) => {
        if (!ev.ctrlKey) return;      // 不按 Ctrl 时保留画布滚动
        ev.preventDefault();
        stepZoom(ev.deltaY < 0 ? 1 : -1);
      }, { passive: false });
    }
  }

  function render() {
    const view = document.getElementById("view");
    if (!view) return;
    const data = buildSvg();
    if (!data) {
      view.innerHTML = `<div class="card"><div class="empty">当前项目还没有任务流程图。先建一个项目或回到项目流程。</div></div>`;
      return;
    }
    lastSignature = data.signature;
    ZOOM.W = data.W;
    ZOOM.H = data.H;
    view.innerHTML = shell(data);
    bindZoom();
    applyZoom();
  }

  function tick() {
    const data = buildSvg();
    if (!data) return;
    if (data.signature === lastSignature) return;  // 无变化不动 DOM，避免闪烁
    lastSignature = data.signature;
    const stats = document.getElementById("tfStats");
    const canvas = document.getElementById("tfCanvas");
    if (stats) stats.innerHTML = data.stats;
    if (canvas) {
      canvas.innerHTML = data.svg;
      ZOOM.W = data.W;
      ZOOM.H = data.H;
      applyZoom();     // 新 SVG 的 width 是原始的，必须重新套用缩放
    }
  }

  function renderSafe() {
    try {
      render();
    } catch (e) {
      const view = document.getElementById("view");
      if (view) view.innerHTML = `<div class="card"><div class="empty">任务流程图渲染失败：${esc((e && e.message) || String(e))}</div></div>`;
    }
  }

  window.TaskFlow = { render: renderSafe, tick, reload: () => renderSafe() };
})();
