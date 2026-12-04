"""自定义模板护栏：内置只读、自定义增删改、clone、apply、前端接线。"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import db, tasktemplates as T

ROOT = Path(__file__).resolve().parent.parent


class TestTemplateCustom(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.old = db.get_setting("task_templates.custom", "")
        db.set_setting("task_templates.custom", "")

    def tearDown(self):
        db.set_setting("task_templates.custom", self.old or "")

    def test_builtin_readonly(self):
        self.assertEqual(T.save_template({"name": "x", "goal": "y"}, "web-pentest")[1], "builtin_readonly")
        self.assertEqual(T.delete_template("web-pentest"), "builtin_readonly")
        self.assertTrue(T.get_template("web-pentest")["name"])

    def test_create_update_delete(self):
        tid, st = T.save_template({
            "name": "我的模板", "goal": "审计 {targets}", "roe": "仅授权",
            "description": "d", "category": "自定义", "tags": ["测试"],
        })
        self.assertEqual(st, "ok")
        self.assertTrue(T.get_template(tid)["custom"])
        self.assertIn("我的模板", [t["name"] for t in T.list_templates()])
        self.assertEqual(T.apply_template(tid, "example.com")["goal"], "审计 example.com")
        self.assertEqual(T.save_template({"name": "改名"}, tid)[1], "ok")
        self.assertEqual(T.get_template(tid)["name"], "改名")
        self.assertEqual(T.delete_template(tid), "ok")
        self.assertIsNone(T.get_template(tid))

    def test_required_fields(self):
        self.assertEqual(T.save_template({"name": "", "goal": "g"})[1], "name_and_goal_required")
        self.assertEqual(T.save_template({"name": "n", "goal": ""})[1], "name_and_goal_required")

    def test_clone_builtin(self):
        cid, st = T.clone_template("web-pentest")
        self.assertEqual(st, "ok")
        clone = T.get_template(cid)
        self.assertTrue(clone["custom"])
        self.assertIn("副本", clone["name"])
        self.assertEqual(clone["goal"], T.get_template("web-pentest")["goal"])
        # 改副本不影响原件
        T.save_template({"name": "改过的副本"}, cid)
        self.assertNotIn("副本", T.get_template("web-pentest")["name"])

    def test_corrupt_settings_recovers(self):
        db.set_setting("task_templates.custom", "not json")
        self.assertEqual(T.list_templates()[0]["id"], "web-pentest")
        self.assertIsNone(T.get_template("nope"))

    def test_bad_templates_filtered(self):
        db.set_setting("task_templates.custom", '[{"id":"ok","name":"n","goal":"g"},{"name":"no id"}]')
        self.assertEqual(len([t for t in T.list_templates() if t.get("custom")]), 1)


class TestTemplateCustomWiring(unittest.TestCase):
    def test_routes_registered(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        for pattern in (r'/api/task-templates/([\w\-]+)"', r'"/api/task-templates"',
                        r'/clone"', r'/delete"'):
            self.assertIn(pattern, src)

    def test_frontend_editing_wired(self):
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        for fn in ("editTemplate", "saveTaskTemplate", "deleteTaskTemplate"):
            self.assertIn(f"async function {fn}", js)
            self.assertIn(fn + ",", core)
        self.assertIn('actAttr("editTemplate", [t.id])', js)
        self.assertIn('t.custom ? "改" : "自定义模板"', js)
        self.assertIn("/clone", js)
        self.assertIn("/delete", js)

    def test_no_function_name_collision(self):
        """回归：任务模板的保存/删除曾与 app-settings.js 的 ROE 模板同名，
        后者后加载会静默覆盖前者，导致点「删除」实际去删 /api/templates。
        任务模板必须用独立名字，ROE 模板保留原名。"""
        analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        settings = (ROOT / "frontend" / "app-settings.js").read_text(encoding="utf-8")
        # 任务模板用带 Task 的独立名
        self.assertIn("async function saveTaskTemplate", analytics)
        self.assertIn("async function deleteTaskTemplate", analytics)
        # 不能再用裸名（会被 app-settings 覆盖）
        self.assertNotIn("async function saveTemplate(", analytics)
        self.assertNotIn("async function deleteTemplate(", analytics)
        # ROE 模板的原名保持不动
        self.assertIn("async function saveTemplate", settings)
        self.assertIn("async function deleteTemplate", settings)

    def test_template_cards_uniform_height(self):
        """用户反馈卡片参差：描述/标签固定高度，操作区沉底，子按钮区等高。"""
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn('<div class="tpl-card">', js)
        self.assertIn(".tpl-card {", css)
        self.assertIn("min-height: 190px", css)
        self.assertIn(".tpl-desc {", css)
        self.assertIn("height: 35px", css)
        self.assertIn(".tpl-actions { margin-top: auto; }", css)
        self.assertIn(".tpl-sub-actions {", css)
        self.assertIn("min-height: 26px", css)


if __name__ == "__main__":
    unittest.main()
