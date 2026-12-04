"""零成本验收：纯本地构造提示词，0 次 LLM 调用，验证优化生效且不降能力。

背景：2026-11-17 对提示词做了若干 token 优化（JSON 示例瘦身、研判段压缩、
经验脏数据过滤、输出/上下文预算量化）。这些改动必须满足两条：
  1. 优化确实生效（长度下降、脏数据被挡）；
  2. 能力不降级（关键约束、职责契约、为什么派给我 一个不少）。

本文件用合成数据走 build_prompt / build_prompt(plan)，完全不碰网络、不调模型，
可以在 CI 里随便跑，成本永远 ¥0。真实数据的验收由脚本手工跑，不放进单测
（测试环境的数据目录是隔离的临时目录）。
"""
from __future__ import annotations

import json
import re
import unittest
from unittest.mock import patch

from backend.master import agent_plan
from tools.bridge_agent import build_prompt

from . import ROOT  # noqa: F401 - 确保 tests/__init__.py 的临时目录先生效


# ------ 合成数据 ------

def _agents():
    return [
        {"id": "wk_master", "name": "DeepSeek Harness", "role": "master",
         "status": "online", "meta": {"accept": ["read", "write", "exec"],
                                      "strengths": "通用命令执行主力"},
         "max_concurrency": 4, "endpoint": "cli://dsh"},
        {"id": "wk_code", "name": "Claude Code", "role": "worker",
         "status": "online", "meta": {"accept": ["read", "write"],
                                      "strengths": "静态审读与证据整理"},
         "max_concurrency": 3, "endpoint": "cli://claude"},
    ]


def _project():
    return {"id": "pj_zero", "name": "零成本验收",
            "goal": "对 example.com 做授权安全评估，范围只限指纹识别与响应头审计，不做注入类测试",
            "targets": ["https://example.com"], "roe": ""}


def _assessment():
    return [
        {"name": "DeepSeek Harness",
         "assessment": "本机主 Agent，能编排命令、执行真实 HTTP/TCP 请求并把证据落盘。外部情报定位为通用 harness：最适合暴露面探测、认证测试与输入类漏洞验证，但不自带漏洞库。" + "补充说明" * 40},
        {"name": "Claude Code",
         "assessment": "代码库级静态审读，能理解前端产物与压缩 JS。外部情报说它最适合静态审读，不适合暴露面探测与输入类漏洞验证。" + "补充说明" * 40},
    ]


def _job():
    payload = {
        "plan_analysis": "目标是窄范围评估，只需指纹与响应头两条线，按 lane 分区并行。",
        "match_reason": "这一步交给 DeepSeek Harness，因为它有 exec 边界能发只读请求。",
        "agent_assessment": _assessment(),
        "hint": "只读",
    }
    return {
        "execution_id": "ex_zero_cost",
        "project": _project(),
        "task": {
            "id": "tk_zero", "title": "被动指纹采集",
            "description": "通过首页与静态资源识别 Web 服务器与框架版本，给出置信度与证据。",
            "capability": "recon", "risk": "passive", "payload": payload,
            "objective": "识别技术栈与版本", "deliverable": "指纹清单",
            "acceptance": "每项带证据与置信度", "constraints": ["只做只读 GET/HEAD"],
        },
        "context": {},
    }


# ------ 执行提示词 ------

class TestExecPromptOptimizations(unittest.TestCase):
    """执行提示词：优化生效 + 能力字段一个不少。"""

    def setUp(self):
        self.text = build_prompt(_job())["text"]

    def test_assessment_compacted_but_core_kept(self):
        # 旧版会把整份研判（每条 200+ 字）原样塞进去；现在每条压到 90 字
        self.assertIn("【能力研判摘要", self.text)
        self.assertNotIn("【主 Agent 对各执行者的能力研判】", self.text)
        self.assertIn("最适合", self.text)
        self.assertIn("不适合", self.text)
        # 每条研判压到 ~90 字，两条加起来不该超过 260 字（含标题行）
        import re as _re
        m = _re.search(r"【能力研判摘要[^】]*】\n(.*?)(?=\n附加参数|$)", self.text, _re.S)
        self.assertIsNotNone(m)
        self.assertLess(len(m.group(1)), 260, "研判段应当被压缩")

    def test_cost_budgets_present(self):
        self.assertIn("3000 字", self.text)
        self.assertIn("head -c 4000", self.text)
        self.assertIn("不整段重贴", self.text)

    def test_capability_contract_intact(self):
        """优化不能砍掉任何职责契约字段。"""
        for key in ("结论必须可复核", "【主 Agent 的任务整体分析】",
                    "【为什么这一步交给你】", "交付物", "验收标准",
                    "授权范围", "只做授权范围内的事"):
            self.assertIn(key, self.text, f"能力契约缺失：{key}")

    def test_payload_extras_survive(self):
        # 研判压缩不能把其它 payload 字段一起吞掉
        self.assertIn("附加参数", self.text)
        self.assertIn("只读", self.text)

    def test_no_error_log_contamination(self):
        self.assertNotIn("Command exited with code", self.text)
        self.assertNotIn("HCS_E_SERVICE_NOT_AVAILABLE", self.text)


