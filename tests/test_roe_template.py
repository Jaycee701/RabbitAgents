"""默认 ROE 模板：设置项、占位符渲染、预览接口、项目创建链路与前端接线。

关键点：没配过模板时 `default_roe()` 的输出必须和历史版本**逐字一致** ——
已有项目、已有测试、已有报告都建立在这段文本上，换个标点都算回归。
"""
from __future__ import annotations

import unittest

from tests import frontend_js
from pathlib import Path
from unittest import mock

from backend import api, config, db, engine

ROOT = Path(__file__).resolve().parents[1]
APP = frontend_js()
CSS = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")

BUILTIN_EXPECTED = (
    "## 交战规则（ROE）\n\n"
    "- 授权范围：a.example.com\n"
    "- 只执行与目标直接相关的最小必要动作；范围外资产只记录、不触碰。\n"
    "- 禁止破坏性操作（拒绝服务、数据删除/篡改、写入文件）；destructive 级动作必须先走审批。\n"
    "- 控制请求速率；触发 WAF/限流即停，不换姿势绕过。\n"
    "- 获取到的凭据/会话仅用于本项目验证，不得外传或持久化到本项目之外。\n"
    "- 拿不准会不会造成破坏时：停止、如实上报，等人决策。"
)


class _Ctx:
    """handler 只用到 body / query / error，没必要为测试起一个 HTTP server。"""

    def __init__(self, body=None, query=None):
        self.body = body or {}
        self.query = query or {}

    def error(self, message, status=400):
        return {"error": message, "status": status}


class RoeTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        # 不调用 reset_all()：那个会清空所有业务表，对共用进程内 DB 的其它模块太粗暴。
        db.set_setting("roe.default_template", "")
        self._pids: list[str] = []

    def tearDown(self):
        db.set_setting("roe.default_template", "")
        for pid in self._pids:
            db.x("DELETE FROM projects WHERE id=?", (pid,))

    def create_project(self, **body):
        payload = {"name": "测试项目", "goal": "验证默认 ROE 模板",
                   "targets": ["a.example.com"], "autostart": False}
        payload.update(body)
        result = api.api_create_project(_Ctx(payload))
        pid = (result.get("project") or {}).get("id")
        if pid:
            self._pids.append(pid)
        return pid


class TestBuiltinCompatibility(RoeTestBase):
    def test_setting_registered_with_empty_default(self):
        self.assertIn("roe.default_template", config.DEFAULT_SETTINGS)
        self.assertEqual(config.DEFAULT_SETTINGS["roe.default_template"], "")

    def test_default_output_is_byte_identical_to_history(self):
        """这是兼容性底线：没自定义过，就一个字都不能变。"""
        self.assertEqual(engine.default_roe(["a.example.com"]), BUILTIN_EXPECTED)

    def test_empty_template_falls_back_to_builtin(self):
        self.assertEqual(engine.roe_template(), engine.BUILTIN_ROE_TEMPLATE)
        db.set_setting("roe.default_template", "   \n  ")
        self.assertEqual(engine.roe_template(), engine.BUILTIN_ROE_TEMPLATE)

    def test_db_not_ready_still_yields_builtin(self):
        with mock.patch.object(engine.db, "get_setting", side_effect=RuntimeError("no table")):
            self.assertEqual(engine.roe_template(), engine.BUILTIN_ROE_TEMPLATE)
            self.assertEqual(engine.default_roe(["a.example.com"]), BUILTIN_EXPECTED)

    def test_no_targets_declares_empty_scope(self):
        self.assertIn("（未声明 —— 本项目只能执行无目标任务）", engine.default_roe())


