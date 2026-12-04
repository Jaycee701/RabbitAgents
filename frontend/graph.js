/* 攻击流程图（实时）
   ============================================================================
   要解决的事
   ----------
   看板上「资产 7 个 / 发现 28 条」是两个数字，看不出**它们之间是什么关系**。
   攻击流程要回答的是：从哪个目标进来、经过哪台机器、落在哪个接口、
   测出了什么。所以这张图不是统计图，是**路径图**。

   为什么固定分层而不是力导向
   --------------------------
   力导向每帧重排，实时刷新时节点会跳 —— 看的人刚锁定一个节点就丢了。
   这里按 `目标 → 主机 → 服务 → 接口 → 发现` 固定五层，层内按父节点重心
   排序：新增一个节点只影响它附近，其余位置稳定。

   为什么节点元素要复用而不是重建
   ------------------------------
   整块 innerHTML 重建 = 所有节点回到「没有坐标」的状态，CSS transition
   没有起点，图会瞬移。所以 paint() 做的是 diff：同一个 id 只更新
   transform 与 class，新节点才创建元素（带一个入场动画）。
   ========================================================================= */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";

  const KIND_LABEL = {
    root_domain: "根域", subdomain: "子域", ip: "IP 地址",
    service: "服务", app: "应用", endpoint: "接口", other: "其它",
  };
  const STATE_LABEL = {
    vulnerable: "已确认漏洞", suspected: "待核实", tested: "已测无发现", discovered: "未测",
  };
  const SEV_LABEL = { critical: "严重", high: "高危", medium: "中危", low: "低危", info: "信息" };

  // 节点尺寸按类型固定：同类节点高度一致，层内才好对齐
  // 接口节点的 label 是完整 URL，200px 只能显示到 `/2.php、/…`。
  // 加到 232px 能多容纳 3~4 个字符，配合 PER_ROW=5 让整行不超宽。
  const NODE_W = { asset: 232, finding: 248 };
  // 节点加高到与任务流程图同款（圆点 + 标题 + 分隔线 + 底部两行）
  const NODE_H = { asset: 66, finding: 70 };
  const GAP_Y = 14;    // 同层上下两行节点的间距
  const COL_GAP = 22;  // 同层左右两个节点的间距
  // 纵向布局的层间距：光隔开还不够，得给「层标签 + 连线」留出视觉呼吸区。
  // 太小连线糊成一片，太大整图散架；56 是 66px 节点高的 0.85 倍，节奏最稳。
  const LAYER_GAP = 56;
  // 左侧要留足「层标签(右对齐) + 竖线侧标」的空间：标签约 48px + 竖线 8px + 间距。
  // 右侧留同样的宽度，节点区才真正落在画布中轴上 —— 左右不等宽会让整棵树偏右。
  const PAD = 76;
  const PAD_RIGHT = 76;
  const HEAD_H = 30;   // 层标题条高度：层标签写在这条带子里
  const MAX_ROWS = 12; // 单层单列最多多少个，超过就分列
  // 0.45 时 13.5px 的标题只剩 6px，密密麻麻像蚂蚁 —— 实测 124 个节点时
  // 整张图根本读不了。0.78 是「13.5px 字仍剩 10px 以上」的下限，
  // 再小就宁可让它横向滚动，配合缩放条手动看细节。
  // fit 自动缩放的**可读下限**：再小字就成了蚂蚁，所以自动档停在 0.78。
  // 但用户手动点「−」是他自己的选择，允许缩到更小看全貌 —— 两者分开。
  const MIN_SCALE = 0.78;
  const MIN_MANUAL = 0.35;

  const S = {
    pid: "",
    data: null,
    sig: "",
    box: null,          // { pos, width, height, heads }
    nodeEls: new Map(),
    edgeEls: new Map(),
    sel: "",
    lastPid: "",
    loading: false,
    timer: null,
    lastAt: 0,
    zoom: "fit",        // fit | 1
    scale: 1,
    headSig: "",
    // 发现层默认折叠：124 节点里 92 个是发现，全铺开就成蛛网，一眼看不清。
    // 折叠后图上只剩 32 个资产节点，发现聚合成角标；想看全部再展开。
    showFindings: false,
    badges: new Map(),
    // 搜索/路径聚焦：命中的那一支（根→目标）的节点与边 id 集合。
    // 非空时其它元素淡出，只让这条攻击路径发亮。
    pathNodes: new Set(),
    pathEdges: new Set(),
    focusId: "",
    // 聚焦会自动降档缩放，取消时还原到聚焦前的比例
    prevZoom: null,
    escBound: false,
    // 单节点就地展开：记录哪些资产被点开，它的下游（含发现）会长在图上。
    // 与全局 showFindings 不同 —— 这里只展开用户点的那一支，其余仍折叠，
    // 所以既保持「一眼全看」，又能逐级钻取。
    expanded: new Set(),
  };

  const esc = (s) => String(s == null ? "" : s).replace(
    /[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const CJK = /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef\u3000-\u303f]/;
  /* 按像素裁字，不按字数。
     中文标题 25 个字能有 300px，英文 25 个字符才 165px ——
     统一按 slice(0,25) 裁，前者溢出卡片、后者白白截断。 */
  function clipPx(s, maxPx, fontPx) {
    let w = 0;
    let out = "";
    for (const ch of String(s == null ? "" : s)) {
      const cw = CJK.test(ch) ? fontPx : fontPx * 0.55;
      if (w + cw > maxPx) return out + "…";
      w += cw;
      out += ch;
    }
    return out;
  }

  function el(tag, attrs) {
    const n = document.createElementNS(NS, tag);
    if (attrs) for (const k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }

  function svg(tag, cls, attrs) {
    const n = el(tag, attrs || {});
    if (cls) n.setAttribute("class", cls);
    return n;
  }

  /* ---------------- 外壳 ---------------- */

  function shell() {
    return `<div class="ag-page">
      <div class="card ag-head">
        <div class="ag-summary" id="agSummary"><span class="muted">正在读取攻击面…</span></div>
        <label class="ag-search" title="搜接口 URL / 漏洞名，回车定位并高亮到根域的完整路径">
          <input id="agSearchInput" type="search" placeholder="搜接口 / 漏洞，回车定位…"
            aria-label="搜索资产或发现" autocomplete="off" />
          <button type="button" id="agSearchClear" title="清除聚焦" aria-label="清除聚焦">×</button>
        </label>
        <div class="spacer"></div>
        <div class="ag-legend">
          <span class="ag-key"><i class="ag-dot vuln"></i>已确认漏洞</span>
          <span class="ag-key"><i class="ag-dot susp"></i>待核实</span>
          <span class="ag-key"><i class="ag-dot tested"></i>已测</span>
          <span class="ag-key"><i class="ag-dot disc"></i>未测</span>
          <span class="ag-key"><i class="ag-dot fake"></i>推断节点</span>
        </div>
        <button class="btn small" id="agToggleFindings"
          title="默认把发现折叠进资产角标；展开后每个发现是独立节点（会更密）">
          发现层：${S.showFindings ? "展开" : "折叠"}
        </button>
        <span class="ag-zoombar">
          <button class="btn small" id="agZoomOut" title="缩小">−</button>
          <span class="ag-pct" id="agZoomPct">100%</span>
          <button class="btn small" id="agZoomIn" title="放大">+</button>
          <button class="btn small" id="agZoomFit" title="缩到整张图一眼可见（字会变小）">整图</button>
        </span>
        <button class="btn small" id="agReload">刷新</button>
      </div>
      <div class="ag-body">
        <div class="ag-canvas" id="agCanvas">
          <div class="empty" id="agEmpty">正在读取攻击面…</div>
          <svg id="agSvg" xmlns="${NS}" hidden>
            <defs>
              <marker id="agArrowBlue" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
                markerHeight="6" orient="auto-start-reverse"><path class="ag-arrow-blue" d="M2 1L8 5L2 9" fill="none"
                stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></marker>
              <marker id="agArrowGold" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
                markerHeight="6" orient="auto-start-reverse"><path class="ag-arrow-gold" d="M2 1L8 5L2 9" fill="none"
                stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></marker>
            </defs>
          </svg>
          <!-- 节点详情浮卡：绝对定位在被点节点旁，点外面关闭。
               不再用 flex 侧栏 —— 那会把画布挤窄，导致展开的节点缩放重叠。 -->
          <aside class="card ag-side ag-popover" id="agSide" hidden></aside>
        </div>
      </div>
    </div>`;
  }

  /* ---------------- 布局 ---------------- */

  function layout(data) {
    let nodes = (data && data.nodes) || [];
    let edges = (data && data.edges) || [];

    // 发现层折叠：把每条发现按其父资产聚合成角标，然后从图里移除发现节点。
    // 结果：124 节点 → 32 资产节点，一眼看全；发现数/严重度仍挂在资产上，
    // 点节点在侧栏列出明细。展开模式下恢复原样，功能不丢。
    S.badges = new Map();
    if (!S.showFindings) {
      const all = nodes;
      const findings = all.filter((n) => n.type === "finding");
      // 发现 → 父资产：取指向它的那条边的另一端
      const badge = new Map(); // assetId -> { total, critical, high, medium, low, info }
      const parentOfFinding = new Map();
      for (const e of edges) {
        const from = e.from || e.src, to = e.to || e.dst;
        const f = findings.find((n) => n.id === to);
        const a = all.find((n) => n.id === from && n.type === "asset");
        if (f && a) parentOfFinding.set(f.id, a.id);
      }
      for (const f of findings) {
        const aid = parentOfFinding.get(f.id);
        if (!aid) continue;
        const b = badge.get(aid) || { total: 0, critical: 0, high: 0, medium: 0, low: 0, info: 0 };
        b.total += 1;
        const sev = f.severity || "info";
        if (sev in b) b[sev] += 1;
        badge.set(aid, b);
      }
      // 角标存到 S.badges：paint() 用原始 S.data.nodes 画节点（靠 board.pos 过滤），
      // 这里把角标按 id 传过去，不污染原始数据（展开/折叠能来回切）。
      S.badges = badge;

      // 单节点就地展开：用户点开的资产，把它挂的发现节点也放回图里，
      // 让「漏洞」真的长在图上，而不是只列在侧栏。其余资产仍折叠成角标。
      const showFindingIds = new Set();
      if (S.expanded.size) {
        for (const f of findings) {
          if (S.expanded.has(parentOfFinding.get(f.id))) showFindingIds.add(f.id);
        }
      }
      nodes = all.filter((n) => n.type === "asset" || showFindingIds.has(n.id));
      const ids = new Set(nodes.map((n) => n.id));
      edges = edges.filter((e) => ids.has(e.from || e.src) && ids.has(e.to || e.dst));
    }

    const byLayer = new Map();
    nodes.forEach((n) => {
      const L = Number(n.layer) || 0;
      if (!byLayer.has(L)) byLayer.set(L, []);
      byLayer.get(L).push(n);
    });

    const parentOf = new Map();
    edges.forEach((e) => {
      if (!parentOf.has(e.to)) parentOf.set(e.to, []);
      parentOf.get(e.to).push(e.from);
    });

    const pos = new Map();
    // 纵向布局：层往下推进，层内按父节点的横向重心排序（子节点尽量对齐父节点）
    const anchorX = (id) => {
      const p = (parentOf.get(id) || []).map((pid) => pos.get(pid)).filter(Boolean);
      if (!p.length) return Number.MAX_SAFE_INTEGER; // 无父节点：排在本层末尾
      return p.reduce((a, b) => a + b.x + b.w / 2, 0) / p.length;
    };

    // 每行几个：节点加宽到 232 后，6 列要 1500px（超画布）；5 列约 1270px，
    // 配 89% 缩放在 1252 画布上刚好铺满不横向滚动。
    const PER_ROW = 5;
    const heads = [];
    const LAYER_NAME = (data && data.layers) || ["目标", "主机", "服务", "接口", "发现"];
    const layers = [...byLayer.keys()].sort((a, b) => a - b);

    // 第一遍：定出「全局最宽行」。居中要以它为基准 ——
    // 单节点层（目标/主机）若按自己一格的宽度算偏移等于 0，就会贴在左边。
    let widest = 0;
    const layerW = new Map();
    for (const L of layers) {
      const list = byLayer.get(L);
      const w = NODE_W[list[0].type] || NODE_W.asset;
      const perRow = Math.max(1, Math.min(PER_ROW, list.length));
      layerW.set(L, w);
      widest = Math.max(widest, perRow * (w + COL_GAP) - COL_GAP);
    }

    // 第二遍：排版。每层每行都以 widest 居中，视觉上成一条居中的树。
    let cursorY = PAD + HEAD_H;
    for (const L of layers) {
      const list = byLayer.get(L).slice().sort((a, b) => {
        const d = anchorX(a.id) - anchorX(b.id);
        if (d !== 0) return d;
        return String(a.label || "").localeCompare(String(b.label || ""), "zh");
      });
      const sample = list[0];
      const w = layerW.get(L) || NODE_W[sample.type] || NODE_W.asset;
      const h = NODE_H[sample.type] || NODE_H.asset;
      const perRow = Math.max(1, Math.min(PER_ROW, list.length));
      const rows = Math.ceil(list.length / perRow);

      list.forEach((n, i) => {
        const r = Math.floor(i / perRow);
        const c = i % perRow;
        const inRow = Math.min(perRow, list.length - r * perRow);
        const thisRowW = inRow * (w + COL_GAP) - COL_GAP;
        // 以全局最宽行为基准居中：单节点层落在中轴，多节点层也居中
        const rowOffset = (widest - thisRowW) / 2;
        pos.set(n.id, {
          x: PAD + rowOffset + c * (w + COL_GAP),
          y: cursorY + r * (h + GAP_Y),
          w, h,
        });
      });

      const bandH = rows * (h + GAP_Y) - GAP_Y;
      heads.push({
        layer: L,
        label: LAYER_NAME[L] || `L${L}`,
        y: cursorY,
        bandH,
        count: list.length,
      });
      cursorY += bandH + LAYER_GAP;
    }

    return {
      pos,
      heads,
      width: Math.max(320, widest + PAD + PAD_RIGHT),
      height: Math.max(180, cursorY - LAYER_GAP + PAD),
    };
  }

  /* ---------------- 绘制（diff，不重建） ---------------- */

  function edgePath(a, b) {
    // 纵向布局：从父节点底边中点 → 子节点顶边中点，贝塞尔竖直过渡
    const x1 = a.x + a.w / 2, y1 = a.y + a.h;
    const x2 = b.x + b.w / 2, y2 = b.y;
    // 一个父发散几十条时全从底边中点出发会成一坨；起点按目标横向错开，
    // 夹在节点宽度内，线就扇形展开。
    const spread = Math.max(-a.w / 2 + 8, Math.min(a.w / 2 - 8, (x2 - x1) * 0.18));
    const sx = x1 + spread;
    const dy = Math.max(28, Math.abs(y2 - y1) * 0.5);
    return `M ${sx} ${y1} C ${sx} ${y1 + dy}, ${x2} ${y2 - dy}, ${x2} ${y2}`;
  }

  function nodeEl(n) {
    // 与任务流程图 #/flow 同款卡片结构：
    // 圆角卡 + 左上状态圆点 + 标题 + 水平分隔线 + 底部两行（子信息 / 状态）。
    const g = svg("g", `ag-node ag-${n.type}`);
    g.dataset.id = n.id;
    const rect = svg("rect", "ag-box", { rx: 12, ry: 12 });
    const dot = svg("circle", "ag-dot", { r: 4.5 });
    const title = svg("text", "ag-title");
    const line = svg("line", "ag-divider");
    const sub = svg("text", "ag-sub");
    const sub2 = svg("text", "ag-sub2");
    const caret = svg("text", "ag-caret");
    g.append(rect, dot, title, line, sub, sub2, caret);
    return g;
  }

  function paintNode(g, n, p) {
    const st = n.type === "finding"
      ? (n.severity === "critical" || n.severity === "high" ? "vuln"
        : n.severity === "medium" ? "susp"
          : n.severity === "low" ? "low" : "info")
      : (n.state || "discovered");
    g.setAttribute("class", `ag-node ag-${n.type} st-${st}${n.synthetic ? " syn" : ""}`
      + (S.sel === n.id ? " sel" : "")
      + (n.expanded ? " is-expanded" : "")
      + (n.badge && n.badge.total ? " has-finds" : "")
      + (n.type === "asset" && Number(n.layer) === 0 ? " is-root" : ""));
    g.setAttribute("transform", `translate(${p.x},${p.y})`);

    const box = g.querySelector(".ag-box");
    box.setAttribute("width", p.w);
    box.setAttribute("height", p.h);

    // 任务流程图同款：圆点在左上，标题在它右侧，分隔线下分两行
    const dot = g.querySelector(".ag-dot");
    dot.setAttribute("cx", 17);
    dot.setAttribute("cy", 19);

    const line = g.querySelector(".ag-divider");
    line.setAttribute("x1", 12);
    line.setAttribute("x2", p.w - 12);
    line.setAttribute("y1", 33);
    line.setAttribute("y2", 33);

    const title = g.querySelector(".ag-title");
    title.setAttribute("x", 29);          // 让开左侧圆点
    title.setAttribute("y", 19);
    title.setAttribute("dominant-baseline", "central");
    const full = String(n.label || n.value || "");
    title.textContent = clipPx(full, p.w - 26, 13.5);

    const sub = g.querySelector(".ag-sub");     // 左下：类型 / 严重度
    sub.setAttribute("x", 13);
    sub.setAttribute("y", p.h - 11);
    sub.setAttribute("dominant-baseline", "central");
    const subText = n.type === "finding"
      ? SEV_LABEL[n.severity] || n.severity || "信息"
      : `${KIND_LABEL[n.kind] || n.kind || "资产"}${n.synthetic ? " · 推断" : ""}`;
    sub.textContent = clipPx(subText, p.w - 26, 11.5);

    const sub2 = g.querySelector(".ag-sub2");   // 右下：状态 / 发现数
    sub2.setAttribute("x", p.w - 13);
    sub2.setAttribute("y", p.h - 11);
    sub2.setAttribute("text-anchor", "end");
    sub2.setAttribute("dominant-baseline", "central");
    const statusText = n.type === "finding"
      ? (n.confidence === "confirmed" ? "已确认" : "待核实")
      : (n.badge ? badgeText(n.badge) : (STATE_LABEL[n.state] || n.state || ""));
    sub2.textContent = clipPx(statusText, p.w * 0.55, 10.5);

    // 展开指示：有发现的节点右侧显示 ▸（收起）/▾（展开），提示可点开钻取
    const caret = g.querySelector(".ag-caret");
    if (caret) {
      const canExpand = n.type === "asset" && n.badge && n.badge.total && !S.showFindings;
      caret.setAttribute("x", p.w - 14);
      caret.setAttribute("y", p.h / 2 + 4);
      caret.setAttribute("text-anchor", "middle");
      caret.textContent = canExpand ? (n.expanded ? "▾" : "▸") : "";
    }

    // 严重度角标：右上一个小方块，显示最高严重度 + 发现总数。
    // 只画在折叠模式下的资产节点上，展开模式发现自己是节点就不画。
    let mark = g.querySelector(".ag-badge");
    if (n.badge && n.badge.total) {
      if (!mark) {
        mark = svg("g", "ag-badge");
        const bg = svg("rect", "ag-badge-bg", { rx: 7, ry: 7, width: 26, height: 16 });
        const tx = svg("text", "ag-badge-tx");
        mark.append(bg, tx);
        g.append(mark);
      }
      mark.setAttribute("transform", `translate(${p.w - 32},6)`);
      const top = n.badge.critical ? "critical" : n.badge.high ? "high"
        : n.badge.medium ? "medium" : n.badge.low ? "low" : "info";
      mark.setAttribute("class", `ag-badge sev-${top}`);
      const tx = mark.querySelector(".ag-badge-tx");
      tx.setAttribute("x", 13);
      tx.setAttribute("y", 11.5);
      tx.setAttribute("text-anchor", "middle");
      tx.textContent = String(n.badge.total);
    } else if (mark) {
      mark.remove();
    }
  }

  function badgeText(b) {
    const parts = [];
    if (b.critical) parts.push(`严${b.critical}`);
    if (b.high) parts.push(`高${b.high}`);
    if (b.medium) parts.push(`中${b.medium}`);
    return parts.length ? parts.join("/") : `${b.total} 发现`;
  }

  /* 缩放到画布宽度。
     为什么默认「适应」而不是 1:1：三列发现叠起来 1500px 宽，1080 的屏上
     右边那列直接被裁掉 —— 看的人会以为图不全。按宽度等比缩，宁可字小一点，
     先保证整张图看得见；要读细节就点节点看右侧面板，或切到 1:1。 */
  // 手动缩放的档位：从「刚好可读」到「看清细节」，跳档比无级滚动好按
  // 手动档位：从「一眼看全貌」到「看清细节」。比以前多了 35%~65% 这几档，
  // 节点多的时候能主动缩得更小，不用被迫横竖滚动。
  const SCALE_STEPS = [0.35, 0.45, 0.55, 0.65, 0.78, 0.9, 1, 1.15, 1.3, 1.5, 1.75, 2];
  const MAX_SCALE = 2;

  function applyScale(root, board) {
    const canvas = document.getElementById("agCanvas");
    const availW = canvas ? Math.max(240, canvas.clientWidth - 2) : board.width;
    // 三种模式：
    //   fit  可读优先：最多缩到 MIN_SCALE，字保住但图可能横向滚动
    //   all  整图优先：允许缩到任意小，只为一眼看全（字会很小，是用户主动要的）
    //   <数字> 手动档位
    const availH = canvas ? Math.max(240, canvas.clientHeight - 2) : board.height;
    const rawW = availW / board.width;
    // 纵向布局下图可能很高：fit/all 同时看宽高，取更小者，避免底部整层要滚动才看到
    const rawFit = Math.min(rawW, availH / board.height);
    const fitScale = Math.max(MIN_SCALE, Math.min(1, rawFit));
    const manual = Number(S.zoom);
    const scale = S.zoom === "fit"
      ? fitScale
      : S.zoom === "all"
        ? Math.max(0.1, Math.min(1, rawFit))
        : Math.max(MIN_MANUAL, Math.min(MAX_SCALE, manual || 1));
    S.scale = scale;
    root.setAttribute("viewBox", `0 0 ${board.width} ${board.height}`);
    root.setAttribute("width", Math.round(board.width * scale));
    root.setAttribute("height", Math.round(board.height * scale));
    const pct = document.getElementById("agZoomPct");
    if (pct) {
      // 适应模式下额外标注，免得用户以为「78%」是自己调歪了
      pct.textContent = Math.round(scale * 100) + "%";
      pct.title = S.zoom === "fit"
        ? `可读优先：自动停在 ${Math.round(MIN_SCALE * 100)}% 下限；点「−」可再缩小看全貌`
        : S.zoom === "all"
          ? "整图可见（字会很小，点 + 放大）"
          : "当前缩放（可缩到 35%）";
    }
  }

  /** 按档位放大/缩小。dir>0 放大，dir<0 缩小。 */
  function stepZoom(dir) {
    const cur = S.scale;
    let next;
    if (dir > 0) {
      next = SCALE_STEPS.find((v) => v > cur + 0.001) || MAX_SCALE;
    } else {
      next = [...SCALE_STEPS].reverse().find((v) => v < cur - 0.001) || MIN_MANUAL;
    }
    S.zoom = next;
    rescale();
  }

  /* 层标题：目标 1 / 主机 2 / 接口 5 / 发现 28。
     没有这一行，「服务」层因为库里没数据被整列跳过时，看图的人
     只会觉得图缺了一环，不知道是没数据还是没画。 */
  function paintHeads(root, board) {
    const sig = (board.heads || []).map((h) => `${h.label}:${h.y}:${h.count}`).join("|")
      + `#${board.width}`;
    if (sig === S.headSig) return;
    S.headSig = sig;
    const old = root.querySelector(".ag-heads");
    if (old) old.remove();
    const g = svg("g", "ag-heads");
    // 纵向布局：每层带左侧一条短竖线 + 层名，像甘特图的泳道标；
    // 层与层之间用一条淡虚线分隔，比纯文字更成组。
    (board.heads || []).forEach((h, i) => {
      // 层名对齐该层第一行节点顶部（而不是层带正中间）——
      // 多行层居中会让标签漂在中间，看不出它标的是「层起点」。
      const cy = h.y + 18;
      if (i > 0) {
        const y = h.y - LAYER_GAP / 2;
        g.append(svg("line", "ag-lh-div", {
          x1: PAD - 6, y1: y, x2: board.width - PAD + 6, y2: y,
        }));
      }
      // 侧标：竖线贴着节点区左缘，层名在竖线左侧右对齐（否则文字会压到节点上）
      g.append(svg("line", "ag-lh-rail", {
        x1: PAD - 12, y1: h.y, x2: PAD - 12, y2: h.y + (h.bandH || 60),
      }));
      const t = svg("text", "ag-lh", { x: PAD - 20, y: cy });
      t.setAttribute("dominant-baseline", "central");
      t.setAttribute("text-anchor", "end");
      t.textContent = `${h.label} ${h.count}`;
      g.append(t);
    });
    root.insertBefore(g, root.firstChild);
  }

  function paint() {
    const data = S.data;
    const board = S.box || (S.box = { pos: new Map(), width: 320, height: 180, heads: [] });
    const root = document.getElementById("agSvg");
    if (!root || !data) return;

    const empty = document.getElementById("agEmpty");
    const hasGraph = (data.nodes || []).length > 0;

    // 原来那条「已画好」的分组
    let gEdges = root.querySelector(".ag-edges");
    let gNodes = root.querySelector(".ag-nodes");
    if (!gEdges) { gEdges = svg("g", "ag-edges"); root.append(gEdges); }
    if (!gNodes) { gNodes = svg("g", "ag-nodes"); root.append(gNodes); }

    if (!hasGraph) {
      // SVGElement 没有 HTMLElement 的 hidden 属性：赋值 svg.hidden=false
      // 只是加了个 JS 字段，删不掉 HTML 的 hidden 特性，图会一直 display:none。
      root.setAttribute("hidden", "");
      if (empty) empty.hidden = false;
      return;
    }
    root.removeAttribute("hidden");
    if (empty) empty.hidden = true;

    applyScale(root, board);
    paintHeads(root, board);

    // ---- 节点：同 id 只更新，不重建 ----
    const alive = new Set();
    (data.nodes || []).forEach((n) => {
      const p = board.pos.get(n.id);
      if (!p) return;
      alive.add(n.id);
      let g = S.nodeEls.get(n.id);
      if (!g) {
        g = nodeEl(n);
        g.classList.add("ag-enter");
        S.nodeEls.set(n.id, g);
        gNodes.append(g);
        // 入场：下一帧去掉 class，transition 让它淡入
        requestAnimationFrame(() => g.classList.remove("ag-enter"));
      }
      // 折叠模式下把该资产的发现角标 + 展开态附上（layout 里算好的）
      const decorated = (S.badges.has(n.id) || S.expanded.has(n.id))
        ? { ...n, badge: S.badges.get(n.id), expanded: S.expanded.has(n.id) }
        : n;
      paintNode(g, decorated, p);
      // 路径聚焦：路径上的发亮，其余淡出
      if (S.focusId) {
        const on = S.pathNodes.has(n.id);
        g.classList.toggle("onpath", on);
        g.classList.toggle("dim", !on);
      } else {
        g.classList.remove("onpath", "dim");
      }
    });
    S.nodeEls.forEach((g, id) => {
      if (!alive.has(id)) { g.remove(); S.nodeEls.delete(id); }
    });

    // ---- 边 ----
    const seen = new Set();
    (data.edges || []).forEach((e) => {
      const a = board.pos.get(e.from);
      const b = board.pos.get(e.to);
      if (!a || !b) return;
      const key = `${e.from}>${e.to}`;
      seen.add(key);
      let path = S.edgeEls.get(key);
      if (!path) {
        path = svg("path", `ag-edge e-${e.kind}`);
        S.edgeEls.set(key, path);
        gEdges.append(path);
      }
      path.setAttribute("d", edgePath(a, b));
      // 折叠模式下 resolve 边（主机→接口的推断归属）有几十条，全画会成一坨帘子。
      // 换成极淡的样式，保留「这里有归属关系」的暗示但不抢视线；展开模式恢复原样。
      const fromNode = (data.nodes || []).find((n) => n.id === e.from);
      const fromRoot = fromNode && fromNode.type === "asset" && Number(fromNode.layer) === 0;
      const foldedResolve = !S.showFindings && e.kind === "resolve" && !fromRoot;
      const kindCls = fromRoot ? "e-dispatch"
        : foldedResolve ? "e-resolve-folded" : `e-${e.kind}`;
      path.setAttribute("class", `ag-edge ${kindCls}`);
      // 任务流程图同款箭头：根节点分派=金色，发现=金色，其它=蓝色；
      // 淡化的推断边不加箭头免得更密
      if (foldedResolve) path.removeAttribute("marker-end");
      else path.setAttribute("marker-end",
        (fromRoot || e.kind === "finding") ? "url(#agArrowGold)" : "url(#agArrowBlue)");
      // 路径聚焦
      if (S.focusId) {
        const on = S.pathEdges.has(key);
        path.classList.toggle("onpath", on);
        path.classList.toggle("dim", !on);
      } else {
        path.classList.remove("onpath", "dim");
      }
    });
    S.edgeEls.forEach((p, key) => {
      if (!seen.has(key)) { p.remove(); S.edgeEls.delete(key); }
    });

    // 选中节点时，把它相连的边点亮
    if (S.sel) {
      (data.edges || []).forEach((e) => {
        if (e.from !== S.sel && e.to !== S.sel) return;
        const path = S.edgeEls.get(`${e.from}>${e.to}`);
        if (path) path.classList.add("hot");
      });
    }
  }

  /* ---------------- 统计与空态 ---------------- */

  function paintSummary() {
    const box = document.getElementById("agSummary");
    if (!box || !S.data) return;
    const s = S.data.stats || {};
    const st = s.by_state || {};
    if (!(s.nodes || 0)) {
      box.innerHTML = `<span class="muted">攻击图为空</span>`;
      return;
    }
    box.innerHTML = `
      <span class="ag-num"><b>${s.nodes}</b> 节点</span>
      <span class="ag-num"><b>${s.assets}</b> 资产</span>
      <span class="ag-num"><b>${s.findings}</b> 发现</span>
      <span class="ag-num vuln"><b>${st.vulnerable || 0}</b> 已确认</span>
      <span class="ag-num susp"><b>${st.suspected || 0}</b> 待核实</span>
      <span class="ag-num"><b>${Math.round((s.coverage || 0) * 100)}%</b> 覆盖</span>
      ${s.synthetic ? `<span class="ag-num fake" title="资产库里没有这台主机，是从接口地址反推出来的"><b>${s.synthetic}</b> 推断</span>` : ""}
      ${s.truncated ? `<span class="ag-num fake">已截断</span>` : ""}
      ${(S.data.empty && S.data.empty.can_backfill)
        ? `<button class="btn small" id="agBf2" title="历史任务没做资产抽取，补一次就能把发现连成路径">补抽资产</button>` : ""}`;
    const bf = document.getElementById("agBf2");
    if (bf) bf.onclick = backfill;
  }

  function paintEmpty() {
    const box = document.getElementById("agEmpty");
    if (!box || !S.data) return;
    const e = S.data.empty;
    // 有图就不摆空态：`assets-only` 那种「有资产没发现」的提示另走统计条按钮
    if (!e || (S.data.nodes || []).length) { box.hidden = true; return; }
    box.hidden = false;
    box.innerHTML = `<div class="ag-empty">
      <div class="ag-empty-ico">${icoNode()}</div>
      <h3>${esc(e.title || "攻击图为空")}</h3>
      <p>${esc(e.hint || "")}</p>
      <div class="ag-empty-actions">
        ${e.can_backfill ? `<button class="btn primary small" id="agBackfill">从历史任务补抽资产</button>` : ""}
        <button class="btn small" id="agGoTasks">去项目看任务</button>
      </div>
    </div>`;
    const bf = document.getElementById("agBackfill");
    if (bf) bf.onclick = backfill;
    const gt = document.getElementById("agGoTasks");
    if (gt) gt.onclick = () => { location.hash = "#/tasks"; };
  }

  function icoNode() {
    return `<svg viewBox="0 0 48 48" width="40" height="40" fill="none" stroke="currentColor"
      stroke-width="1.6"><circle cx="12" cy="24" r="5"/><circle cx="36" cy="12" r="5"/>
      <circle cx="36" cy="36" r="5"/><path d="M17 22l14-8M17 26l14 8"/></svg>`;
  }

  /* ---------------- 详情面板 ---------------- */

  /* 折叠模式下，列出挂在该资产（含它的下游子节点）上的发现。
     点某条发现 → 临时切到展开态并选中它，让用户看到那个真实节点和完整路径。 */
  function sideFindings(asset) {
    const data = S.data || {};
    const all = data.nodes || [];
    const edges = data.edges || [];
    const parentOf = new Map();
    edges.forEach((e) => parentOf.set(e.to || e.dst, e.from || e.src));
    // 资产及其所有下游节点 id
    const family = new Set([asset.id]);
    let grew = true;
    while (grew) {
      grew = false;
      for (const e of edges) {
        const from = e.from || e.src, to = e.to || e.dst;
        if (family.has(from) && !family.has(to)) { family.add(to); grew = true; }
      }
    }
    const fs = all.filter((n) => n.type === "finding" && family.has(parentOf.get(n.id)));
    if (!fs.length) return "";
    const order = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };
    fs.sort((a, b) => (order[a.severity] ?? 9) - (order[b.severity] ?? 9));
    const lines = fs.map((f) => {
      const sev = f.severity || "info";
      const loc = (f.detail && f.detail.location) ? esc(f.detail.location) : "";
      return `<button type="button" class="ag-side-find sev-${sev}" data-openfind="${esc(f.id)}"
          title="在图上展开并定位这条发现">
        <span class="ag-side-sev">${esc(SEV_LABEL[sev] || sev)}</span>
        <span class="ag-side-ft">${esc(f.label || f.value || "")}</span>
        ${loc ? `<small>${loc}</small>` : ""}
      </button>`;
    }).join("");
    // 绑定延后到 innerHTML 写入之后（paintSide 里统一挂）
    return `<div class="ag-side-finds">
      <div class="ag-side-sec">该资产上的发现 · ${fs.length}</div>${lines}</div>`;
  }

  function paintSide() {
    const side = document.getElementById("agSide");
    if (!side) return;
    const n = S.sel && S.data && (S.data.nodes || []).find((x) => x.id === S.sel);
    if (!n) {
      side.hidden = true;
      side.innerHTML = "";
      return;
    }
    side.hidden = false;
    const rows = [];
    if (n.type === "finding") {
      rows.push(["严重度", SEV_LABEL[n.severity] || n.severity || ""]);
      rows.push(["置信度", n.confidence === "confirmed" ? "已确认" : (n.confidence || "待核实")]);
      if (n.value) rows.push(["目标", n.value]);
      const d = n.detail || {};
      if (d.location) rows.push(["位置", d.location]);
      if (d.cvss) rows.push(["CVSS", d.cvss]);
      if (d.repro) rows.push(["详情", d.repro]);
      // 复现步骤：从证据报文里抽出的可照做流程，默认展开（这是用户最想看的）
      if (d.reproSteps && d.reproSteps.length) {
        rows.push(["__steps__", d.reproSteps]);
      }
      if (d.task) rows.push(["来源任务", d.task]);
      // 证据报文：请求/响应原文摘要，放在折叠区里，默认收起免得撑爆浮卡
      if (d.evidence && (d.evidence.request || d.evidence.response || d.evidence.evidence_detail)) {
        const body = d.evidence.request
          ? `【请求】${d.evidence.request}` + (d.evidence.response ? `\n【响应】${d.evidence.response}` : "")
          : (d.evidence.evidence_detail || "");
        rows.push(["__evidence__", body]);
      }
    } else {
      rows.push(["类型", KIND_LABEL[n.kind] || n.kind || ""]);
      rows.push(["状态", STATE_LABEL[n.state] || n.state || ""]);
      if (n.value) rows.push(["值", n.value]);
      if (n.synthetic) rows.push(["来源", "由接口地址推断（资产库无此主机）"]);
      if (n.tested_by && n.tested_by.length) rows.push(["测过它", n.tested_by.join(" / ")]);
    }
    // 折叠模式下点资产：把这个资产（含下游）挂的发现列出来，点开看详情。
    const findHtml = (!S.showFindings && n.type === "asset") ? sideFindings(n) : "";
    side.innerHTML = `
      <div class="ag-side-head">
        <b>${esc(n.label || n.value || "")}</b>
        <button class="x-btn" id="agSideClose">×</button>
      </div>
      <div class="ag-side-body">
        ${rows.map(([k, v]) => {
          if (k === "__steps__") {
            return `<div class="ag-repro">
              <div class="ag-repro-head">复现步骤 <small>照着做即可验证</small></div>
              <ol>${v.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
            </div>`;
          }
          if (k === "__evidence__") {
            return `<details class="ag-evidence"><summary>证据报文（点开看原文）</summary><pre>${esc(v)}</pre></details>`;
          }
          return `<div class="ag-kv"><span>${esc(k)}</span><b>${esc(v)}</b></div>`;
        }).join("")}
        ${findHtml}
      </div>`;
    const btn = document.getElementById("agSideClose");
    if (btn) btn.onclick = () => select("");
    side.querySelectorAll("[data-openfind]").forEach((b) => {
      b.onclick = () => {
        // 走统一的聚焦逻辑：只展开这条发现所在的分支并高亮到根域的完整路径。
        // 以前直接 S.showFindings=true 会把全部 92 条发现铺开成蛛网，
        // 而且顶部「发现层」按钮文字不更新。
        focusOn(b.dataset.openfind);
      };
    });
    // 证据区展开/收起会改变浮卡高度 —— 必须重新定位，
    // 否则按收起态算的位置会让展开后的证据报文顶出视口底部。
    side.querySelectorAll(".ag-evidence").forEach((det) => {
      det.addEventListener("toggle", () => {
        placePopover(side, n);
        // 展开后把浮卡滚到证据区，否则内容超高时用户点开了却看不到变化
        if (det.open) det.scrollIntoView({ block: "nearest", behavior: "smooth" });
      });
    });
    // 定位：浮到被点节点旁边。用 getBoundingClientRect 拿节点的真实屏幕位置
    // （已含缩放/平移），换算成 canvas 内坐标；右/下溢出时翻到另一侧。
    placePopover(side, n);
  }

  function placePopover(side, node) {
    // 用视口坐标（fixed 定位）—— SVG 经 viewBox 缩放 + 画布可能横向滚动，
    // 相对 canvas 算坐标会把浮卡放偏；getBoundingClientRect() 给的是真实屏幕位置。
    const g = S.nodeEls.get(node.id);
    side.style.visibility = "hidden";
    side.style.left = "0px"; side.style.top = "0px";
    const w = side.offsetWidth || 320, h = side.offsetHeight || 220;
    const vw = window.innerWidth, vh = window.innerHeight;
    const gap = 14;
    if (!g) {
      side.style.left = `${Math.round(vw - w - 20)}px`;
      side.style.top = "80px"; side.style.visibility = "";
      return;
    }
    const r = g.getBoundingClientRect();
    // 优先放节点右侧；右边放不下翻到左侧；都放不下就贴视口右缘
    let x = r.right + gap;
    if (x + w > vw - 12) x = r.left - w - gap;
    if (x < 12) x = Math.max(12, vw - w - 12);
    // 垂直：与节点顶部对齐，超出底部就上移，别盖住被点的节点本身
    let y = r.top;
    if (y + h > vh - 12) y = Math.max(12, vh - h - 12);
    side.style.left = `${Math.round(x)}px`;
    side.style.top = `${Math.round(y)}px`;
    side.style.visibility = "";
  }

  function rescale() {
    const root = document.getElementById("agSvg");
    if (root && S.box && !root.hasAttribute("hidden")) applyScale(root, S.box);
  }

  /* 聚焦一个节点：把它到根域的整条链路展开并点亮，其余淡出。
     搜索命中和点节点共用这一套 —— 这是「攻击图」该讲的故事：
     从哪个根进来、经过谁、落在哪个接口、测出什么。 */
  function focusOn(id) {
    const data = S.data;
    if (!data || !id) return;
    // 仅从「无聚焦」进入时记下原比例；连续点节点/连续搜索不覆盖，
    // 否则取消时会还原到上一次聚焦的降档值而不是用户原本的比例。
    if (!S.focusId) S.prevZoom = { zoom: S.zoom, scale: S.scale };
    const nodes = data.nodes || [];
    const edges = data.edges || [];
    const byId = new Map(nodes.map((n) => [n.id, n]));
    if (!byId.has(id)) return;

    // 往回走到根，收集路径节点与边
    const pathN = new Set([id]);
    const pathE = new Set();
    let cur = id;
    const guard = new Set();
    while (!guard.has(cur)) {
      guard.add(cur);
      const parentEdge = edges.find((e) => (e.to || e.dst) === cur && (e.from || e.src) !== cur);
      if (!parentEdge) break;
      const pid = eFrom(parentEdge);
      if (!pid || !byId.has(pid) || guard.has(pid)) break;
      pathE.add(`${pid}>${cur}`);
      pathN.add(pid);
      cur = pid;
      // 如果父是发现节点（不该发生，但兜底），继续往上
      if (byId.get(cur).type === "finding") {
        const up = edges.find((e) => (e.to || e.dst) === cur && (e.from || e.src) !== cur);
        if (up && !guard.has(eFrom(up))) { /* 下一轮自然处理 */ }
      }
    }
    // 再往下：把目标自己挂的发现边也纳入（点资产时看到它的漏洞）
    edges.forEach((e) => {
      if (eFrom(e) === id && byId.has(e.to || e.dst)) {
        pathE.add(`${eFrom(e)}>${e.to || e.dst}`);
        pathN.add(e.to || e.dst);
      }
    });

    // 展开路径上所有资产的「上游父资产」：让链路上的发现在图上真的长出来
    pathN.forEach((nid) => {
      const n = byId.get(nid);
      if (!n) return;
      if (n.type === "finding") {
        const pe = edges.find((e) => (e.to || e.dst) === n.id);
        if (pe) S.expanded.add(eFrom(pe));
      } else if (n.type === "asset") {
        // 该资产上游的资产也要展开，否则父级的发现（角标）不显示链路上下文
        const pe = edges.find((e) => (e.to || e.dst) === n.id);
        if (pe && byId.get(eFrom(pe)) && byId.get(eFrom(pe)).type === "asset") {
          S.expanded.add(eFrom(pe));
        }
      }
    });

    S.focusId = id;
    S.pathNodes = pathN;
    S.pathEdges = pathE;
    S.sel = id;
    S.box = layout(data);
    const root = document.getElementById("agSvg");
    if (root) root.classList.add("focused");
    paint(); paintSummary(); paintSide();
    if (root && S.box) applyScale(root, S.box);

    // 聚焦的目的是「一眼看出从哪来」。跨层链路可能纵向跨 800px，视口只有 600 ——
    // 先试着降到能装下整条路径的档位（不低于 0.45 保可读），再滚到路径包围盒居中。
    const canvas = document.getElementById("agCanvas");
    const fitPath = () => {
      const c = canvas.getBoundingClientRect();
      const els = [...S.nodeEls.entries()]
        .filter(([nid]) => pathN.has(nid))
        .map(([, g]) => g.getBoundingClientRect());
      if (!els.length) return null;
      const top = Math.min(...els.map((r) => r.top));
      const bottom = Math.max(...els.map((r) => r.bottom));
      const left = Math.min(...els.map((r) => r.left));
      const right = Math.max(...els.map((r) => r.right));
      return { c, top, bottom, left, right, spanY: bottom - top, spanX: right - left };
    };
    let m = fitPath();
    // 最多降 3 档（下限 0.35，用户刚要求的），让跨 4 层的链路也能整体进视野
    for (let i = 0; m && i < 3 && (m.spanY > m.c.height * 0.86 || m.spanX > m.c.width * 0.9); i++) {
      const lower = [...SCALE_STEPS].reverse().find((v) => v < S.scale - 0.001 && v >= MIN_MANUAL);
      if (lower == null) break;
      S.zoom = lower;
      if (root && S.box) applyScale(root, S.box);
      m = fitPath();
    }
    if (m) {
      canvas.scrollTo({
        left: Math.max(0, canvas.scrollLeft + (m.left + m.right) / 2 - m.c.left - m.c.width / 2),
        top: Math.max(0, canvas.scrollTop + (m.top + m.bottom) / 2 - m.c.top - m.c.height / 2),
        behavior: "smooth",
      });
    }
  }

  function eFrom(e) { return e.from || e.src; }
  function eTo(e) { return e.to || e.dst; }

  function clearFocus() {
    if (!S.focusId) return;   // 本来就没聚焦，别乱动用户当前缩放
    S.pathNodes = new Set();
    S.pathEdges = new Set();
    S.focusId = "";
    const root = document.getElementById("agSvg");
    if (root) root.classList.remove("focused");
    S.nodeEls.forEach((g) => g.classList.remove("dim", "onpath"));
    S.edgeEls.forEach((p) => p.classList.remove("dim", "onpath"));
    // 还原聚焦前用户选的比例（fit / all / 手动档），重新应用缩放
    if (S.prevZoom) {
      S.zoom = S.prevZoom.zoom;
      S.prevZoom = null;
      const box = S.box;
      if (root && box) applyScale(root, box);
    }
  }

  /* 彻底清掉聚焦相关状态（切项目 / 数据刷新节点消失时用）。
     比 clearFocus 更狠：连 prevZoom、expanded 一起清，避免跨项目/跨数据版本残留。 */
  function resetFocusState() {
    S.pathNodes = new Set();
    S.pathEdges = new Set();
    S.focusId = "";
    S.prevZoom = null;
    S.expanded.clear();
    const root = document.getElementById("agSvg");
    if (root) root.classList.remove("focused");
  }

  function select(id) {
    S.sel = id || "";
    const data = S.data;
    if (data) {
      (data.nodes || []).forEach((n) => {
        const g = S.nodeEls.get(n.id);
        if (!g) return;
        g.classList.toggle("sel", n.id === S.sel);
      });
      S.edgeEls.forEach((p) => p.classList.remove("hot"));
      if (S.sel) {
        (data.edges || []).forEach((e) => {
          if (e.from !== S.sel && e.to !== S.sel) return;
          const path = S.edgeEls.get(`${e.from}>${e.to}`);
          if (path) path.classList.add("hot");
        });
      }
    }
    paintSide();
  }

  /* ---------------- 数据 ---------------- */

  async function load(force) {
    if (S.loading) return;
    S.loading = true;
    try {
      const d = await api(`/api/projects/${S.pid}/attack-graph`);
      const changed = force || d.signature !== S.sig;
      S.data = d;
      S.sig = d.signature;
      S.lastAt = Date.now();
      if (S.sel && !(d.nodes || []).some((n) => n.id === S.sel)) S.sel = "";
      // 聚焦链路的节点若被 SSE 刷新删掉，整图会因 pathNodes 全不命中而全暗卡死。
      // 数据变了（signature 变）且聚焦目标不在了 → 彻底清掉聚焦。
      if (S.focusId && changed) {
        const ids = new Set((d.nodes || []).map((n) => n.id));
        if (!ids.has(S.focusId) || ![...S.pathNodes].some((x) => ids.has(x))) {
          resetFocusState();
        }
      }
      S.box = layout(d);
      paintSummary();
      paintEmpty();
      paint();
      paintSide();
    } catch (e) {
      const box = document.getElementById("agEmpty");
      const root = document.getElementById("agSvg");
      if (root) root.setAttribute("hidden", "");
      if (box) {
        box.hidden = false;
        const stale = /not found|HTTP 404/i.test(String(e.message || ""));
        box.innerHTML = `<div class="ag-empty"><h3>${stale ? "后端还是旧代码" : "读取失败"}</h3>
          <p>${stale
            ? "/api/projects/{id}/attack-graph 未注册。前端刷新就生效，<b>后端进程必须重启</b>：<br>一键关闭.bat → 一键开启.bat"
            : esc(e.message || "未知错误")}</p></div>`;
      }
    } finally {
      S.loading = false;
    }
  }

  async function backfill() {
    const btn = document.getElementById("agBackfill");
    if (btn) { btn.disabled = true; btn.textContent = "正在补抽…"; }
    try {
      const r = await api(`/api/projects/${S.pid}/assets/backfill`, { method: "POST", body: {} });
      toast(`补抽完成：新增 ${r.recorded || 0} 条资产`, "ok");
      await load(true);
    } catch (e) {
      toast(e.message, "err");
      if (btn) { btn.disabled = false; btn.textContent = "从历史任务补抽资产"; }
    }
  }

  /* ---------------- 事件 ---------------- */

  function mount() {
    S.nodeEls.clear();
    S.edgeEls.clear();
    S.box = null;
    S.sel = "";
    S.headSig = ""; // 外壳是新 DOM，层标题必须重画

    const canvas = document.getElementById("agCanvas");
    if (canvas && !canvas.dataset.bound) {
      canvas.dataset.bound = "1";
      // 浮卡是 fixed 定位，画布滚动/窗口 resize 后不会自动跟着节点走，
      // 这里重定位，避免浮卡飘在原地脱离对应节点。
      const follow = () => {
        const side = document.getElementById("agSide");
        if (!side || side.hidden || !S.sel) return;
        const n = (S.data && S.data.nodes || []).find((x) => x.id === S.sel);
        if (n && S.nodeEls.has(n.id)) placePopover(side, n);
      };
      canvas.addEventListener("scroll", follow, { passive: true });
      window.addEventListener("resize", follow);
      canvas.addEventListener("click", (ev) => {
        // 点浮卡内部（关闭按钮、发现条目）由它们自己的 handler 处理，别在这里关掉
        if (ev.target.closest && ev.target.closest("#agSide")) return;
        const g = ev.target.closest && ev.target.closest(".ag-node");
        if (!g) { clearFocus(); select(""); return; }
        const id = g.dataset.id;
        const n = (S.data && S.data.nodes || []).find((x) => x.id === id);
        // 折叠模式下点资产：就地展开/收起它挂的发现节点（点第二次收起）
        if (!S.showFindings && n && n.type === "asset") {
          if (S.expanded.has(id)) S.expanded.delete(id); else S.expanded.add(id);
        }
        // 点节点 → 聚焦它到根域的整条链路（其余淡出）。
        // 但资产节点仍要弹侧栏看发现清单，所以这里只做链路高亮，不关侧栏。
        focusOn(id);
        if (n && n.type === "finding") paintSide();  // 发现节点：浮卡显示详情
      });
      canvas.addEventListener("mousemove", (ev) => {
        const g = ev.target.closest && ev.target.closest(".ag-node");
        canvas.style.cursor = g ? "pointer" : "default";
      });
    }
    // 全局 Esc 清聚焦：点节点聚焦后搜索框已 blur，只有绑在输入框上的
    // Esc 不生效 —— 用户按 Esc 没反应会以为卡住。只在 graph 路由响应。
    if (!S.escBound) {
      S.escBound = true;
      document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape" || STATE.route !== "graph" || !S.focusId) return;
        clearFocus(); select("");
      });
    }
    const reload = document.getElementById("agReload");
    if (reload) reload.onclick = () => load(true);
    // 搜索定位：匹配 label / value / 复现内容，回车跳到第一个命中并聚焦路径
    const search = document.getElementById("agSearchInput");
    if (search && !search.dataset.bound) {
      search.dataset.bound = "1";
      const run = () => {
        const q = search.value.trim().toLowerCase();
        if (!q) { clearFocus(); select(""); return; }
        const hit = (S.data && S.data.nodes || []).find((n) => {
          const hay = [n.label, n.value, n.detail && n.detail.location,
            n.detail && n.detail.repro].filter(Boolean).join(" ").toLowerCase();
          return hay.includes(q);
        });
        if (!hit) {
          search.classList.add("miss");
          setTimeout(() => search.classList.remove("miss"), 600);
          return;
        }
        // 已有聚焦时先清除（恢复用户原比例），再从原比例重新聚焦命中项 ——
        // 否则连续搜索会在上一次的降档基础上继续降，几下就缩到 35%。
        if (S.focusId) clearFocus();
        focusOn(hit.id);
        search.blur();
      };
      search.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); run(); }
        if (e.key === "Escape") { search.value = ""; clearFocus(); select(""); search.blur(); }
      });
    }
    const clearBtn = document.getElementById("agSearchClear");
    if (clearBtn) clearBtn.onclick = () => {
      const s = document.getElementById("agSearchInput");
      if (s) s.value = "";
      clearFocus(); select("");
    };
    const toggleFind = document.getElementById("agToggleFindings");
    if (toggleFind) toggleFind.onclick = () => {
      // 数据还没到就别切：不然 S.data.nodes 抛错，按钮文字还变了，状态与显示不一致
      if (!S.data) return;
      S.showFindings = !S.showFindings;
      toggleFind.textContent = `发现层：${S.showFindings ? "展开" : "折叠"}`;
      if (!S.showFindings && S.sel) {
        // 折叠后当前选中的若是发现节点，改选它的父资产，避免侧栏引用不存在的节点
        const f = (S.data.nodes || []).find((n) => n.id === S.sel && n.type === "finding");
        if (f) {
          const e = (S.data.edges || []).find((e) => (e.to || e.dst) === f.id);
          S.sel = e ? (e.from || e.src) : "";
        }
      }
      S.box = layout(S.data);
      S.zoom = "fit";
      paint(); paintSummary(); paintSide(); rescale();
    };
    const zin = document.getElementById("agZoomIn");
    if (zin) zin.onclick = () => stepZoom(1);
    const zout = document.getElementById("agZoomOut");
    if (zout) zout.onclick = () => stepZoom(-1);
    const zfit = document.getElementById("agZoomFit");
    if (zfit) {
      // 再点一次回到「可读优先」，两个视图来回切
      zfit.onclick = () => {
        S.zoom = S.zoom === "all" ? "fit" : "all";
        rescale();
      };
    }
    // Ctrl + 滚轮缩放：不带 Ctrl 时交给画布滚动，别抢用户的手感
    const cv = document.getElementById("agCanvas");
    if (cv && !cv.dataset.zoomBound) {
      cv.dataset.zoomBound = "1";
      cv.addEventListener("wheel", (ev) => {
        if (!ev.ctrlKey) return;
        ev.preventDefault();
        stepZoom(ev.deltaY < 0 ? 1 : -1);
      }, { passive: false });
    }
  }

  // 窗口变化后重新算缩放：画布宽度变了，固定宽度会重新溢出或留白
  let rzTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(rzTimer);
    rzTimer = setTimeout(() => {
      if (STATE.route === "graph") rescale();
    }, 160);
  });

  function render() {
    const view = document.getElementById("view");
    if (!view) return;
    S.pid = (STATE.project && STATE.project.id) || "";
    if (!S.pid) {
      view.innerHTML = `<div class="card"><div class="empty">先选一个项目，攻击图是项目级的。</div></div>`;
      return;
    }
    const sameProject = S.pid === S.lastPid;
    S.lastPid = S.pid;
    view.innerHTML = shell();
    if (!sameProject) {
      S.data = null; S.sig = ""; S.nodeEls.clear(); S.edgeEls.clear();
      S.box = null; S.sel = ""; S.zoom = "fit"; S.showFindings = false;
      resetFocusState();
    }
    mount();
    load(!sameProject);
  }

  /* SSE 触发：签名没变就完全不动 DOM */
  function tick() {
    if (STATE.route !== "graph" || !S.pid) return;
    if (Date.now() - S.lastAt < 900) return; // 一轮任务会连发好几个事件，合并成一次
    clearTimeout(S.timer);
    S.timer = setTimeout(() => load(false), 200);
  }

  // 渲染异常不要变成白屏：图这块逻辑最多，出问题时至少让人看见原因。
  function renderSafe() {
    try {
      render();
    } catch (e) {
      const view = document.getElementById("view");
      if (view) {
        view.innerHTML = `<div class="card"><div class="empty">攻击图渲染失败：`
          + esc((e && e.message) || e) + `</div></div>`;
      }
    }
  }

  window.AttackGraph = { render: renderSafe, tick, reload: () => load(true) };
})();