# ------ 规划提示词 ------

class TestPlanPromptOptimizations(unittest.TestCase):
    """规划提示词：JSON 示例瘦身但关键约束全在。"""

    def setUp(self):
        # 别的测试会切到非自由模式（PLAN_SPEC），本用例的约束清单针对
        # 自由模式（PLAN_SPEC_FREEDOM）。显式设定并在 tearDown 恢复，
        # 否则全量跑时依赖执行顺序，单跑却总是绿的。
        from backend import db
        self._old_freedom = db.get_setting("agent.freedom", "true")
        db.set_setting("agent.freedom", "true")
        agents = _agents()
        roster = agent_plan.describe_roster(agents, "wk_master")
        self.text = agent_plan.build_prompt(_project(), roster)

    def tearDown(self):
        from backend import db
        db.set_setting("agent.freedom", self._old_freedom)

    def test_spec_compact(self):
        self.assertLess(len(agent_plan.PLAN_SPEC_FREEDOM), 4000,
                        "JSON 示例又膨胀回长篇说明了")

    def test_all_plan_constraints_present(self):
        for key in ("## 本次委托", "## 可指派名单", "goal_analysis", "coverage",
                    "方案由目标推导", "目标点名的项 = 必做项",
                    "写不出「为什么不做」", "外部能力情报",
                    "别把同类活全压给一个终端", "优先并行",
                    "执行细节归执行者", "你自己也是执行者"):
            self.assertIn(key, self.text, f"规划约束缺失：{key}")

    def test_roster_includes_master(self):
        # 主 Agent 必须在花名册里，否则它没法给自己派活
        self.assertIn("DeepSeek Harness（你自己）", self.text)
        self.assertIn("Claude Code", self.text)


# ------ 经验库卫生 ------

class TestExperienceHygieneZeroCost(unittest.TestCase):
    """历史经验不能把工具报错原文喂给主 Agent。"""

    def test_junk_filtered(self):
        fake = [
            {"title": "好经验", "content": "识别到旧版框架要先确认版本再匹配 CVE"},
            {"title": "脏数据", "content": "Command exited with code 1\nHCS_E_SERVICE_NOT_AVAILABLE"},
            {"title": "堆栈", "content": "Traceback (most recent call last): ..."},
        ]
        with patch("backend.memory.retrieve", return_value=fake):
            out = agent_plan._experience_hints("pj_zero", "目标")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "好经验")


class TestFlowLayoutDensity(unittest.TestCase):
    """流程图布局：任务多时必须换行，并且有缩放控制。

    2026-11-17 实测：22 个任务时 L1 有 13 个平行任务一字排开，
    viewBox 宽到 2942px（画布 1180），右边全被裁、主 Agent 节点看不到。
    改成每行最多 6 个后压到 1388px，整图可见。
    """

    def test_flow_js_wraps_rows(self):
        js = (ROOT / "frontend" / "flow.js").read_text(encoding="utf-8")
        self.assertIn("const PER_ROW = ", js)
        import re as _re
        m = _re.search(r"const PER_ROW = (\d+)", js)
        self.assertIsNotNone(m)
        self.assertLessEqual(int(m.group(1)), 8, "每行列数过多会让图再次超宽")

    def test_flow_js_has_zoom_controls(self):
        js = (ROOT / "frontend" / "flow.js").read_text(encoding="utf-8")
        for el in ('id="tfZoomIn"', 'id="tfZoomOut"', 'id="tfZoomFit"',
                   'id="tfZoomPct"'):
            self.assertIn(el, js, el)
        self.assertIn("ctrlKey", js)


class TestBoardAggListHeight(unittest.TestCase):
    """整合列不能限高，否则连线对不上自己的行。

    2026-11-17 实测：.agg-list 原为 max-height:46vh + overflow:auto，
    22 个任务时后 7 行滚出可视区，画连线时找不到对应行、退化连到整卡中心，
    视觉上就是「所有线挤成一股、对不上」。
    """

    def test_agg_list_not_height_capped(self):
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        import re as _re
        m = _re.search(r"\.agg-list\s*\{[^}]*\}", css)
        self.assertIsNotNone(m, "找不到 .agg-list 规则")
        block = m.group(0)
        self.assertNotIn("max-height", block,
                         "整合列限高会让连线找不到自己的行")
        self.assertNotIn("overflow-y: auto", block)


class TestTaskDeleteUI(unittest.TestCase):
    """任务卡删除按钮：必须只对终态任务显示，且不会误触发 openTask。"""

    def test_delete_button_wired(self):
        js = (ROOT / "frontend" / "app-reports.js").read_text(encoding="utf-8")
        self.assertIn('class="node-del"', js)
        self.assertIn('actAttr("askDeleteTask"', js)
        # 状态闸门：只给终态任务显示按钮
        self.assertIn('"Completed", "Failed", "Cancelled", "Partially Completed"', js)

    def test_delete_actions_registered(self):
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("askDeleteTask, deleteTask", core)
        self.assertIn("trash:", core, "trash 图标必须在 ICONS 表里，否则按钮是空的")

    def test_delete_api_wired(self):
        api_py = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('@route("DELETE", r"/api/tasks/([\\w\\-]+)")', api_py)


