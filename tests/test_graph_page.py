"""攻击图页面的静态接线 + 三个踩过的坑（回归护栏）。

这三条都是「代码看起来对、页面却是坏的」那一类，只能靠断言把形状钉住：

1. **SVGElement 没有 hidden IDL 属性**
   `svg.hidden = false` 对 `<svg>` 只是往对象上挂了个字段，删不掉 HTML 的
   `hidden` 特性；配合 `#agSvg[hidden] { display: none }`，图会永远不显示，
   而且 renderSafe 的 try/catch 也接不到（没抛错）。必须走 setAttribute。

2. **按字数裁标题会溢出卡片**
   中文 25 字 ≈ 300px，英文 25 字符 ≈ 165px。同一张卡片宽度，前者溢出、
   后者白截。裁切必须按像素（clipPx），不能按长度。

3. **固定宽度画布会裁掉右边的列**
   28 条发现铺成 3 列后 SVG 宽 1500px，1080 屏上右列直接看不到，
   看图的人会以为数据不全。所以要按画布宽度等比缩放（applyScale）。
"""
from __future__ import annotations

import re
import unittest

from tests import frontend_js
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
GRAPH_JS = FRONTEND / "graph.js"
APP_JS = None  # 已拆成 app-*.js，正文用 frontend_js()
INDEX = FRONTEND / "index.html"
CSS = FRONTEND / "style.css"