class TestPlaceholders(RoeTestBase):
    def test_all_four_placeholders_render(self):
        text = engine.render_roe_template(
            "范围={scope} 别名={targets} 项目={name} 目标={goal}",
            ["x.test", "y.test"], name="P1", goal="G1",
        )
        self.assertEqual(text, "范围=x.test, y.test 别名=x.test, y.test 项目=P1 目标=G1")

    def test_unknown_placeholder_and_json_braces_are_untouched(self):
        """没用 str.format：模板里写 JSON / 正则不该被当成格式语法炸掉。"""
        tpl = 'S={scope} 未知={whatever} JSON={"a":1}'
        self.assertEqual(
            engine.render_roe_template(tpl, ["x.test"]),
            'S=x.test 未知={whatever} JSON={"a":1}',
        )

    def test_missing_name_and_goal_get_explicit_placeholders(self):
        text = engine.render_roe_template("N={name} G={goal}", ["x.test"])
        self.assertIn("（未命名项目）", text)
        self.assertIn("（未填写目标）", text)

    def test_custom_template_is_used_for_new_roe(self):
        db.set_setting("roe.default_template", "## 自定义\n- 授权范围：{scope}\n- 项目：{name}")
        text = engine.default_roe(["b.example.com"], name="P2", goal="G2")
        self.assertIn("## 自定义", text)
        self.assertIn("b.example.com", text)
        self.assertIn("项目：P2", text)
        self.assertNotIn("禁止破坏性操作", text)

    def test_long_output_is_capped(self):
        db.set_setting("roe.default_template", "{scope}" + "x" * 25000)
        text = engine.default_roe(["a.test"])
        # 模板先在 20000 处截断，{scope} 换成 a.test 又会少 1 个字符；
        # 关键是「不超上限」，不是精确等于 20000。
        self.assertLessEqual(len(text), 20000)
        self.assertGreater(len(text), 19000)


class TestSettingsApi(RoeTestBase):
    def test_roe_prefix_is_allowlisted(self):
        api.api_update_settings(_Ctx({"roe.default_template": "X", "evil.key": "boom"}))
        self.assertEqual(db.get_setting("roe.default_template", ""), "X")
        self.assertNotIn("evil.key", db.get_settings())

    def test_template_value_is_capped_on_write(self):
        api.api_update_settings(_Ctx({"roe.default_template": "x" * 25000}))
        self.assertEqual(len(db.get_setting("roe.default_template", "")), 20000)

    def test_audit_detail_does_not_copy_template_body(self):
        redacted = api._redact_settings({"roe.default_template": "A" * 5000,
                                        "master.llm.api_key": "sk-secret"})
        self.assertIn("<roe template:", redacted["roe.default_template"])
        self.assertNotIn("AAAA", redacted["roe.default_template"])
        self.assertEqual(redacted["master.llm.api_key"], "***")

    def test_roe_snapshot_endpoint(self):
        d = api.api_roe_template(_Ctx())
        self.assertEqual(d["builtin"], engine.BUILTIN_ROE_TEMPLATE)
        self.assertEqual(d["placeholders"], ["scope", "targets", "name", "goal"])
        self.assertFalse(d["customized"])
        self.assertTrue(d["sample_targets"])
        db.set_setting("roe.default_template", "custom")
        self.assertTrue(api.api_roe_template(_Ctx())["customized"])

    def test_routes_registered(self):
        pairs = {(m, p.pattern) for m, p, _ in api.ROUTES}
        self.assertIn(("GET", r"^/api/settings/roe$"), pairs)
        self.assertIn(("POST", r"^/api/settings/roe/preview$"), pairs)


class TestPreviewApi(RoeTestBase):
    def test_string_targets_are_split(self):
        r = api.api_roe_preview(_Ctx({"template": "范围={scope}",
                                      "targets": "a.test, b.test", "name": "N"}))
        self.assertEqual(r["roe"], "范围=a.test, b.test")
        self.assertFalse(r["using_builtin"])

    def test_list_targets_and_all_placeholders(self):
        r = api.api_roe_preview(_Ctx({"template": "{name}|{goal}|{scope}",
                                      "targets": ["a.test"], "name": "P", "goal": "G"}))
        self.assertEqual(r["roe"], "P|G|a.test")

    def test_blank_template_previews_builtin(self):
        r = api.api_roe_preview(_Ctx({"template": "  ", "targets": ["a.test"]}))
        self.assertTrue(r["using_builtin"])
        self.assertIn("a.test", r["roe"])
        self.assertIn("禁止破坏性操作", r["roe"])

    def test_bad_targets_returns_400(self):
        r = api.api_roe_preview(_Ctx({"template": "x", "targets": 123}))
        self.assertEqual(r.get("status"), 400)