class TestMcpUiReachable(unittest.TestCase):
    """MCP 网关界面必须可达 —— 2026-11-18 发现渲染函数写好了但没 tab 入口。

    这类「孤儿界面」最难查：代码在、测试在、API 在，用户就是打不开。
    所以护栏钉的是「tab 注册 + 渲染分发」两处都在，缺一就fail。
    """

    def test_mcp_and_schedules_tabs_registered(self):
        js = (ROOT / "frontend" / "app-settings.js").read_text(encoding="utf-8")
        self.assertIn('["integrations", "MCP 与终端"]', js,
                      "MCP tab 没有注册到设置页")

    def test_panes_dispatched(self):
        js = (ROOT / "frontend" / "app-settings.js").read_text(encoding="utf-8")
        self.assertIn('renderIntegrationsPane(pane)', js)
        self.assertNotIn('renderSchedulesPane', js, "定时任务已删除，不该残留界面代码")

    def test_mcp_form_supports_stdio(self):
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn('id="mcp-transport"', js)
        self.assertIn('id="mcp-command"', js)
        self.assertIn('body.command = command', js)
        self.assertNotIn("stdio 型 server 需要先用桥转成 HTTP", js,
                         "后端早就支持 stdio 了，别再说需要转 HTTP")


class TestBridgeLauncherRuntime(unittest.TestCase):
    """启动器的两个打印函数必须真能跑 —— 2026-11-19 踩坑：

    昨天用全局替换把 CLEAR_EOL 加到了 print_preflight 的 print 里，
    但变量只定义在 render() 内。py_compile 过了，实跑才 NameError。
    护栏直接 import 并调用两个函数，专抓这类「编译过、运行炸」。
    """

    def test_print_preflight_runs(self):
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import start_bridges as sb
        rows = [{"ok": True, "label": "Python", "detail": "3.13", "hint": ""}]
        self.assertTrue(sb.print_preflight(rows))

    def test_render_runs(self):
        import io
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import start_bridges as sb

        class FakeB:
            name = "test"
            alive = True
            next_start = 0

            def state_of(self, workers):
                # 2026-12-03 起 render 按 Worker 心跳判定在线，替身要跟真 Bridge 同接口
                return sb.c("在线", sb.GREEN)

            def uptime(self):
                return "1m00s"

        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            sb.render("http://127.0.0.1:8000", [FakeB()], True)
        finally:
            sys.stdout = old
        self.assertEqual(len(buf.getvalue().splitlines()), 5, "render 应输出 4+N 行（N=桥数）")


class TestAssetsSidebarView(unittest.TestCase):
    """资产与发现：左侧栏全页入口 + 项目选择器，同时保留项目内弹窗。"""

    def test_sidebar_entry_and_route(self):
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="#/assets"', html, "侧栏缺少资产与发现入口")
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        self.assertIn("assets: renderAssets", boot, "路由未注册")

    def test_project_picker_and_reuse(self):
        js = (ROOT / "frontend" / "app-reports.js").read_text(encoding="utf-8")
        self.assertIn('id="assetProj"', js, "缺少项目选择下拉")
        self.assertIn("function assetsBodyHtml()", js, "全页视图应复用弹窗主体")
        self.assertIn("function switchAssetsProject(", js)
        # 项目内弹窗入口必须保留
        self.assertIn("function openAssets(", js)
        self.assertIn("function renderAssetsModal()", js)
        # 交互按视图分流，不能在全页里又弹一个框
        self.assertIn("STATE.route === \"assets\"", js)


class TestCreateProjectCredentialsUI(unittest.TestCase):
    """新建项目的选填凭据区：字段存在 + 成对校验 + 随创建请求送出。"""

    def test_form_fields(self):
        js = (ROOT / "frontend" / "app-modals.js").read_text(encoding="utf-8")
        for fid in ("np-user", "np-pass", "np-login-url"):
            self.assertIn(f'id="{fid}"', js, f"新建项目缺少 {fid}")
        self.assertIn('用户名和密码要一起填', js, "缺半套凭据应拦截")

    def test_credentials_sent_on_create(self):
        js = (ROOT / "frontend" / "app-modals.js").read_text(encoding="utf-8")
        self.assertIn("body.credentials = {", js)
        # 留空就不传这个字段
        self.assertIn("if (user && pass)", js)


class TestRouteTitlesComplete(unittest.TestCase):
    """每个 VIEWS 路由都要有 TITLES，否则头部显示「控制中心」这种兜底文案。"""

    def test_all_views_have_titles(self):
        import re as _re
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        m1 = _re.search(r"const VIEWS = \{(.*?)\n\};", boot, _re.S)
        m2 = _re.search(r"const TITLES = \{(.*?)\n\};", core, _re.S)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        views = set(_re.findall(r"^\s+(\w+):", m1.group(1), _re.M))
        titles = set(_re.findall(r"^\s+(\w+):", m2.group(1), _re.M))
        missing = views - titles
        self.assertFalse(missing, f"这些路由缺 TITLES: {missing}")


