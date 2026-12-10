/* 协同指挥台（#/collab）
   ============================================================================
   把「主 Agent 指挥调用其余 Agent」这件事画成可看的实时协同：

   - 中心辐射：主 Agent 居中，Worker 左右环绕（默认）
   - 上下指挥：主 Agent 置顶，Worker 横排展开
   - SSE 事件驱动双向光束：派发（外飞）/ 回传（内飞）/ 执行中（常亮流动）
   - 点 Worker 看它名下的任务，底部可直接给主 Agent 下指令（复用 steer 接口）

   与 flow.js / graph.js 的分工：
   - #/flow  看「任务与依赖」的 DAG
   - #/graph 看「资产与发现」的攻击面
   - 本页看「谁在指挥谁、指令怎么流」的协同过程

   所有动效严格由 requestAnimationFrame 驱动且只在本页挂载时运行；
   布局在离开路由时立即停表，不留后台定时器。
   ========================================================================= */
(function () {
  "use strict";

  var STAGE_ID = "clbStage";
  var LS_LAYOUT = "rabbit_collab_layout";

  var S = {
    layout: readLayout(),
    paused: false,
    selectedAgentId: "",
    panelTab: "stream",
    pulses: [],
    events: [],
    eventsPid: "",
    replaying: false,
    replayTimers: [],
    loadingPid: "",
    rafId: 0,
    lastPaint: 0,
    beams: [],          // [{ workerId, d, edgeIdx }]
    hoverWorker: "",
    // 与主 Agent 对话：面板页签 + 发送模式
    // 后端 steer.post 只认 ask / task，以前这里发的是 "guide"，直接被 400 拦下。
    steerMode: "task",  // task=派任务（可拆解改派）· ask=纯问答（不碰项目状态）
    chatMsgs: [],
    chatPid: "",
  };

  function readLayout() {
    try {
      var v = localStorage.getItem(LS_LAYOUT);
      return v === "command" ? "command" : "radial";
    } catch (e) {
      return "radial";
    }
  }
  function saveLayout(v) {
    try { localStorage.setItem(LS_LAYOUT, v); } catch (e) { /* 隐私模式忽略 */ }
  }

  function $id(id) { return document.getElementById(id); }
  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  // ---------------------------------------------------------------- 数据归集
  function currentPid() {
    if (STATE.projectId) return STATE.projectId;
    var list = STATE.projects || [];
    return list.length ? list[0].id : "";
  }

  function agentIcon(name) {
    try {
      if (typeof assistIconFor === "function") {
        var hit = assistIconFor(name);
        if (hit) return hit;
      }
    } catch (e) { /* 忽略 */ }
    return "/assets/rabbit-logo-128.png";
  }

  function monogram(name) {
    var s = String(name || "?").trim();
    return s ? s.slice(0, 1).toUpperCase() : "?";
  }

  function taskAgentId(t) {
    // 任务行里可能只有 agent 名字（DAG 节点）也可能只有 agent_id（库行）
    return String(t.agent_id || t.agentId || "");
  }

  function gather() {
    var pid = currentPid();
    var agents = (STATE.agents || []).slice();
    var master = null;
    try {
      if (typeof masterAgentOf === "function") master = masterAgentOf();
    } catch (e) { /* 忽略 */ }
    if (!master) {
      for (var i = 0; i < agents.length; i++) {
        if (String(agents[i].role || "") === "master") { master = agents[i]; break; }
      }
    }
    var masterId = master ? String(master.id || "") : "";
    var workers = agents.filter(function (a) { return String(a.id || "") !== masterId; });

    var project = (STATE.project && String(STATE.project.id || "") === String(pid)) ? STATE.project : null;
    var tasks = (project && project.tasks) || [];
    // 主 Agent 自己也可能背任务（汇总/规划），统计时一并算上
    function bucket(agentId) {
      var mine = tasks.filter(function (t) {
        return taskAgentId(t) === agentId;
      });
      var running = mine.filter(function (t) {
        return ["Running", "Assigned", "Reviewing", "Retrying"].indexOf(t.status) >= 0;
      });
      var done = mine.filter(function (t) { return t.status === "Completed"; }).length;
      var failed = mine.filter(function (t) { return t.status === "Failed"; }).length;
      var approval = mine.filter(function (t) { return t.status === "Waiting Approval"; }).length;
      var tokens = 0;
      mine.forEach(function (t) { tokens += Number(t.tokens_total || 0) || 0; });
      return {
        tasks: mine,
        running: running,
        runningTask: running[0] || null,
        done: done,
        failed: failed,
        approval: approval,
        total: mine.length,
        tokens: tokens,
      };
    }

    var nodes = (STATE.dag && STATE.dag.nodes) || [];
    // 兼容：DAG 节点用 agent 名字，库里用 agent_id —— 名字到 id 建一张映射
    var nameToId = {};
    agents.forEach(function (a) {
      if (a.name) nameToId[String(a.name)] = String(a.id || "");
    });

    return {
      pid: pid,
      master: master,
      workers: workers,
      project: project,
      tasks: tasks,
      nodes: nodes,
      bucket: bucket,
      nameToId: nameToId,
      projectStatus: project ? String(project.status || "") : "",
    };
  }

  function workerStatus(a, b) {
    if (b.approval > 0) return "approval";
    if (b.running.length > 0 || a.status === "busy") return "busy";
    var st = "";
    try { st = agentStatusOf(a); } catch (e) { st = a.status || "offline"; }
    return st === "online" ? "online" : "offline";
  }

  var STATUS_TEXT = {
    busy: "执行中",
    approval: "待审批",
    online: "在线",
    offline: "离线",
  };

  // ---------------------------------------------------------------- 渲染
  function render() {
    var d = gather();
    var view = $id("view");
    if (!view) return;
    if (!d.pid) {
      view.innerHTML =
        '<div class="card"><div class="empty">还没有项目。先在「项目流程」新建一个项目，' +
        '再回到这里看主 Agent 怎么指挥各个 Worker。</div></div>';
      stopAnim();
      return;
    }

    // 从侧栏直接进来时 STATE.project 还没拉过：任务状态、主 Agent 职责全在项目快照里，
    // 不先加载就只剩一排「0/0」的空壳。
    if (!d.project && S.loadingPid !== d.pid) {
      S.loadingPid = d.pid;
      view.innerHTML = '<div class="card"><div class="empty">正在加载项目协同数据…</div></div>';
      loadProject(d.pid).then(function () {
        S.loadingPid = "";
        render();
      }).catch(function (err) {
        S.loadingPid = "";
        var box = $id("view");
        if (box) box.innerHTML = '<div class="card"><div class="empty">项目加载失败：' +
          esc(err && err.message ? err.message : err) + "</div></div>";
      });
      return;
    }

    var layoutCls = S.layout === "command" ? "layout-command" : "layout-radial";
    view.innerHTML = [
      '<div class="clb">',
      '  <div class="clb-bar">',
      '    <label class="clb-field"><span>项目</span>',
      '      <select id="clbProject" class="chip">',
      (STATE.projects || []).map(function (p) {
        return '<option value="' + esc(p.id) + '"' +
          (String(p.id) === String(d.pid) ? " selected" : "") + '>' + esc(p.name) + "</option>";
      }).join(""),
      "      </select>",
      "    </label>",
      '    <div class="clb-seg" role="group" aria-label="布局切换">',
      '      <button class="clb-seg-btn' + (S.layout === "radial" ? " active" : "") +
      '" data-layout="radial" title="主 Agent 居中，Worker 左右环绕">中心辐射</button>',
      '      <button class="clb-seg-btn' + (S.layout === "command" ? " active" : "") +
      '" data-layout="command" title="主 Agent 置顶，Worker 横排展开">上下指挥</button>',
      "    </div>",
      '    <div class="clb-actions">',
      '      <button class="btn small" id="clbReplay">' + (S.replaying ? "■ 停止回放" : "▶ 重播本次协同") + "</button>",
      '      <button class="btn small ghost" id="clbPause">' + (S.paused ? "▶ 恢复动效" : "⏸ 暂停动效") + "</button>",
      '      <button class="btn small ghost" id="clbRefresh">刷新</button>',
      "    </div>",
      '    <div class="clb-legend">',
      '      <span><i class="lg dispatch"></i>派发指令</span>',
      '      <span><i class="lg returns"></i>结果回传</span>',
      '      <span><i class="lg running"></i>正在执行</span>',
      "    </div>",
      "  </div>",

      '  <div class="clb-body">',
      '    <div class="clb-stage ' + layoutCls + '" id="' + STAGE_ID + '">',
      '      <svg class="clb-svg" id="clbSvg" width="100%" height="100%" aria-hidden="true">',
      '        <defs>',
      '          <linearGradient id="clbGradOut" x1="0" y1="0" x2="1" y2="0">',
      '            <stop offset="0%" stop-color="var(--accent)" stop-opacity=".18"/>',
      '            <stop offset="55%" stop-color="var(--accent)" stop-opacity=".62"/>',
      '            <stop offset="100%" stop-color="var(--cyan)" stop-opacity=".85"/>',
      "          </linearGradient>",
      '          <linearGradient id="clbGradIn" x1="1" y1="0" x2="0" y2="0">',
      '            <stop offset="0%" stop-color="var(--ok)" stop-opacity=".18"/>',
      '            <stop offset="55%" stop-color="var(--ok)" stop-opacity=".6"/>',
      '            <stop offset="100%" stop-color="var(--cyan)" stop-opacity=".8"/>',
      "          </linearGradient>",
      "        </defs>",
      '        <g id="clbPaths"></g>',
      '        <g id="clbPulseLayer"></g>',
      "      </svg>",
      '      <div class="clb-bubbles" id="clbBubbles"></div>',
      stageBodyMarkup(d),
      "    </div>",

      sideMarkup(d),
      "  </div>",

      steerMarkup(d),
      "</div>",
    ].join("");

    bind(d);
    paintSide(d);
    requestAnimationFrame(function () { drawBeams(d); startAnim(); });
    loadEvents(d.pid);
    loadChat(d.pid);
  }

  // 两种布局的 DOM 结构不同，不能只靠 CSS 改姿势：
  //   中心辐射 → hub 必须作为中间那一列夹在左右两列 Worker 之间
  //   上下指挥 → hub 单独置顶，Worker 横排在下
  // 以前 hub 和 .clb-cols 是兄弟节点，网格的中间列就空着，主 Agent 被挤到了顶上。
  function stageBodyMarkup(d) {
    if (S.layout === "command") {
      return hubMarkup(d) + workersMarkup(d);
    }
    if (!d.workers.length) {
      return hubMarkup(d) + workersMarkup(d);
    }
    var half = Math.ceil(d.workers.length / 2);
    var left = d.workers.slice(0, half), right = d.workers.slice(half);
    return '<div class="clb-cols">' +
      '<div class="clb-col left">' + left.map(function (a) { return workerCard(a, d); }).join("") + "</div>" +
      hubMarkup(d) +
      '<div class="clb-col right">' + right.map(function (a) { return workerCard(a, d); }).join("") + "</div>" +
      "</div>";
  }

  function hubMarkup(d) {
    var m = d.master;
    var b = m ? d.bucket(String(m.id || "")) : { done: 0, total: 0, running: [] };
    var totalAll = d.tasks.length;
    var doneAll = d.tasks.filter(function (t) { return t.status === "Completed"; }).length;
    var runningAll = d.tasks.filter(function (t) {
      return ["Running", "Assigned", "Reviewing"].indexOf(t.status) >= 0;
    }).length;
    var status;
    if (!m) status = "未指定主 Agent";
    else if (d.projectStatus === "Completed") status = "协同已完成";
    else if (d.projectStatus === "Planning") status = "正在拆解任务";
    else if (runningAll > 0) status = "统筹协同中 · " + runningAll + " 项执行中";
    else if (totalAll) status = "待派发 · " + doneAll + "/" + totalAll + " 已完成";
    else status = "等待项目启动规划";
    var pct = totalAll ? doneAll / totalAll : 0;

    return [
      '<div class="clb-hub-wrap">',
      (m
        ? '<button class="clb-master" data-agent="' + esc(m.id || "") + '" title="查看主 Agent 的指挥概况">'
        : '<button class="clb-master empty" data-agent="" title="到 Agent 池指定一个主 Agent">'),
      '  <span class="clb-ripple"></span><span class="clb-ripple d2"></span>',
      '  <span class="clb-master-ava"><img src="' + esc(agentIcon(m ? m.name : "")) + '" alt="" /></span>',
      "  <span class=\"clb-master-meta\">",
      '    <b>' + esc(m ? m.name : "未指定主 Agent") + "</b>",
      '    <i class="cg-pill master">主 Agent</i>',
      "  </span>",
      '  <span class="clb-master-status">' + esc(status) + "</span>",
      '  <span class="clb-master-ring" title="项目任务完成度">',
      ringSvg(pct, doneAll + "/" + totalAll),
      "  </span>",
      "</button>",
      d.master ? "" : '<div class="clb-hint">去 <a href="#/agents">Agent 池</a> 点一张卡片「设为主 Agent」，规划与派发才有归属。</div>',
      "</div>",
    ].join("");
  }

  function ringSvg(pct, label) {
    var r = 15, c = 2 * Math.PI * r;
    return '<svg viewBox="0 0 36 36" width="36" height="36">' +
      '<circle cx="18" cy="18" r="' + r + '" fill="none" stroke="var(--line-2)" stroke-width="3.4"/>' +
      '<circle cx="18" cy="18" r="' + r + '" fill="none" stroke="var(--accent)" stroke-width="3.4"' +
      ' stroke-linecap="round" transform="rotate(-90 18 18)"' +
      ' stroke-dasharray="' + c.toFixed(1) + '"' +
      ' stroke-dashoffset="' + (c - c * Math.max(0, Math.min(1, pct))).toFixed(1) + '"/>' +
      '<text x="18" y="21.5" text-anchor="middle" font-size="9.5" font-weight="700" fill="var(--text)">' +
      esc(label) + "</text></svg>";
  }

  function workerCard(a, d) {
    var b = d.bucket(String(a.id || ""));
    var st = workerStatus(a, b);
    var maxc = Number(a.max_concurrency || 0) || 0;
    var load = maxc ? Math.min(1, b.running.length / maxc) : 0;
    var active = b.runningTask;
    var line = active
      ? '<span class="clb-w-work"><i class="pdot"></i>' + esc(active.title || "执行中") + "</span>"
      : b.total
        ? '<span class="clb-w-work idle">' + (b.done ? "已完成 " + b.done + " / " + b.total + " 项" : "排队中 · " + b.total + " 项") + "</span>"
        : '<span class="clb-w-work idle">暂无任务</span>';
    var icon = agentIcon(a.name);
    var sel = String(a.id || "") === S.selectedAgentId ? " selected" : "";
    return [
      '<button class="clb-worker st-' + st + sel + '" data-agent="' + esc(a.id || "") + '" data-st="' + st + '">',
      '  <span class="clb-w-head">',
      '    <span class="clb-w-ava">' + (icon
        ? '<img src="' + esc(icon) + '" alt="" />'
        : '<i class="mono">' + esc(monogram(a.name)) + "</i>") + "</span>",
      '    <span class="clb-w-name">' + esc(a.name || a.id || "Agent") + "</span>",
      '    <i class="cg-pill ' + st + '">' + esc(STATUS_TEXT[st] || st) + "</i>",
      "  </span>",
      '  <span class="clb-w-load"><i style="width:' + (load * 100).toFixed(0) + '%"></i></span>',
      '  <span class="clb-w-line">' + line + "</span>",
      '  <span class="clb-w-foot">并发 ' + b.running.length + "/" + (maxc || "—") +
      " · 完成 " + b.done + "/" + b.total +
      (b.tokens ? " · " + fmtTok(b.tokens) : "") + "</span>",
      "</button>",
    ].join("");
  }

  function workersMarkup(d) {
    if (!d.workers.length) {
      return '<div class="clb-empty-workers">' +
        "还没有接入其他 Worker。到 <a href=\"#/agents\">Agent 池</a> 接入真实 CLI 后，" +
        "它们会出现在这里，并接收主 Agent 派发的任务。</div>";
    }
    if (S.layout === "command") {
      return '<div class="clb-row-workers">' +
        d.workers.map(function (a) { return workerCard(a, d); }).join("") + "</div>";
    }
    // radial 的列划分在 stageBodyMarkup 里做（hub 必须夹在中间），这里不重复输出
    return "";
  }

  function fmtTok(n) {
    n = Number(n) || 0;
    if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1) + "k";
    return String(n);
  }

  // ---------------------------------------------------------------- 右侧面板
  function sideMarkup(d) {
    return [
      '<aside class="clb-side" id="clbSide">',
      '  <div class="clb-tabs">',
      '    <button class="clb-tab' + (S.panelTab === "stream" ? " active" : "") + '" data-tab="stream">实时指挥流</button>',
      '    <button class="clb-tab' + (S.panelTab === "chat" ? " active" : "") + '" data-tab="chat">主 Agent 对话' +
      (S.chatMsgs.length ? ' <i class="clb-tab-cnt">' + S.chatMsgs.length + "</i>" : "") + "</button>",
      '    <button class="clb-tab' + (S.panelTab === "detail" ? " active" : "") + '" data-tab="detail">节点详情</button>',
      "  </div>",
      '  <div class="clb-pane" id="clbPane"></div>',
      "</aside>",
    ].join("");
  }

  function paintSide(d) {
    var pane = $id("clbPane");
    if (!pane) return;
    if (S.panelTab === "detail") {
      pane.innerHTML = detailMarkup(d);
      bindDetail(d);
      return;
    }
    if (S.panelTab === "chat") {
      pane.innerHTML = chatMarkup(d);
      // 对话面板永远停在最新一轮：主 Agent 的回复在底部，不滚下去就等于没看到
      pane.scrollTop = pane.scrollHeight;
      return;
    }
    pane.innerHTML = streamMarkup(d);
    bindStream(d);
  }

  // ---------------------------------------------------------------- 主 Agent 对话
  function nl2(s) { return esc(s).replace(/\n/g, "<br>"); }

  function replyBody(m) {
    if (m.reply) return nl2(m.reply);
    if (m.error) return '<span class="clb-msg-err">执行失败：' + esc(m.error) + "</span>";
    return '<span class="clb-msg-pending"><i class="pdot"></i>等待主 Agent 认领并回复…（' +
      esc(m.status || "Ready") + "）</span>";
  }

  function chatMarkup(d) {
    var name = (d.master && d.master.name) || "主 Agent";
    var rows = S.chatMsgs || [];
    if (!rows.length) {
      return '<div class="clb-empty">还没有对话。底部选「派任务」（主 Agent 会拆解并派给 Worker）' +
        "或「纯问答」（只回答问题、不改项目状态）；发出后这里会按时间出现「你 → 主 Agent」的往返。</div>";
    }
    var body = rows.map(function (m) {
      return [
        '<div class="clb-msg user">',
        '  <div class="clb-msg-meta">你 · ' + esc(fmtTime(m.at)) + "</div>",
        '  <div class="clb-msg-body">' + nl2(m.text) + "</div>",
        "</div>",
        '<div class="clb-msg master">',
        '  <div class="clb-msg-meta"><span class="clb-msg-ava"><img src="' +
        esc(agentIcon(name)) + '" alt="" /></span>' + esc(name) + " · 主 Agent · " +
        esc(fmtTime(m.reply_at || m.at)) + "</div>",
        '  <div class="clb-msg-body">' + replyBody(m) + "</div>",
        "</div>",
      ].join("");
    }).join("");
    return '<div class="clb-chat" id="clbChat">' + body + "</div>" +
      '<div class="clb-chat-foot"><a href="#/chat">打开完整编排会话（含 Planner / Worker 会话树）↗</a></div>';
  }

  function loadChat(pid, force) {
    if (!pid) return Promise.resolve([]);
    if (!force && S.chatPid === pid && S.chatMsgs.length) return Promise.resolve(S.chatMsgs);
    return api("/api/projects/" + encodeURIComponent(pid) + "/steer?limit=30")
      .then(function (data) {
        if (S.chatPid !== pid) S.chatMsgs = [];
        S.chatPid = pid;
        S.chatMsgs = (data && data.messages) || [];
        var tab = document.querySelector('.clb-tab[data-tab="chat"]');
        if (tab) {
          tab.innerHTML = "主 Agent 对话" +
            (S.chatMsgs.length ? ' <i class="clb-tab-cnt">' + S.chatMsgs.length + "</i>" : "");
        }
        if (S.panelTab === "chat") paintSide(gather());
        return S.chatMsgs;
      })
      .catch(function () { return []; });
  }

  function streamMarkup(d) {
    var rows = S.events.filter(function (e) { return isCollabEvent(e.type); });
    if (!rows.length) {
      return '<div class="clb-empty">还没有协同事件。项目启动规划后，' +
        "这里会按时间顺序出现「派发 → 执行 → 回传」的完整指挥记录。</div>";
    }
    return '<div class="clb-stream">' + rows.slice(0, 60).map(function (e) {
      var meta = eventMeta(e);
      return [
        '<div class="clb-ev tone-' + meta.tone + '"' + (e.task_id ? ' data-task="' + esc(e.task_id) + '"' : "") + ">",
        '  <span class="clb-ev-dir">' + esc(meta.dir) + "</span>",
        '  <span class="clb-ev-body">',
        '    <b>' + esc(e.message || e.type) + "</b>",
        '    <small>' + esc(meta.who) + " · " + esc(fmtTime(e.ts)) + "</small>",
        "  </span>",
        "</div>",
      ].join("");
    }).join("") + "</div>";
  }

  var COLLAB_SET = [
    "plan.created", "plan.assignment", "plan.analysis", "plan.confirmed", "plan.retrying",
    "plan.queued", "plan.ready", "plan.assign_rejected",
    "task.assigned", "task.claimed", "task.running", "task.completed", "task.failed",
    "task.waiting_approval", "task.reviewed", "task.review_denied", "task.replanning",
    "task.retrying", "task.requeued", "task.reassign_fallback", "task.rate_limited",
    "task.unblocked", "task.blocked", "task.lease_expired", "task.resumed",
    "orch.child_created", "orch.children_returned", "orch.awaiting_children",
    "orch.gate_changed", "orch.lead_reopened",
    "chat.steer", "approval.requested", "approval.decided",
    "finding.needs_verification", "report.generated", "collab.conflict",
  ];

  function isCollabEvent(type) {
    var t = String(type || "");
    if (COLLAB_SET.indexOf(t) >= 0) return true;
    // 细粒度事件是正路；但早期数据/第三方接入会写粗粒度（project / plan / task），
    // 或者带前缀的变体，这些同样是“协同过程”，不能默默吃掉。
    if (/^(plan|task|orch|approval|chat|collab|finding|report|project)\./.test(t)) return true;
    return t === "project" || t === "plan" || t === "task" || t === "report";
  }

  function eventMeta(e) {
    var t = String(e.type || "");
    if (t === "chat.steer") return { dir: "⚡ 引导", tone: "steer", who: e.actor || "操作员" };
    // 粗粒度事件（早期数据 / 第三方接入只写 type="task"）方向靠消息文本判断，
    // 否则所有 task 事件都被标成「派发」，回传那一半的光束方向就反了。
    if (t === "task" && /完成|回传/.test(String(e.message || ""))) {
      return { dir: "← 回传", tone: "returns", who: e.actor || "Worker" };
    }
    if (t.indexOf("approval") === 0 || t === "task.waiting_approval") {
      return { dir: "⚠ 审批", tone: "warn", who: e.actor || "平台" };
    }
    if (t === "task.completed" || t === "task.reviewed" || t === "orch.children_returned" ||
        t.indexOf("report.") === 0) {
      return { dir: "← 回传", tone: "returns", who: e.actor || "Worker" };
    }
    if (t === "task.failed" || t === "task.review_denied" || t === "task.lease_expired" ||
        t === "collab.conflict") {
      return { dir: "✕ 异常", tone: "err", who: e.actor || "平台" };
    }
    if (t === "orch.child_created") return { dir: "派发 →", tone: "dispatch", who: e.actor || "主 Agent" };
    return { dir: "派发 →", tone: "dispatch", who: e.actor || "主 Agent" };
  }

  function fmtTime(ts) {
    if (!ts) return "";
    var d;
    try { d = new Date(ts); } catch (e) { return ""; }
    if (isNaN(d.getTime())) return String(ts).slice(11, 19);
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function detailMarkup(d) {
    var aid = S.selectedAgentId;
    var all = (d.master ? [d.master] : []).concat(d.workers);
    var a = null;
    for (var i = 0; i < all.length; i++) {
      if (String(all[i].id || "") === String(aid)) { a = all[i]; break; }
    }
    if (!a) {
      return '<div class="clb-empty">点左侧任意 Agent 节点，在这里看它负责的任务、' +
        "并发占用与执行结果。</div>";
    }
    var b = d.bucket(String(a.id || ""));
    var m = a.metrics || {};
    var rate = m.total ? Math.round((m.success_rate || 0) * 100) + "%" : "—";
    var isMaster = String(aid) === String((d.master && d.master.id) || "");
    var strengths = "";
    try {
      var meta = typeof a.meta === "string" ? JSON.parse(a.meta) : (a.meta || {});
      strengths = meta.strengths || "";
    } catch (e) { strengths = ""; }

    return [
      '<div class="clb-detail">',
      '  <div class="clb-d-head">',
      '    <span class="clb-w-ava lg">' +
      (agentIcon(a.name) ? '<img src="' + esc(agentIcon(a.name)) + '" alt="" />'
        : '<i class="mono">' + esc(monogram(a.name)) + "</i>") + "</span>",
      '    <div><b>' + esc(a.name) + "</b>",
      '      <small>' + esc(a.kind || "agent") + (isMaster ? " · 主 Agent" : " · Worker") + "</small></div>",
      "  </div>",
      strengths ? '<div class="clb-d-role">' + esc(strengths) + "</div>" : "",
      '  <div class="clb-d-grid">',
      "    <div><b>" + b.running.length + "/" + (Number(a.max_concurrency || 0) || "—") + "</b><span>并发</span></div>",
      "    <div><b>" + b.done + "/" + b.total + "</b><span>完成</span></div>",
      "    <div><b>" + esc(rate) + "</b><span>成功率</span></div>",
      "    <div><b>" + (b.tokens ? fmtTok(b.tokens) : "—") + "</b><span>Token</span></div>",
      "  </div>",
      '  <div class="clb-d-sec">名下任务（' + b.total + "）</div>",
      b.total
        ? '<div class="clb-d-tasks">' + b.tasks.map(function (t) {
          return '<button class="clb-d-task" data-task="' + esc(t.id) + '">' +
            '<i class="st ' + esc(String(t.status || "").toLowerCase().replace(/\s+/g, "-")) + '"></i>' +
            "<span>" + esc(t.title || t.id) + "</span>" +
            "<small>" + esc(t.status || "") + "</small></button>";
        }).join("") + "</div>"
        : '<div class="clb-empty sm">还没分到任务。</div>',
      "</div>",
    ].join("");
  }

  function steerMarkup(d) {
    // 与后端 steer.post 的口径对齐：只有「没主 Agent」和「草稿项目」不能发，
    // 已收尾项目也能追问（ask 不碰状态，task 会把项目拉回 Running，见 steer.py）。
    var disabled = !d.master || !d.projectStatus || d.projectStatus === "Draft";
    var why = !d.master ? "还没有主 Agent，无法对话"
      : d.projectStatus === "Draft" ? "草稿项目需先启动后再对话" : "";
    return [
      '<div class="clb-steer' + (disabled ? " disabled" : "") + '">',
      '  <span class="clb-steer-lead">给主 Agent 发消息</span>',
      '  <div class="clb-steer-modes" role="group" aria-label="对话模式">',
      '    <button type="button" class="clb-sm-btn' + (S.steerMode === "task" ? " active" : "") +
      '" data-steer-mode="task" title="派任务：主 Agent 会拆解、改派给 Worker，完成后生成新报告">派任务</button>',
      '    <button type="button" class="clb-sm-btn' + (S.steerMode === "ask" ? " active" : "") +
      '" data-steer-mode="ask" title="纯问答：只回答问题，不派新任务、不改项目状态">纯问答</button>',
      "  </div>",
      '  <input id="clbSteerInput" type="text" placeholder="' +
      esc(disabled ? why : (S.steerMode === "ask"
        ? "例如：这轮为什么先把高危接口交给 DeepSeek Harness？"
        : "例如：优先核验高危接口，并分派给空闲的 Worker")) + '"' +
      (disabled ? " disabled" : "") + " />",
      '  <button class="btn primary small" id="clbSteerSend"' + (disabled ? " disabled" : "") + ">发送</button>",
      "</div>",
    ].join("");
  }

  // ---------------------------------------------------------------- 绑定
  function bind(d) {
    var sel = $id("clbProject");
    if (sel) {
      sel.addEventListener("change", function (e) {
        var pid = e.target.value;
        STATE.projectId = pid;
        STATE.project = null;
        STATE.dag = null;
        S.selectedAgentId = "";
        S.events = [];
        S.eventsPid = "";
        S.chatMsgs = [];
        S.chatPid = "";
        loadProject(pid).then(function () { render(); }).catch(function (err) {
          toast("切换项目失败：" + (err.message || err), "err");
        });
      });
    }

    Array.prototype.forEach.call(document.querySelectorAll(".clb-seg-btn"), function (b) {
      b.addEventListener("click", function () {
        var next = b.getAttribute("data-layout");
        if (next === S.layout) return;
        S.layout = next;
        saveLayout(next);
        render();
      });
    });

    var rp = $id("clbReplay");
    if (rp) rp.addEventListener("click", function () { S.replaying ? stopReplay() : startReplay(); });
    var ps = $id("clbPause");
    if (ps) ps.addEventListener("click", function () {
      S.paused = !S.paused;
      if (S.paused) stopAnim();
      render();
    });
    var rf = $id("clbRefresh");
    if (rf) rf.addEventListener("click", function () {
      loadProject(d.pid).then(function () { render(); }).catch(function () { render(); });
    });

    Array.prototype.forEach.call(document.querySelectorAll(".clb-master, .clb-worker"), function (el) {
      el.addEventListener("click", function () {
        var aid = el.getAttribute("data-agent") || "";
        if (!aid) { location.hash = "#/agents"; return; }
        S.selectedAgentId = aid;
        S.panelTab = "detail";
        render();
      });
    });

    Array.prototype.forEach.call(document.querySelectorAll(".clb-tab"), function (t) {
      t.addEventListener("click", function () {
        S.panelTab = t.getAttribute("data-tab") || "stream";
        Array.prototype.forEach.call(document.querySelectorAll(".clb-tab"), function (x) {
          x.classList.toggle("active", x.getAttribute("data-tab") === S.panelTab);
        });
        paintSide(gather());
        if (S.panelTab === "chat") loadChat(currentPid(), true);
      });
    });

    // 模式切换要保住已输入的文字：切一下模式就把草稿清掉，输入体验很糟
    Array.prototype.forEach.call(document.querySelectorAll(".clb-sm-btn"), function (b) {
      b.addEventListener("click", function () {
        var next = b.getAttribute("data-steer-mode");
        if (!next || next === S.steerMode) return;
        S.steerMode = next;
        var typedEl = $id("clbSteerInput");
        var typed = typedEl ? typedEl.value : "";
        render();
        var again = $id("clbSteerInput");
        if (again) {
          if (typed) again.value = typed;
          again.focus();
        }
      });
    });

    var send = $id("clbSteerSend");
    var input = $id("clbSteerInput");
    if (send && input) {
      send.addEventListener("click", function () { sendSteer(d.pid, input); });
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") { e.preventDefault(); sendSteer(d.pid, input); }
      });
    }

    if (window.ResizeObserver) {
      try {
        if (S.ro) S.ro.disconnect();
        S.ro = new ResizeObserver(function () { drawBeams(gather()); });
        var st = $id(STAGE_ID);
        if (st) S.ro.observe(st);
      } catch (e) { /* 老浏览器忽略 */ }
    }
  }

  function bindStream(d) {
    Array.prototype.forEach.call(document.querySelectorAll(".clb-ev[data-task]"), function (el) {
      el.addEventListener("click", function () {
        if (typeof openTask === "function") openTask(el.getAttribute("data-task"));
      });
    });
  }

  function bindDetail(d) {
    Array.prototype.forEach.call(document.querySelectorAll(".clb-d-task[data-task]"), function (el) {
      el.addEventListener("click", function () {
        if (typeof openTask === "function") openTask(el.getAttribute("data-task"));
      });
    });
  }

  function sendSteer(pid, input) {
    var text = String(input.value || "").trim();
    if (!text) return;
    var btn = $id("clbSteerSend");
    if (btn) { btn.disabled = true; btn.textContent = "发送中…"; }
    // 后端只收 ask / task（见 backend/steer.py）—— 以前这里传 "guide"，每次都被 400 打回。
    var mode = S.steerMode === "ask" ? "ask" : "task";
    api("/api/projects/" + encodeURIComponent(pid) + "/steer", {
      method: "POST", body: { text: text, mode: mode },
    }).then(function () {
      input.value = "";
      // 发完直接切到对话页：用户要看的是「我问了什么、主 Agent 回了什么」
      S.panelTab = "chat";
      pushPulse({ workerId: "", dir: "out", label: mode === "ask" ? "提问已发送" : "指令已下达", tone: "steer" });
      toast(mode === "ask" ? "问题已发给主 Agent" : "指令已交给主 Agent 编排", "ok");
      S.eventsPid = "";
      return Promise.all([loadProject(pid), loadChat(pid, true), loadEvents(pid)]);
    }).then(function () {
      render();
    }).catch(function (err) {
      toast("发送失败：" + (err.message || err), "err");
    }).finally(function () {
      var b2 = $id("clbSteerSend");
      if (b2) { b2.disabled = false; b2.textContent = "发送"; }
    });
  }

  // ---------------------------------------------------------------- 光束
  function stageBox() {
    var st = $id(STAGE_ID);
    return st ? st.getBoundingClientRect() : null;
  }

  function centerIn(el, box) {
    var r = el.getBoundingClientRect();
    return { cx: r.left - box.left + r.width / 2, cy: r.top - box.top + r.height / 2, r: r };
  }

  function drawBeams(d) {
    var st = $id(STAGE_ID);
    var pathsG = $id("clbPaths");
    if (!st || !pathsG) return;
    var box = stageBox();
    var hub = st.querySelector(".clb-master");
    if (!hub) { pathsG.innerHTML = ""; S.beams = []; return; }
    var h = centerIn(hub, box);
    var cards = Array.prototype.slice.call(st.querySelectorAll(".clb-worker"));
    var svg = $id("clbSvg");
    if (svg) {
      svg.setAttribute("viewBox", "0 0 " + Math.round(box.width) + " " + Math.round(box.height));
    }
    var out = [];
    S.beams = [];
    cards.forEach(function (card, idx) {
      var w = centerIn(card, box);
      var wr = w.r;
      var hl = h.r;
      var d_, cls;
      var busy = card.getAttribute("data-st") === "busy" || card.getAttribute("data-st") === "approval";
      if (S.layout === "command") {
        var y1 = hl.bottom - box.top, y2 = wr.top - box.top;
        var x1 = h.cx, x2 = w.cx, mid = (y1 + y2) / 2;
        d_ = "M" + x1.toFixed(1) + "," + y1.toFixed(1) +
          " C" + x1.toFixed(1) + "," + mid.toFixed(1) + " " + x2.toFixed(1) + "," + mid.toFixed(1) +
          " " + x2.toFixed(1) + "," + y2.toFixed(1);
      } else {
        var leftSide = w.cx < h.cx;
        var sx = leftSide ? hl.left - box.left : hl.right - box.left;
        var ex = leftSide ? wr.right - box.left : wr.left - box.left;
        var cy = h.cy;
        // 控制点弯折幅度跟实际水平间距走：以前固定 60px 起步，
        // 间距只有十几像素时曲线会往回钩出小尖角，看起来像断掉的短线。
        var dx = Math.abs(sx - ex);
        var bend = Math.max(24, Math.min(dx * 0.48, 96));
        var c1 = leftSide ? sx - bend : sx + bend;
        var c2 = leftSide ? ex + bend : ex - bend;
        d_ = "M" + sx.toFixed(1) + "," + cy.toFixed(1) +
          " C" + c1.toFixed(1) + "," + cy.toFixed(1) + " " + c2.toFixed(1) + "," + w.cy.toFixed(1) +
          " " + ex.toFixed(1) + "," + w.cy.toFixed(1);
      }
      var stroke = busy ? "var(--run)" : "var(--line-3)";
      out.push('<path class="clb-beam' + (busy ? " live" : "") + '" d="' + d_ +
        '" fill="none" stroke="' + stroke + '" stroke-width="' + (busy ? 2.4 : 1.7) +
        '" stroke-linecap="round" opacity="' + (busy ? 0.9 : 0.68) + '"/>');
      S.beams.push({ workerId: card.getAttribute("data-agent"), d: d_, idx: idx, busy: busy });
    });
    pathsG.innerHTML = out.join("");
  }

  // 光束的 d 全是本文件自己拼的固定格式（M x,y C c1x,c1y c2x,c2y x,y），
  // 所以直接解出四个控制点算三次贝塞尔，不用往 DOM 里插临时 path 取样：
  // 每帧插/删节点会把布局树反复刷一遍，几十个脉冲时直接掉帧。
  var CURVE_RE = /^M\s*([-\d.]+),([-\d.]+)\s+C\s*([-\d.]+),([-\d.]+)\s+([-\d.]+),([-\d.]+)\s+([-\d.]+),([-\d.]+)$/;

  function curveOf(dStr) {
    var m = CURVE_RE.exec(String(dStr || "").replace(/\s+/g, " "));
    if (!m) return null;
    return {
      p0: [+m[1], +m[2]],
      p1: [+m[3], +m[4]],
      p2: [+m[5], +m[6]],
      p3: [+m[7], +m[8]],
    };
  }

  function pathPoint(dStr, t) {
    var c = curveOf(dStr);
    if (!c) return null;
    t = Math.max(0, Math.min(1, t));
    var u = 1 - t;
    var a = u * u * u, b = 3 * u * u * t, d2 = 3 * u * t * t, e = t * t * t;
    return {
      x: a * c.p0[0] + b * c.p1[0] + d2 * c.p2[0] + e * c.p3[0],
      y: a * c.p0[1] + b * c.p1[1] + d2 * c.p2[1] + e * c.p3[1],
    };
  }

  function pushPulse(opt) {
    if (S.paused || reducedMotion()) return;
    S.rr = (typeof S.rr === "number" ? S.rr + 1 : 0);
    S.pulses.push({
      id: "p" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
      workerId: opt.workerId || "",
      // 没解析出具体 Agent 的事件（如 system 角色）也要有光束可飞：轮询落到现有连线上
      idx: S.rr,
      dir: opt.dir || "out",
      label: opt.label || "",
      tone: opt.tone || (opt.dir === "in" ? "returns" : "dispatch"),
      startAt: performance.now(),
      dur: opt.dir === "in" ? 1250 : 1050,
    });
    if (S.pulses.length > 24) S.pulses.shift();
  }

  // 幂等：以前这里先 stopAnim() 再起表，而 render() 里每次都会调 startAnim()，
  // 于是「重播」刚排好的 setTimeout 会在下一帧（16ms 后）被 stopAnim 里的
  // clearReplayTimers() 全部清掉 —— 回放看着像完全没动。
  function startAnim() {
    if (S.paused || S.rafId) return;
    var loop = function (now) {
      if (STATE.route !== "collab") {
        clearReplayTimers();
        S.replaying = false;
        stopAnim();
        return;
      }
      if (now - S.lastPaint > 33) { S.lastPaint = now; stepAnim(now); }
      S.rafId = requestAnimationFrame(loop);
    };
    S.rafId = requestAnimationFrame(loop);
  }
  function stopAnim() {
    if (S.rafId) { cancelAnimationFrame(S.rafId); S.rafId = 0; }
    var layer = $id("clbPulseLayer");
    if (layer) layer.innerHTML = "";
    var bb = $id("clbBubbles");
    if (bb) bb.innerHTML = "";
    S.pulses = [];
  }

  function stepAnim(now) {
    var layer = $id("clbPulseLayer");
    var bub = $id("clbBubbles");
    if (!layer) return;
    var alive = [];
    var parts = [], bubbles = [];

    // 正在执行 / 待审批的连线：常亮环境光点，不必等 SSE 新事件也有“在动”的感知
    S.beams.forEach(function (bm) {
      if (!bm.busy) return;
      var at = ((now / 1900) + bm.idx * 0.27) % 1;
      var ap = pathPoint(bm.d, at);
      if (!ap) return;
      parts.push('<circle cx="' + ap.x.toFixed(1) + '" cy="' + ap.y.toFixed(1) +
        '" r="10" fill="var(--run)" opacity="0.16"/>');
      parts.push('<circle cx="' + ap.x.toFixed(1) + '" cy="' + ap.y.toFixed(1) +
        '" r="3.6" fill="var(--cyan)" opacity="0.9"/>');
    });
    S.pulses.forEach(function (p) {
      var k = (now - p.startAt) / p.dur;
      if (k >= 1) return;
      alive.push(p);
      var beam = null;
      for (var i = 0; i < S.beams.length; i++) {
        if (S.beams[i].workerId === p.workerId) { beam = S.beams[i]; break; }
      }
      if (!beam && S.beams.length) beam = S.beams[(p.idx || 0) % S.beams.length] || S.beams[0];
      if (!beam) return;
      var tt = p.dir === "in" ? 1 - k : k;
      var pt = pathPoint(beam.d, tt);
      if (!pt) return;
      var col = p.tone === "returns" ? "var(--ok)"
        : p.tone === "warn" ? "var(--warn)"
          : p.tone === "err" ? "var(--err)"
            : p.tone === "steer" ? "var(--violet)" : "var(--accent)";
      var fade = k < 0.12 ? k / 0.12 : (k > 0.82 ? (1 - k) / 0.18 : 1);
      parts.push('<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) +
        '" r="13" fill="' + col + '" opacity="' + (0.16 * fade).toFixed(3) + '"/>');
      parts.push('<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) +
        '" r="4.2" fill="' + col + '" opacity="' + (0.95 * fade).toFixed(3) + '"/>');
      if (p.label && k > 0.05 && k < 0.7) {
        bubbles.push('<span class="clb-bubble tone-' + p.tone +
          '" style="left:' + pt.x.toFixed(0) + "px;top:" + (pt.y - 12).toFixed(0) +
          "px;opacity:" + fade.toFixed(2) + '">' + esc(p.label) + "</span>");
      }
    });
    layer.innerHTML = parts.join("");
    if (bub) bub.innerHTML = bubbles.join("");
    S.pulses = alive;
  }

  // ---------------------------------------------------------------- 事件
  function loadEvents(pid) {
    if (S.eventsPid === pid && S.events.length) return Promise.resolve(S.events);
    return api("/api/projects/" + encodeURIComponent(pid) + "/events?limit=120")
      .then(function (data) {
        S.eventsPid = pid;
        S.events = ((data && data.events) || []).slice().reverse();
        paintSide(gather());
        return S.events;
      })
      .catch(function () { return []; });
  }

  function resolveWorker(evt, d) {
    var pl = evt.payload || {};
    var aid = String(pl.agent_id || pl.agentId || "");
    if (aid) return aid;
    var tid = String(evt.task_id || pl.task_id || "");
    if (tid && d) {
      var t = (d.tasks || []).filter(function (x) { return String(x.id) === tid; })[0];
      if (t) {
        var byId = taskAgentId(t);
        if (byId) return byId;
      }
    }
    var actor = String(evt.actor || "");
    if (d) {
      var hit = (d.workers || []).filter(function (w) { return String(w.name) === actor; })[0];
      if (hit) return String(hit.id || "");
    }
    return "";
  }

  function onEvent(evt) {
    if (!evt || !isCollabEvent(evt.type)) return;
    var d = gather();
    if (!d.pid) return;
    S.events.unshift(evt);
    if (S.events.length > 400) S.events.pop();

    var meta = eventMeta(evt);
    var wid = resolveWorker(evt, d);
    var tone = meta.tone;
    var dir = tone === "returns" ? "in" : "out";
    pushPulse({
      workerId: wid,
      dir: dir,
      tone: tone,
      label: shortLabel(evt),
    });

    // 只有在实时指挥流标签页才重绘列表，避免打断「节点详情」的阅读
    if (S.panelTab === "stream") paintSide(d);
    // 对话 / 归传类事件一落地就拉一次会话：主 Agent 刚回复的那一句要立刻出现
    if (String(evt.type).indexOf("chat.") === 0 || evt.type === "task.completed") {
      loadChat(d.pid, true);
    }
    if (S.layout && S.beams.length === 0) drawBeams(d);
  }

  function shortLabel(evt) {
    var pl = evt.payload || {};
    var t = String(evt.type || "");
    var name = pl.title || pl.task || pl.child_title || "";
    if (t === "plan.assignment") return "派发分工";
    if (t === "task.assigned") return name ? "派发 · " + clip(name, 12) : "派发任务";
    if (t === "task.claimed") return "已认领";
    if (t === "task.running") return "开始执行";
    if (t === "task.completed") return "回传结果";
    if (t === "task.failed") return "执行失败";
    if (t === "task.waiting_approval") return "等待审批";
    if (t === "orch.child_created") return "派生子任务";
    if (t === "orch.children_returned") return "子任务汇总";
    if (t === "chat.steer") return "人工引导";
    if (t === "report.generated") return "报告入库";
    return clip(evt.message || evt.type, 14);
  }
  function clip(s, n) {
    s = String(s || "");
    return s.length > n ? s.slice(0, n) + "…" : s;
  }

  // ---------------------------------------------------------------- 回放
  function startReplay() {
    clearReplayTimers();
    var d = gather();
    var rows = S.events.filter(function (e) { return isCollabEvent(e.type); }).slice().reverse();
    if (!rows.length) { toast("还没有可回放的协同事件", "warn"); return; }
    S.replaying = true;
    S.paused = false;
    render();
    rows.forEach(function (e, i) {
      // 留 80ms 给 render() 里的 requestAnimationFrame 先完成 drawBeams()，
      // 否则第一颗脉冲落地时 S.beams 还是空的，会静默丢弃。
      var delay = 80 + i * 620;
      var tid = window.setTimeout(function () {
        var meta = eventMeta(e);
        pushPulse({
          workerId: resolveWorker(e, gather()),
          dir: meta.tone === "returns" ? "in" : "out",
          tone: meta.tone,
          label: shortLabel(e),
        });
      }, delay);
      S.replayTimers.push(tid);
    });
    var done = window.setTimeout(function () {
      S.replaying = false;
      render();
      toast("协同回放结束", "ok");
    }, 80 + rows.length * 620 + 500);
    S.replayTimers.push(done);
  }
  function stopReplay() {
    clearReplayTimers();
    S.replaying = false;
    render();
  }
  function clearReplayTimers() {
    S.replayTimers.forEach(function (t) { clearTimeout(t); });
    S.replayTimers = [];
  }

  // ---------------------------------------------------------------- 对外
  window.CollabStage = {
    render: render,
    tick: function () {
      // SSE 刷新走这里：只补数据与重画，不重建 DOM（避免中断点击/滚动）
      var d = gather();
      var st = $id(STAGE_ID);
      if (!st) { render(); return; }
      drawBeams(d);
      if (S.panelTab === "stream") paintSide(d);
      if (S.panelTab === "chat") loadChat(d.pid, true);
      if (!S.rafId && !S.paused) startAnim();
    },
    onEvent: onEvent,
  };

  // 离开本页时停表：路由切换后 requestAnimationFrame 仍在跑会白烧 CPU
  window.addEventListener("hashchange", function () {
    if (STATE.route !== "collab") {
      clearReplayTimers();
      S.replaying = false;
      stopAnim();
    }
  });
})();