class TestProjectCreation(RoeTestBase):
    def test_new_project_uses_custom_template(self):
        db.set_setting("roe.default_template", "## 自定义\n- 范围：{scope}\n- 项目：{name}")
        pid = self.create_project(name="授权测试", targets=["https://hcp.test"])
        row = db.q1("SELECT roe FROM projects WHERE id=?", (pid,))
        self.assertIn("## 自定义", row["roe"])
        self.assertIn("https://hcp.test", row["roe"])
        self.assertIn("项目：授权测试", row["roe"])

    def test_explicit_roe_wins_over_template(self):
        db.set_setting("roe.default_template", "## 自定义")
        pid = self.create_project(roe="## 我手写的规则")
        row = db.q1("SELECT roe FROM projects WHERE id=?", (pid,))
        self.assertEqual(row["roe"], "## 我手写的规则")

    def test_existing_project_is_never_rewritten(self):
        pid = self.create_project()
        before = db.q1("SELECT roe FROM projects WHERE id=?", (pid,))["roe"]
        self.assertEqual(before, BUILTIN_EXPECTED)
        db.set_setting("roe.default_template", "## 后来改的模板")
        api.api_update_settings(_Ctx({"roe.default_template": "## 后来改的模板"}))
        after = db.q1("SELECT roe FROM projects WHERE id=?", (pid,))["roe"]
        self.assertEqual(after, before)
        self.assertNotIn("后来改的模板", after)


class TestFrontendWiring(unittest.TestCase):
    def test_roe_tab_lives_in_base_not_legacy(self):
        """零限制模式下 LEGACY 全隐藏；ROE 是那时唯一还在的书面边界，不能被藏。"""
        base = APP.split("const SETTINGS_TABS_BASE = [", 1)[1].split("];", 1)[0]
        legacy = APP.split("const SETTINGS_TABS_LEGACY = [", 1)[1].split("];", 1)[0]
        self.assertIn('["roe", "交战规则"]', base)
        self.assertNotIn('"roe"', legacy)

    def test_pane_render_branch(self):
        self.assertIn('STATE.settingsTab === "roe"', APP)
        self.assertIn("async function renderRoePane(pane)", APP)

    def test_actions_registered(self):
        block = APP.split("function buildActions() {", 1)[1].split("return ACTIONS;", 1)[0]
        for fn in ("saveRoeTemplate", "resetRoeTemplate", "previewRoeTemplate",
                   "fillRoeTemplateFromBuiltin", "applyDefaultRoe"):
            self.assertIn(fn, block, f"{fn} 没注册进 ACTIONS，按钮点了不会有任何反应")

    def test_buttons_present(self):
        for act in ('actAttr("saveRoeTemplate")', 'actAttr("previewRoeTemplate")',
                    'actAttr("resetRoeTemplate")', 'actAttr("fillRoeTemplateFromBuiltin")',
                    'actAttr("applyDefaultRoe", [pid])'):
            self.assertIn(act, APP)

    def test_preview_uses_backend_renderer(self):
        self.assertIn('"/api/settings/roe/preview"', APP)
        self.assertIn('"/api/settings/roe"', APP)
        self.assertIn("out.textContent = r.roe", APP)

    def test_preview_inputs_cover_all_project_fields(self):
        for sel in ("#roe-prev-targets", "#roe-prev-name", "#roe-prev-goal"):
            self.assertIn(f'val("{sel}")', APP, f"预览缺少 {sel}，{sel} 对应的占位符没法调")

    def test_editor_height_is_not_overridden(self):
        """.field textarea 的 70px 特异性更高，必须显式把它顶回去。"""
        self.assertIn(".field textarea.roe-tpl-editor { min-height: 300px; }", CSS)
        self.assertIn(".field textarea.policy-editor { min-height: 260px; }", CSS)

    def test_project_modal_explains_scope(self):
        self.assertIn("不会改动已有项目", APP)
        self.assertIn("套用默认模板", APP)

    def test_styles_present(self):
        for sel in (".roe-note", ".roe-tpl-editor", ".roe-ph-row",
                    ".roe-preview-out", ".roe-builtin"):
            self.assertIn(sel, CSS)


if __name__ == "__main__":
    unittest.main()