class TestMcpSidebarView(unittest.TestCase):
    """MCP 左侧栏：一个 server 一卡 + 工具折叠 + 刷新分流。"""

    def test_route_and_entry(self):
        import re as _re
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="#/mcp"', html, "侧栏缺 MCP 入口")
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        self.assertIn("mcp: renderMcpPage", boot, "MCP 路由未注册")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn('mcp: ["外部工具"', core, "MCP 缺标题")

    def test_card_and_collapse(self):
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn("function mcpServerCard(", js, "缺 server 卡片渲染")
        self.assertIn("MCP_EXPANDED", js, "缺折叠状态记忆")
        self.assertIn("function toggleMcpCard(", js, "缺折叠动作")
        # 工具默认收起：只有展开时才渲染 mcp-tools
        self.assertIn("${open ? `<div class=\"mcp-tools\">", js)
        # 刷新分流：全页与设置页不能互相覆盖
        self.assertIn("function refreshMcpView()", js)
        self.assertIn("renderMcpPage()", js)
        # 添加入口：全页视图自己就有表单，不该让用户跑去系统设置
        self.assertIn("function mcpAddFormHtml()", js)
        self.assertIn("接入新 Server", js)
        self.assertIn("${mcpAddFormHtml()}", js)
        self.assertIn("await refreshMcpView()", js, "添加后要按当前视图刷新")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("toggleMcpCard", core, "折叠动作未注册")


class TestProjectMcpPickerUI(unittest.TestCase):
    """新建项目的 MCP Server 勾选：按 Server 勾选 + 随创建请求送出。"""

    def test_picker_wired(self):
        js = (ROOT / "frontend" / "app-modals.js").read_text(encoding="utf-8")
        self.assertIn("function loadProjectMcpChoices()", js)
        self.assertIn('class="np-mcp-check"', js)
        self.assertIn("按 Server 勾选", js)
        self.assertIn("mcp_servers: mcpServers", js, "勾选结果要随创建请求送出")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".np-mcp-list", css)

    def test_prompt_hook(self):
        js = (ROOT / "backend" / "master" / "agent_plan.py").read_text(encoding="utf-8")
        self.assertIn("def _project_mcp_tools(", js)
        self.assertIn("_project_mcp_tools(project)", js, "规划提示词要注入勾选的 MCP 工具")


class TestMcpAllowAll(unittest.TestCase):
    """放行全部：一键放开所有工具（含高危），但要点名确认。"""

    def test_allow_all_wired(self):
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn("function allowAllMcpTools(sname)", js)
        self.assertIn("http_fuzz", js, "确认框要点名主动攻击工具")
        self.assertIn("放行实用工具", js)
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("allowAllMcpTools", core, "动作未注册")

    def test_practical_excludes_noise(self):
        """实用全集要含危险攻击工具，但排除元操作/配置/日志噪音。"""
        from backend import mcp
        self.assertIn("http_fuzz", mcp.PRACTICAL_TOOL_ALLOWLIST)
        self.assertIn("intruder_send", mcp.PRACTICAL_TOOL_ALLOWLIST)
        self.assertIn("scanner_start_audit", mcp.PRACTICAL_TOOL_ALLOWLIST)
        for noise in ("burp_shutdown", "util_shell_execute", "events_get",
                      "bcheck_create", "config_proxy_listener_add", "log_message",
                      "persistence_store", "preference_get"):
            self.assertNotIn(noise, mcp.PRACTICAL_TOOL_ALLOWLIST, f"{noise} 是噪音，不该放行")
        self.assertTrue(mcp.DEFAULT_TOOL_ALLOWLIST <= mcp.PRACTICAL_TOOL_ALLOWLIST)

    def test_allowlist_override(self):
        """自定义白名单要能覆盖默认，且危险工具也能进。"""
        from backend import db, mcp
        db.init_db()
        key = mcp.ALLOWLIST_SETTING
        old = db.get_setting(key, "")
        try:
            db.set_setting(key, json.dumps(["burp_shutdown", "proxy_history"]))
            got = mcp.allowed_tools([
                {"name": "burp_shutdown"}, {"name": "proxy_history"},
                {"name": "http_fuzz"},
            ])
            self.assertEqual([t["name"] for t in got], ["burp_shutdown", "proxy_history"])
        finally:
            db.set_setting(key, old)


