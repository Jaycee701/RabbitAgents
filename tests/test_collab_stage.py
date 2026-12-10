"""协同指挥台（#/collab）的接线测试。

这一页最容易悄悄坏掉的方式不是 JS 语法错，而是「接线松了」：
路由没注册、侧栏没入口、SSE 事件没转给画布、样式没跟着主题走。
逐条钉住，改坏了立刻红。
"""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def read(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


class TestCollabStageWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.js = read("collab.js")
        self.html = read("index.html")
        self.core = read("app-core.js")
        self.boot = read("app-boot.js")
        self.css = read("style.css")

    def test_script_syntax_is_valid(self):
        proc = subprocess.run(
            ["node", "--check", str(FRONTEND / "collab.js")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_exposes_stage_api(self):
        self.assertIn("window.CollabStage = {", self.js)
        for fn in ("render: render", "onEvent: onEvent"):
            self.assertIn(fn, self.js, f"缺导出 {fn}")
        self.assertIn("tick: function", self.js)

    def test_no_inline_handlers_for_csp(self):
        # CSP 是 script-src 'self'，内联事件属性一律执行不了
        found = re.findall(r"\son(?:click|change|input|submit|keydown)\s*=", self.js)
        self.assertEqual(found, [], f"collab.js 里有内联事件属性：{found[:3]}")

    def test_html_has_sidebar_entry_and_script(self):
        self.assertIn('<a href="#/collab"', self.html)
        self.assertIn("协同指挥台", self.html)
        self.assertIn('<script src="/collab.js"></script>', self.html)

    def test_sidebar_entry_sits_next_to_tasks(self):
        # 一级入口：紧跟「项目流程」，不要塞进「模块」分组末尾
        nav_main = self.html.split('id="navMain"', 1)[1].split("</nav>", 1)[0]
        self.assertIn('href="#/collab"', nav_main)
        self.assertLess(nav_main.index('href="#/tasks"'), nav_main.index('href="#/collab"'))

    def test_router_registers_view(self):
        self.assertIn("collab: () => window.CollabStage.render()", self.boot)

    def test_refresh_branch_and_sse_hook(self):
        self.assertIn('STATE.route === "collab"', self.boot)
        self.assertIn("window.CollabStage.tick()", self.boot)
        self.assertIn("window.CollabStage.onEvent(data)", self.boot)

    def test_titles_and_project_toolbar(self):
        self.assertIn("collab: [", self.core)
        self.assertIn("nav-collab", self.core)
        self.assertIn('"#/collab"', self.core)

    def test_styles_cover_both_layouts_and_dark_theme(self):
        for sel in (".clb-stage {", ".layout-radial .clb-cols", ".layout-command .clb-row-workers",
                    ".clb-master {", ".clb-worker {", ".clb-side {", ".clb-steer {"):
            self.assertIn(sel, self.css, f"缺样式 {sel}")
        self.assertIn('html[data-theme="dark"] .clb-stage', self.css)
        self.assertIn("prefers-reduced-motion", self.css)

    def test_layout_choice_is_persisted(self):
        self.assertIn('var LS_LAYOUT = "rabbit_collab_layout"', self.js)
        self.assertIn("localStorage.setItem(LS_LAYOUT", self.js)

    def test_animation_loop_stops_off_route(self):
        # 离开本页必须停表，否则 rAF 在后台空转；
        # 回放定时器也必须在离场时清掉（否则切走后还会弹气泡回来）
        self.assertIn("cancelAnimationFrame(S.rafId)", self.js)
        self.assertIn('if (STATE.route !== "collab")', self.js)
        self.assertIn("clearReplayTimers();", self.js)
        self.assertIn("S.replaying = false;", self.js)

    def test_animation_loop_is_idempotent_and_keeps_replay_timers(self):
        # 回归：startAnim() 以前开头调 stopAnim()，而 render() 每次都会调 startAnim()，
        # 于是重播刚排好的 setTimeout 在下一帧就被 clearReplayTimers() 清空。
        self.assertIn("if (S.paused || S.rafId) return;", self.js)
        start = self.js.index("function startAnim()")
        end = self.js.index("function stopAnim()")
        # 起表函数开头必须是幂等守卫，而不是先 stopAnim()（那一句会连回放定时器一起清掉）
        self.assertIn("if (S.paused || S.rafId) return;", self.js[start:start + 160])
        self.assertNotIn("stopAnim();\n    if (S.paused", self.js[start:end])
        stop_start = end
        stop_end = self.js.index("function stepAnim(", stop_start)
        self.assertNotIn("clearReplayTimers", self.js[stop_start:stop_end])

    def test_steer_uses_backend_modes_and_has_chat_tab(self):
        # 回归：backend/steer.py 只收 ask / task，前端以前发 "guide"，
        # 每次都在 400 上撞死（底部“发送”看着能用，其实一句也发不出去）。
        self.assertNotIn('mode: "guide"', self.js)
        self.assertIn('S.steerMode === "ask" ? "ask" : "task"', self.js)
        self.assertIn('data-steer-mode="task"', self.js)
        self.assertIn('data-steer-mode="ask"', self.js)
        self.assertIn('data-tab="chat"', self.js)
        self.assertIn("/steer?limit=", self.js)
        self.assertIn("function chatMarkup(", self.js)
        self.assertIn("function loadChat(", self.js)
        # 对话面板的样式必须存在，否则渲染出来是一堆裸文字
        for sel in (".clb-msg.user", ".clb-msg.master", ".clb-sm-btn.active", ".clb-chat-foot"):
            self.assertIn(sel, self.css, f"缺样式 {sel}")


if __name__ == "__main__":
    unittest.main()
