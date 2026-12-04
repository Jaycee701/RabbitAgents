"""第二批功能护栏：#4 Cost Guard / #8 导出 / #3 模板 / #9 Bridge / #5 Webhook。

纯 Python 模块行为断言 + 接线字符串断言，不起 HTTP 服务。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import api, bridgehealth, db, export, quota, tasktemplates, webhook

ROOT = Path(__file__).resolve().parent.parent


class TestCostGuardWarning(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.old_budget = db.get_setting("quota.project_token_budget", "0")
        self.old_ratio = db.get_setting("quota.warn_ratio", "0.8")

    def tearDown(self):
        db.set_setting("quota.project_token_budget", self.old_budget or "0")
        db.set_setting("quota.warn_ratio", self.old_ratio or "0.8")

    def test_zero_budget_no_warning(self):
        db.set_setting("quota.project_token_budget", "0")
        g = quota.check("none")
        self.assertFalse(g["warning"])
        self.assertFalse(g["exhausted"])

    def test_warning_field_present(self):
        db.set_setting("quota.project_token_budget", "1000")
        db.set_setting("quota.warn_ratio", "0.8")
        g = quota.check("none")
        self.assertIn("warning", g)
        self.assertIn("warn_ratio", g)
        self.assertFalse(g["warning"])  # 0 花费不该预警

    def test_engine_emits_warning_once(self):
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("quota.warning", src)
        self.assertIn("idempotency_key=warn_key", src)


class TestExport(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_missing_project_returns_empty(self):
        md, s = export.build_markdown("__no_such_project__")
        self.assertEqual(md, "")
        self.assertEqual(s, {})

    def test_markdown_sections(self):
        src = (ROOT / "backend" / "export.py").read_text(encoding="utf-8")
        for heading in ("## 1. 关键发现", "## 2. 复核裁决记录", "## 3. 攻击面概览"):
            self.assertIn(heading, src)
        self.assertIn("reportlab", src)  # 说明里解释为何不做 PDF

    def test_route_registered(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('r"/api/projects/([\\w\\-]+)/export"', src)


class TestTaskTemplates(unittest.TestCase):
    def test_count_and_apply(self):
        ts = tasktemplates.list_templates()
        self.assertGreaterEqual(len(ts), 5)
        applied = tasktemplates.apply_template(ts[0]["id"], "example.com, 10.0.0.1")
        self.assertIsNotNone(applied)
        self.assertEqual(applied["targets"], ["example.com", "10.0.0.1"])
        self.assertIn("example.com", applied["goal"])
        self.assertTrue(applied["roe"])

    def test_unknown_template(self):
        self.assertIsNone(tasktemplates.apply_template("nope", "x"))


class TestBridgeHealth(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_fields_honest(self):
        r = bridgehealth.collect()
        self.assertIn("heartbeat_age_s", r["fields"])
        self.assertIn("latency_ms", r["fields"])
        self.assertTrue(r["fields"]["latency_ms"].startswith("未提供"))

    def test_bridge_shape(self):
        r = bridgehealth.collect()
        for b in r["bridges"]:
            self.assertIn("status", b)
            self.assertIn("calls", b)
            self.assertIn("success_rate", b)


class TestWebhook(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.old = db.get_setting("webhook.secret", "")

    def tearDown(self):
        db.set_setting("webhook.secret", self.old or "")

    def test_disabled_by_default(self):
        db.set_setting("webhook.secret", "")
        self.assertFalse(webhook.enabled())
        self.assertFalse(webhook.verify("anything"))

    def test_short_secret_rejected(self):
        db.set_setting("webhook.secret", "short")
        self.assertFalse(webhook.enabled())

    def test_constant_time_verify(self):
        db.set_setting("webhook.secret", "abcdefghijklmnop1234")
        self.assertTrue(webhook.verify("abcdefghijklmnop1234"))
        self.assertFalse(webhook.verify("wrongwrongwrong1234"))

    def test_github_pr_parse(self):
        ctx = webhook.parse_github_pr({
            "action": "opened",
            "pull_request": {"number": 7, "title": "PR", "html_url": "u",
                             "base": {"ref": "main"}, "head": {"ref": "f"}},
            "repository": {"full_name": "o/r"},
        })
        self.assertEqual(ctx["event"], "github.pull_request")
        self.assertEqual(ctx["pr_number"], 7)
        self.assertEqual(ctx["repo"], "o/r")

    def test_secret_masked(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('"webhook.secret"', src)

    def test_status_warns_about_loopback(self):
        """回环绑定时外部 webhook 到不了，status 必须提示 --host 0.0.0.0。"""
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn("externally_reachable", src)
        self.assertIn("--host 0.0.0.0", src)


class TestSelfCheckFixes(unittest.TestCase):
    """自检轮修掉的几个隐蔽 bug，用测试钉死。"""

    def test_typewriter_sync_handles_clear_and_midflight(self):
        """sync 必须正确处理清空 / 打字中途改写，且用 target 而非中间态比较。"""
        kit = (ROOT / "frontend" / "ui-kit.js").read_text(encoding="utf-8")
        self.assertIn("sync(text)", kit)
        self.assertIn("s.startsWith(this.target)", kit)  # 不能拿 el.textContent 比
        self.assertIn("this.target = s", kit)

    def test_paint_thinking_uses_sync(self):
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        self.assertIn("_thinkWriter.sync(text)", boot)
        self.assertNotIn("!body.textContent.startsWith(text)", boot)  # 旧的错误判据

    def test_bridge_retry_no_double_request(self):
        """退避回调只调一次加载，用返回的 data 判断续轮，不重复打接口。"""
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("loadBridgeHealthIntoView(fromRetry = false)", js)
        self.assertIn("if (data.offline > 0 && !fromRetry)", js)
        self.assertIn("const d = await loadBridgeHealthIntoView(true)", js)

    def test_merged_trace_modal_resets_state(self):
        """合并后：每次打开执行详情，游标/对比状态都重置。"""
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("Object.assign(STATE.TRACE_VIEW, { eid", js)
        self.assertIn("compareMode: false", js)

    def test_export_targets_json_decoded(self):
        src = (ROOT / "backend" / "export.py").read_text(encoding="utf-8")
        self.assertIn("db.jloads(project.get(\"targets\")", src)

    def test_expand_button_stops_global_dispatch(self):
        """toggleExpand 由 ui-kit 全权处理，不能冒泡到 app-core 的全局委托刷 warn。"""
        kit = (ROOT / "frontend" / "ui-kit.js").read_text(encoding="utf-8")
        self.assertIn("stopImmediatePropagation()", kit)


class TestReplayAndStreamingUI(unittest.TestCase):
    def test_views_registered(self):
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        for name, fn in (("bridges", "renderBridgeHealth"), ("templates", "renderTemplates")):
            self.assertIn(f"{name}: {fn}", boot)
            self.assertIn(f'href="#/{name}"', html)
        # 执行回放已合并进 traces 详情弹窗，独立入口必须移除
        self.assertNotIn("replay:", boot)
        self.assertNotIn('href="#/replay"', html)
        self.assertNotIn('replay: ["调试"', core)

    def test_typewriter_and_merged_trace_modal(self):
        kit = (ROOT / "frontend" / "ui-kit.js").read_text(encoding="utf-8")
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("function createTypewriter", kit)
        self.assertIn("createTypewriter", (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8"))
        # 弹窗内逐步翻 + 并排对比，动作全注册
        for fn in ("traceStep", "traceCompareToggle", "traceCompareLoad", "traceCompareStep"):
            self.assertIn(f"function {fn}", js)
            self.assertIn(fn + ",", core)
        self.assertIn("function paintTraceModal", js)
        # 旧的独立回放彻底删除
        self.assertNotIn("renderReplay", js)
        self.assertNotIn("REPLAY_STATE", js)
        self.assertNotIn("replayMark", js)


if __name__ == "__main__":
    unittest.main()