class TestMcpAllowInsideCard(unittest.TestCase):
    """白名单编辑区在 Server 卡内、默认收起（不再是独立卡片）。"""

    def test_allow_inside_card(self):
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn("function mcpAllowHtml(allow, srv)", js)
        self.assertIn("function toggleMcpAllow(sid)", js)
        self.assertIn("MCP_ALLOW_SID", js, "同时只展开一张卡")
        self.assertIn("${allowOpen ? mcpAllowHtml(mine, s) : \"\"}", js, "白名单在卡内且默认收起")
        self.assertIn("mcpServerCard(srv, allow)", js, "allow 要传给卡片")
        # 独立白名单卡应删掉
        self.assertNotIn("<h3>工具白名单</h3>", js)
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("toggleMcpAllow", core)

    def test_allow_note_says_visibility_not_disable(self):
        """说明文案必须讲清「白名单 = 可见性，不是禁用」。

        用户看到「主 Agent 只会看到白名单内的工具」后第一反应是「所以其余不给
        Agent 用了？」—— 说明这句话本身有歧义。这里把三层意思钉死：
        ① 只影响规划提示词里的工具清单；② 不在清单 ≠ 禁用；③ 仍受策略约束。
        """
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn("不是禁用开关", js, "要直说白名单不是禁用开关")
        self.assertIn("主 Agent 规划时能看见哪些工具名", js, "要说清只影响规划可见性")
        self.assertIn("没被禁用", js, "要说明不在清单的工具仍可手动调用")
        self.assertIn("仍要过黑名单", js, "要说明手动调用也走策略层")
        # 旧文案有歧义，别再回来
        self.assertNotIn("主 Agent 只会看到白名单内的工具", js)

    def test_allowlist_only_filters_prompt_not_execution(self):
        """白名单只作用于规划提示词；执行链（runtimes.mcp 调用）不查白名单。

        这条不是「应该如此」，而是锁住当前设计：如果哪天有人把白名单接进
        runtimes.execute 当硬闸门，这里会失败，逼他显式改测试 + 改文案。
        """
        plan = (ROOT / "backend" / "master" / "agent_plan.py").read_text(encoding="utf-8")
        self.assertIn("mcp.allowed_tools(", plan)
        runtimes = (ROOT / "backend" / "runtimes.py").read_text(encoding="utf-8")
        seg = runtimes.split('capability.startswith("mcp:")', 1)[-1][:600]
        self.assertIn("mcp.call(", seg)
        self.assertNotIn("allowed_tools", seg, "执行链不按白名单拦截（白名单是可见性，不是权限）")