class GraphPageWiringTest(unittest.TestCase):
    """页面入口接好了没有。"""

    def test_nav_entry_moved_into_project_toolbar(self):
        """2026-11-12：攻击图从全局侧栏迁到「项目流程」页工具条。"""
        html = INDEX.read_text(encoding="utf-8")
        app = frontend_js()
        self.assertNotIn('href="#/graph"', html, "侧栏不该再有全局攻击图入口")
        self.assertIn('actAttr("goHash", ["#/graph"])', app, "项目工具条必须能进攻击图")

    def test_script_included_before_app(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertIn('<script src="/graph.js"></script>', html)
        # app.js 的 VIEWS.graph 要调 window.AttackGraph，必须先加载
        self.assertLess(html.index("/graph.js"), html.index("/app-core.js"))

    def test_app_routes_to_graph(self):
        app = frontend_js()
        # TITLES 是对象字面量，所以查行内键值而不是 TITLES.graph =
        self.assertIn('graph: ["可视化", "攻击图"', app)
        self.assertIn("window.AttackGraph.render()", app)
        self.assertIn("renderProjectSubView", app)
        self.assertIn("AttackGraph.tick", app)

    def test_style_has_layer_header(self):
        css = CSS.read_text(encoding="utf-8")
        self.assertIn(".ag-lh", css)
        self.assertIn("#agSvg[hidden]", css)

    def test_no_debug_scaffold_ships(self):
        """调试脚手架（__gtest / #dbg 浮层）不能留在交付目录里。"""
        self.assertFalse((FRONTEND / "__gtest.html").exists())
        self.assertFalse((FRONTEND / "__gtest.js").exists())
        html = INDEX.read_text(encoding="utf-8")
        self.assertNotIn('id="dbg"', html)


class ProjectSubViewNavTest(unittest.TestCase):
    """攻击图 / 主 Agent 会话归到项目里，必须进出成闭环。"""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX.read_text(encoding="utf-8")
        cls.app = frontend_js()
        cls.css = CSS.read_text(encoding="utf-8")

    def test_sidebar_no_longer_lists_project_subviews(self):
        self.assertNotIn('href="#/graph"', self.html)
        self.assertNotIn('href="#/chat"', self.html)
        # 只搬这两个，其它模块导航仍在。
        # collab 已于 2026-12-02 合并进 conversation（同一批事件的两种呈现），
        # 侧栏不再有独立入口。
        for href in ("#/tasks", "#/agents", "#/conversation", "#/memory", "#/security", "#/reports"):
            self.assertIn(f'href="{href}"', self.html, href)
        self.assertNotIn('href="#/collab"', self.html)

    def test_project_toolbar_has_both_entries(self):
        self.assertIn('actAttr("goHash", ["#/graph"])', self.app)
        self.assertIn('actAttr("goHash", ["#/chat"])', self.app)
        # class 上可以追加 nav-graph / nav-flow / nav-chat 用于三色药丸，
        # 但 ph-nav 主体 class 必须还在（否则会掉回普通白底按钮）。
        self.assertRegex(self.app, r'class="btn small ph-nav[^"]*"')
        self.assertIn('goHash,', self.app, "goHash 必须注册进 ACTIONS 表")

    def test_subviews_have_way_back_to_project(self):
        self.assertIn("← 返回项目流程", self.app)
        self.assertIn('actAttr("goHash", ["#/tasks"])', self.app)
        self.assertIn('STATE.route === "graph" || STATE.route === "chat"', self.app)

    def test_existing_routes_still_registered(self):
        self.assertIn("window.AttackGraph.render()", self.app)
        self.assertIn("window.MasterChat.render()", self.app)
        self.assertIn("async function renderProjectSubView(render)", self.app)
        self.assertIn("await loadProjects();", self.app)

    def test_sidebar_highlights_project_section_for_subviews(self):
        # graph / chat / flow 都是项目子视图，侧栏应高亮「项目」区
        self.assertRegex(self.app, r'const section = \(STATE\.route === "graph" \|\| STATE\.route === "chat"(?: \|\| STATE\.route === "flow")?\)')

    def test_toolbar_can_wrap_without_overflow(self):
        self.assertIn("flex-wrap: wrap", self.css)
        self.assertIn(".ph-sep", self.css)
        self.assertIn(".ph-tools .btn.ph-nav", self.css)

    def test_project_subview_entries_are_visually_prominent(self):
        """侧栏迁走后这两个入口混在一排白底按钮里找不到，必须做成彩色强调块。"""
        self.assertIn('<span class="ic">${ico("tree", 14)}</span>攻击图', self.app)
        self.assertIn('<span class="ic">${ico("chat", 14)}</span>主 Agent 会话', self.app)
        # hover 必须写进同一个强调选择器：通用 .btn:hover (background:#fff) 会把它刷白
        self.assertRegex(
            self.css,
            r"\.ph-tools \.btn\.ph-nav,\s*\.ph-tools \.btn\.ph-nav:hover \{",
        )
        block = self.css.split(".ph-tools .btn.ph-nav,", 1)[1].split("}", 1)[0]
        for decl in ("display: inline-flex", "color: #fff", "border-radius: 999px",
                     "background: linear-gradient(135deg, #5b6cf9, #8b5cf6)",
                     "border: 1px solid rgba(255, 255, 255, .38)"):
            self.assertIn(decl, block, f"强调块缺少 {decl}")
        # 三颗药丸各有独立渐变色，彼此要能一眼区分（紫 / 青绿 / 蓝）。
        # 旧版靠 `+ .btn.ph-nav` 相邻选择器给第二个换色；新版改成显式 class，
        # 语义更强（不受按钮顺序影响），测试认新结构。
        for cls, grad in (
            ("nav-graph", "linear-gradient(135deg, #7c5cfa 0%, #a855f7 100%)"),
            ("nav-flow", "linear-gradient(135deg, #06b6d4 0%, #0ea5a4 100%)"),
            ("nav-chat", "linear-gradient(135deg, #3b82f6 0%, #2563eb 100%)"),
        ):
            self.assertIn(f".ph-tools .btn.ph-nav.{cls}", self.css, cls)
            self.assertIn(grad, self.css, cls)
        self.assertIn(".ph-tools .btn.ph-nav .ic", self.css)
        # 动态效果：高光呼吸 + 流光扫过，且尊重 reduced-motion
        self.assertIn("@keyframes phNavBreath", self.css)
        self.assertIn("@keyframes phNavSheen", self.css)
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn("transform: translateY(-2px)", self.css)


class GraphSvgHiddenTrapTest(unittest.TestCase):
    """坑 1：`<svg>` 的显隐只能通过特性切换。"""

    def test_svg_visibility_uses_attribute(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        self.assertIn('root.setAttribute("hidden", "")', js)
        self.assertIn('root.removeAttribute("hidden")', js)

    def test_never_assign_hidden_on_svg(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        # 只允许对 HTMLElement（空态 div）用 .hidden，SVG 根不允许
        bad = re.findall(r"\b(?:root|svgEl|agSvg)\.hidden\s*=", js)
        self.assertEqual(bad, [], "SVG 根节点不能用 .hidden 赋值，改用 setAttribute")


class GraphLabelClipTest(unittest.TestCase):
    """坑 2：标题按像素裁，不按字数裁。"""

    def test_clip_by_pixels(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        self.assertRegex(js, r"function clipPx\(s, maxPx, fontPx\)")
        # paintNode 里标题与副标题都过 clipPx
        self.assertIn("clipPx(full, p.w - 26, 13.5)", js)
        self.assertIn("clipPx(subText, p.w - 26, 11.5)", js)

    def test_no_character_count_truncation(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        self.assertNotRegex(js, r"\.slice\(0,\s*2[0-9]\)", "按字数裁中文会溢出卡片")


class GraphFitScaleTest(unittest.TestCase):
    """坑 3：图宽超画布时按宽度缩放，而不是让右列被裁掉。"""

    def test_has_apply_scale(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        self.assertIn("function applyScale(root, board)", js)
        self.assertIn("MIN_SCALE", js)
        # 宽度取自画布实际宽度，不能写死
        self.assertIn("canvas.clientWidth", js)

    def test_has_zoom_controls(self):
        """缩放能力：适应 / 放大 / 缩小 / 百分比显示 + Ctrl 滚轮。

        2026-11-17：单个 1:1 按钮换成缩放条，因为 124 个节点时 fit 会把
        字号压到 5px，用户根本读不了 —— 必须能手动放大。
        """
        js = GRAPH_JS.read_text(encoding="utf-8")
        for el in ('id="agZoomIn"', 'id="agZoomOut"', 'id="agZoomFit"',
                   'id="agZoomPct"'):
            self.assertIn(el, js, el)
        self.assertIn("function stepZoom(", js)
        self.assertIn("ctrlKey", js, "滚轮缩放必须带 Ctrl，否则抢走画布滚动")

    def test_min_scale_keeps_text_readable(self):
        """最小缩放不能低到字号不可读（0.45 时 13.5px 只剩 6px）。"""
        js = GRAPH_JS.read_text(encoding="utf-8")
        import re as _re
        m = _re.search(r"const MIN_SCALE = ([\d.]+)", js)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(float(m.group(1)), 0.7,
                                "MIN_SCALE 太低会把字缩成蚂蚁")

    def test_rescales_on_resize_and_panel(self):
        js = GRAPH_JS.read_text(encoding="utf-8")
        self.assertIn('addEventListener("resize"', js)
        # 详情面板开合会改变画布宽度，两处都要重算
        self.assertGreaterEqual(js.count("rescale()"), 2)


class ModalDismissGuardTest(unittest.TestCase):
    """点遮罩关闭的例外只有「新建项目」（2026-11-13 用户明确要求）。

    其它弹窗（注册 Agent、报告详情、JSON 查看…）保持点外面即关的快捷，
    不做「有输入框就不许关」的一刀切。
    """

    def test_only_new_project_modal_is_keep_open(self):
        js = frontend_js()
        self.assertIn('classList.contains("keep-open")', js)
        # 旧的「有表单就不许关」判定必须已经移除
        self.assertNotIn('querySelector("textarea, select, .field input")', js)
        self.assertIn('if (e.key === "Escape") closeModal();', js)

    def test_new_project_modal_carries_the_marker(self):
        js = frontend_js()
        block = js.split("function newProjectModal()", 1)[1].split("function fillDemo()", 1)[0]
        self.assertIn('"keep-open"', block, "新建项目必须带 keep-open")
        self.assertIn('actAttr("createProject")', block)
        self.assertIn('actAttr("closeModal")', block)

    def test_other_modals_do_not_carry_the_marker(self):
        js = frontend_js()
        for fn in ("openReport", "registerAgentModal", "viewJson"):
            if f"function {fn}(" not in js:
                continue
            block = js.split(f"function {fn}(", 1)[1].split("\nasync function ", 1)[0]
            self.assertNotIn('"keep-open"', block, f"{fn} 不该禁止点遮罩关闭")


if __name__ == "__main__":
    unittest.main()