class TestMcpReachesAgent(unittest.TestCase):
    """MCP 到底能不能被 Agent 用上 —— 2026-11-19 用户追问「为什么不让 agent 调用」。

    查下来是两处断点，两条都锁住：
      ① 老项目 mcp_servers 为空 → 规划提示词一个字都不提 → 得能改回来；
      ② 拉取型终端（dsh/claude/pi）手里没有 MCP 客户端 → mcp: 任务不能丢给 CLI。
    """

    def test_project_can_change_mcp_servers(self):
        api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn(r'/api/projects/([\w\-]+)/mcp-servers', api_src)
        self.assertIn("def api_project_mcp_servers", api_src)
        self.assertIn("def api_update_project_mcp_servers", api_src)
        self.assertIn("effective", api_src, "要告诉前端「下次规划生效」")
        # 前端入口：授权与规则卡里能点开
        board = (ROOT / "frontend" / "app-board.js").read_text(encoding="utf-8")
        self.assertIn("mcpAuthModal", board)
        self.assertIn('act: ["mcpAuthModal", [p.id]]', board)
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("mcpAuthModal", core, "动作未注册")
        self.assertIn("saveProjectMcp", core)

    def test_bridge_proxies_mcp_instead_of_cli(self):
        """桥遇到 mcp: 任务必须走平台代调，不启 CLI。"""
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn("def _run_mcp_job", src)
        self.assertIn('cap.startswith("mcp:")', src.replace("_cap", "cap"),
                      "桥要识别 mcp: 前缀")
        seg = src.split("def _run_and_report", 1)[-1][:600]
        self.assertIn("_run_mcp_job", seg, "mcp 任务要分流到代调")
        self.assertIn("run_job(", seg, "非 mcp 任务仍走 CLI")
        # 代调走能力名接口，而不是需要 server id 的 /api/mcp/<id>/call
        self.assertIn('"/api/mcp/call"', src)

    def test_platform_exposes_capability_call(self):
        api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn("def api_mcp_call_capability", api_src)
        self.assertIn("mcp.parse_capability(cap)", api_src, "要校验 mcp:<server>:<tool>")
        from backend import mcp
        self.assertEqual(mcp.parse_capability("mcp:burp:proxy_history"),
                         ("burp", "proxy_history"))
        self.assertIsNone(mcp.parse_capability("mcp:burp"))

    def test_mcp_calls_carry_task_id_for_trace(self):
        """MCP 调用要能归因到任务，否则 traffic_log 对这整条通路都是空白。

        2026-11-19 之前 traffic_log 恒为 0：平台只在 runtimes._fetch 里留痕，
        而拉取型终端的 Burp 操作走的是 /api/mcp/call（MCP RPC，不经过 _fetch）。
        """
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        # ① 桥代调：自己拼 body，必须带 task_id
        self.assertIn('"task_id": task.get("id") or ""', src)
        # ② Agent 主动调：curl 模板里要带任务 id，且说明不能删
        self.assertIn('"task_id":"', src, "curl 模板缺 task_id，Agent 调的每一步都不进证据链")
        self.assertIn("task_id` 别删", src)
        api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn("def _mcp_trace_for", api_src)
        self.assertIn("traffic.set_context(**trace)", api_src)
        self.assertIn("traffic.clear_context()", api_src, "线程复用，上下文必须清掉")
        mcp_src = (ROOT / "backend" / "mcp.py").read_text(encoding="utf-8")
        self.assertIn("traffic.record_from_context", mcp_src)
        self.assertIn('url=f"mcp://{server_name}/{tool}"', mcp_src)

    def test_prompt_survives_disconnected_server(self):
        """Server 连不上时不能静默返回空。

        2026-11-19 用户原话「勾选 burp 后 agent 会连接 burp 改包发包」，
        但实测提示词长度是 0：Burp 没开 → 刷新失败把 tools 清空 →
        `_project_mcp_tools` 直接 return "" → 主 Agent 以为没授权。
        这条锁住「用白名单兜底 + 说明连接状态」。
        """
        from backend import db, mcp as mcp_mod
        from backend.master.agent_plan import _project_mcp_tools

        sid, sname = "ms_offline_test", "tsrvoff"
        db.init_db()
        db.x("DELETE FROM mcp_servers WHERE id=?", (sid,))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, sname, "http://127.0.0.1:1/", "{}", 1, "[]",
             "失败：SSE 会话已断开", db.now(), "sse", "", "[]"),
        )
        try:
            out = _project_mcp_tools({"id": "x", "mcp_servers": [sname]})
            self.assertTrue(out, "连不上也要给出登记过的工具名，否则等于没授权")
            self.assertIn(f"mcp:{sname}:", out)
            self.assertIn("连不上", out, "要说清是连接问题，不是工具不存在")
            self.assertIn("不是工具不存在", out)
            # 发包/改包的核心工具必须在兜底清单里
            self.assertIn("http_send_request", out)
            self.assertIn("repeater_send", out)
        finally:
            db.x("DELETE FROM mcp_servers WHERE id=?", (sid,))

    def test_prompt_teaches_change_and_send(self):
        """执行端要拿到「取原始报文 → 改 → 重放」的链路，以及查 schema 的入口。"""
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn("/api/mcp/tools?server=", src)
        self.assertIn("inputSchema", src)
        for step in ("proxy_history", "改字段", "repeater_send", "http_send_request"):
            self.assertIn(step, src, f"改包流程缺 {step}")
        self.assertIn("不要编造回包", src, "连不上时不能让模型编造结果")

    def test_health_loop_only_touches_offline(self):
        """自愈只重刷「工具列表为空」的 Server，别对正常 Server 反复建 SSE 连接。"""
        from unittest.mock import patch
        from backend import db, mcp as mcp_mod

        db.init_db()
        rows = {"ms_ok_test": ("tsrvok", db.jdumps([{"name": "echo", "schema": {}}])),
                "ms_dead_test": ("tsrvdead", "[]")}
        for sid in rows:
            db.x("DELETE FROM mcp_servers WHERE id=?", (sid,))
            db.insert(
                "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
                " values(?,?,?,?,?,?,?,?,?,?,?)",
                (sid, rows[sid][0], "http://127.0.0.1:1/", "{}", 1, rows[sid][1],
                 "正常", db.now(), "sse", "", "[]"),
            )
        called: list[str] = []

        def fake_refresh(server_id):
            called.append(server_id)
            return {"id": server_id, "tools": []}

        try:
            with patch.object(mcp_mod, "refresh", side_effect=fake_refresh):
                mcp_mod.health_scan_once()
            self.assertIn("ms_dead_test", called, "掉线的要重试")
            self.assertNotIn("ms_ok_test", called, "正常的别碰")
        finally:
            for sid in rows:
                db.x("DELETE FROM mcp_servers WHERE id=?", (sid,))


    def test_prompt_cap_covers_allowlist(self):
        """提示词的工具上限必须覆盖白名单，否则「勾了却看不见」。

        2026-11-19 实测：上限写死 `tools[:30]`，白名单 41 个 —— 第 31 个往后
        （project_info / analyze_* 全系列）Agent 完全不知道存在，用户勾了 burp
        却发现有些工具用不了，会以为平台没放行。
        """
        from backend import mcp
        from backend.master import agent_plan
        self.assertGreaterEqual(agent_plan.MCP_PROMPT_TOOL_CAP,
                                len(mcp.DEFAULT_TOOL_ALLOWLIST))
        self.assertGreaterEqual(agent_plan.MCP_PROMPT_TOOL_CAP,
                                len(mcp.PRACTICAL_TOOL_ALLOWLIST))
        src = (ROOT / "backend" / "master" / "agent_plan.py").read_text(encoding="utf-8")
        self.assertNotIn("tools[:30]", src, "别再写死 30")


    def test_executor_prompt_teaches_burp_calls(self):
        """执行端提示词要给「怎么调 Burp」，而不是指望终端自带 MCP 客户端。

        2026-11-19 实测：Claude Code 2.1.325 连 BurpMCP-Ultra 的 SSE 一直
        `Error POSTing to endpoint (HTTP 404)`，带不带尾斜杠都一样。所以改用
        「任务提示词里给 curl 调用方式」—— 任何终端都能在任务中间反复调，
        且仍然过平台的黑名单/限速/审计。
        """
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn("def _mcp_call_block(", src)
        self.assertIn("def _mcp_project_tools(", src)
        self.assertIn("build_prompt(job, base)", src, "run_job 要把 base 传下去")
        # 截到「下一个顶层定义」为止，而不是写死字符数：这里按 6000 字符截过，
        # 后来 steer 分支加了汇总轮，函数变长把那一行挤到范围外，测试就假失败了 ——
        # 断言的是「build_prompt 里拼了这段」，不是「它出现在第 6000 个字符以内」。
        seg = src.split("def build_prompt", 1)[-1]
        nxt = re.search(r"(?m)^(?:def |class |@)", seg[1:])
        if nxt:
            seg = seg[: nxt.start() + 1]
        self.assertIn("_mcp_call_block(job, base)", seg, "提示词里要拼接这段")
        # 本机有代理，不绕开会拿到 502，Agent 会误判成平台不支持 MCP
        self.assertIn("--noproxy", src)
        # 项目没勾就一个字都不加（不能给每个任务白涨 token）
        self.assertIn('if not isinstance(servers, list) or not servers:', src)


class TestPerServerAllowlist(unittest.TestCase):
    """白名单按 Server 分开存（2026-11-19）。

    之前只有一份全局设置：在 burp 卡里改，其它 Server 的可见清单跟着变。
    现在存 `mcp.tool_allowlist.<server名>`，三层回落：Server 专属 → 全局 → 内置默认。
    """

    KEYS = ("mcp.tool_allowlist", "mcp.tool_allowlist.burp", "mcp.tool_allowlist.filesystem")

    def setUp(self):
        from backend import db, mcp
        db.init_db()
        self._old = {k: db.get_setting(k, "") for k in self.KEYS}
        self.db, self.mcp = db, mcp

    def tearDown(self):
        for k, v in self._old.items():
            self.db.set_setting(k, v)

    def test_server_key_isolated(self):
        db, mcp = self.db, self.mcp
        db.set_setting(mcp.ALLOWLIST_SETTING, "")
        db.set_setting(mcp.allowlist_key("burp"), json.dumps(["proxy_history"]))
        tools = [{"name": "proxy_history"}, {"name": "sitemap_query"},
                 {"name": "burp_shutdown"}]
        self.assertEqual([t["name"] for t in mcp.allowed_tools(tools, "burp")],
                         ["proxy_history"])
        # 别的 Server 完全不受影响（走内置默认，含前两个）
        self.assertEqual([t["name"] for t in mcp.allowed_tools(tools, "filesystem")],
                         ["proxy_history", "sitemap_query"])

    def test_global_fallback(self):
        db, mcp = self.db, self.mcp
        db.set_setting(mcp.ALLOWLIST_SETTING, json.dumps(["sitemap_query"]))
        db.set_setting(mcp.allowlist_key("burp"), "")
        got, src = mcp.allowlist_for("burp")
        self.assertEqual((got, src), (["sitemap_query"], "global"))
        got, src = mcp.allowlist_for("")
        self.assertEqual((got, src), (["sitemap_query"], "global"))

    def test_default_when_both_empty(self):
        db, mcp = self.db, self.mcp
        db.set_setting(mcp.ALLOWLIST_SETTING, "")
        db.set_setting(mcp.allowlist_key("burp"), "")
        got, src = mcp.allowlist_for("burp")
        self.assertEqual(src, "default")
        self.assertEqual(got, sorted(mcp.DEFAULT_TOOL_ALLOWLIST))

    def test_api_returns_per_server_buckets(self):
        api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('"servers": {}', api_src)
        self.assertIn('payload["servers"][name]', api_src)
        self.assertIn("mcp.allowlist_for(name)", api_src)
        # 兼容老调用方：顶层仍要有 allowlist/count
        self.assertIn('payload.update({k: payload["global"][k]', api_src)

    def test_ui_writes_per_server_key(self):
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn("function allowlistKey(sname)", js)
        self.assertIn("`mcp.tool_allowlist.${sname}`", js)
        self.assertIn("saveMcpAllowlist", js)
        # 三个动作都要带 server 名，否则又会写回全局
        self.assertIn('actAttr("saveMcpAllowlist", [sname])', js)
        self.assertIn('actAttr("allowAllMcpTools", [sname])', js)
        self.assertIn('actAttr("resetMcpAllowlist", [sname])', js)
        self.assertIn("只作用于", js, "要说明只影响这个 Server")

    def test_reset_only_when_server_has_own_list(self):
        """继承全局 / 内置默认时点「恢复默认」是空操作，干脆不渲染这个按钮。"""
        js = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        self.assertIn('allow.source === "server"', js)
        self.assertIn("保存后会生成本 Server 的独立清单", js)
        # 三档来源都要有对应文案，别把 global 显示成 default
        for word in ("本 Server 单独配置", "继承全局默认", "内置默认"):
            self.assertIn(word, js)

    def test_allowlist_parse_requires_json_array(self):
        """空白/换行文本会被解析成空清单 → 静默回落，所以存进库的必须是 JSON 数组。"""
        db, mcp = self.db, self.mcp
        db.set_setting(mcp.allowlist_key("burp"), "proxy_history\nsitemap_query")
        got, src = mcp.allowlist_for("burp")
        self.assertEqual(src, "default", "非法格式必须回落，不能当成两条工具名")
        db.set_setting(mcp.allowlist_key("burp"), json.dumps(["proxy_history"]))
        got, src = mcp.allowlist_for("burp")
        self.assertEqual((got, src), (["proxy_history"], "server"))


class TestThemeSwitch(unittest.TestCase):
    """深浅色切换（2026-11-19）。

    几条硬约束，写死在这儿免得以后被无意破坏：
      ① 主题必须在首屏绘制前定下来，否则会「先白后黑」闪一下；
      ② 引导脚本必须**外部化** —— CSP 是 script-src 'self'，内联会被拦（实测过）；
      ③ 深色不能靠覆盖几个变量了事，历史浅色字面量必须有对应覆盖；
      ④ 用户的选择要记住。
    """

    def setUp(self):
        self.html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")

    def test_bootstrap_runs_before_stylesheet(self):
        self.assertIn('src="/theme-boot.js"', self.html)
        self.assertLess(self.html.index("theme-boot.js"), self.html.index('href="/style.css"'),
                        "引导脚本必须在样式表之前，否则会闪一下白底")

    def test_no_inline_script_under_csp(self):
        """CSP 是 script-src 'self'：任何内联 <script> 都执行不了，别写成内联。"""
        import re
        inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", self.html)
        self.assertEqual(inline, [], f"发现内联脚本标签（CSP 会拦掉）：{inline}")

    def test_bootstrap_reads_saved_theme_then_system(self):
        boot_js = (ROOT / "frontend" / "theme-boot.js").read_text(encoding="utf-8")
        self.assertIn('localStorage.getItem("rabbit.theme")', boot_js)
        self.assertIn("prefers-color-scheme: dark", boot_js)
        self.assertIn('setAttribute("data-theme", theme)', boot_js)
        # 读不到 localStorage（隐私模式）时不能抛错把整页脚本链带崩
        self.assertIn("catch (e)", boot_js)

    def test_dark_theme_covers_semantic_slots(self):
        self.assertIn('html[data-theme="dark"]', self.css)
        dark = self.css.split('html[data-theme="dark"] {', 1)[-1].split("}", 1)[0]
        for var in ("--bg:", "--panel:", "--text:", "--line:", "--surface:",
                    "--ink-strong:", "--glass:", "--row-hover:"):
            self.assertIn(var, dark, f"深色主题缺 {var}")

    def test_no_hardcoded_white_surfaces_left(self):
        """表面必须是 var(--surface)：写死 #fff 的地方在深色下就是一块白斑。

        深色主题自己的覆盖规则里可以有 #fff（比如反色的主按钮 hover），
        所以只检查「不带 html[data-theme=dark] 前缀」的那些行。
        """
        offenders = [
            line.strip() for line in self.css.splitlines()
            if "background: #fff;" in line and "data-theme" not in line
        ]
        self.assertEqual(offenders, [], f"这些行在深色下会变成白斑：{offenders[:3]}")
        self.assertEqual(self.css.count("background: #ffffff;"), 0)
        self.assertGreater(self.css.count("background: var(--surface);"), 10)

    def test_toggle_is_wired_and_persisted(self):
        self.assertIn("function toggleTheme()", self.core)
        self.assertIn("function paintThemeButton()", self.core)
        self.assertIn('localStorage.setItem(THEME_KEY', self.core)
        self.assertIn("toggleTheme,", self.core, "动作未注册到 click 表")
        self.assertIn('id="btnTheme"', self.html)
        self.assertIn('data-act="toggleTheme"', self.html)
        self.assertIn("paintThemeButton();", self.boot, "首屏要把按钮图标对上")
        self.assertIn("Ctrl+Shift+L", self.boot)

    def test_js_generated_tints_follow_theme(self):
        """头像色相牌是 JS 算出来的内联样式，深色下必须换一套亮度。"""
        self.assertIn('dataset.theme === "dark"', self.core)
        self.assertIn("hsl(${h} 34% 20%)", self.core)


class TestPayloadLibraryIsAdvisory(unittest.TestCase):
    """Payload 库是参考与自我充实，不是白名单或上限（2026-11-20 用户提问）。

    如果措辞变成「必须照用 / 只能用库里的」，渗透测试会退化成照本宣科，
    新漏洞类型永远进不来。这几条锁住提示词的定位。
    """

    def setUp(self):
        self.src = (ROOT / "backend" / "master" / "agent_plan.py").read_text(encoding="utf-8")

    def test_explicitly_not_a_whitelist(self):
        self.assertIn("不是白名单，也不是必须照用", self.src)
        self.assertIn("可以用库外的任何方法", self.src)

    def test_new_payloads_feed_back(self):
        """提示词要告诉 Agent：新验证的载荷写回 findings，平台自动沉淀。"""
        self.assertIn("边打边充实", self.src)
        self.assertIn("自动沉淀", self.src)

    def test_no_enforcement_in_dispatch(self):
        """派发链路里不能有「只能用库里 payload」的硬校验。"""
        engine = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        bridge = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        for src in (engine, bridge):
            self.assertNotIn("payload 白名单", src)
            self.assertNotIn("payload_allowlist", src)


if __name__ == "__main__":
    unittest.main()
