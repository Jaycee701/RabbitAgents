"""任务模板与新建项目弹窗集成护栏。

结合前：模板市场自己直接 POST 建项目，新建弹窗手工填 —— 两条割裂路径。
结合后：模板市场按钮只打开预填的新建弹窗；弹窗内模板下拉预填字段；
        createProject 提交 roe（之前只有模板市场的直建路径才带 roe）。
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestTemplateModalIntegration(unittest.TestCase):
    def setUp(self):
        self.modals = (ROOT / "frontend" / "app-modals.js").read_text(encoding="utf-8")
        self.analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")

    def test_modal_has_template_selector_and_roe(self):
        self.assertIn('id="np-template"', self.modals)
        self.assertIn('id="np-roe"', self.modals)
        self.assertIn("async function loadTemplateChoices", self.modals)
        self.assertIn("async function applyTemplateToForm", self.modals)

    def test_apply_uses_backend_endpoint(self):
        """预填走 apply 接口，不在前端自己拼 goal/roe。"""
        self.assertIn("/api/task-templates/${encodeURIComponent(tid)}/apply", self.modals)
        self.assertIn('$("#np-name").value = applied.name', self.modals)
        self.assertIn('$("#np-goal").value = applied.goal', self.modals)
        self.assertIn('$("#np-roe").value = applied.roe', self.modals)

    def test_create_project_submits_roe(self):
        self.assertIn('const roe = ($("#np-roe")?.value || "").trim()', self.modals)
        self.assertIn("if (roe) body.roe = roe", self.modals)

    def test_preset_template_lifecycle(self):
        """模板市场预选 id：读一次就清，避免污染下次手工新建。"""
        self.assertIn("function openNewProjectWithTemplate(tid)", self.modals)
        self.assertIn("window.__NP_PRESET_TEMPLATE__ = tid", self.modals)
        self.assertIn("const presetTemplate = window.__NP_PRESET_TEMPLATE__", self.modals)
        self.assertIn("window.__NP_PRESET_TEMPLATE__ = \"\"", self.modals)
        self.assertIn("loadTemplateChoices(presetTemplate)", self.modals)

    def test_market_no_longer_creates_project_directly(self):
        """模板市场按钮不再直接 POST /api/projects，改开预填弹窗。"""
        self.assertIn('actAttr("openNewProjectWithTemplate", [t.id])', self.analytics)
        self.assertNotIn("async function useTemplate", self.analytics)
        self.assertNotIn("useTemplate,", self.core)
        self.assertIn("openNewProjectWithTemplate", self.core)

    def test_demo_clears_template_and_roe(self):
        """填入演示目标时清掉模板下拉和 ROE，避免残留。"""
        self.assertIn('("np-user", "np-pass", "np-login-url", "np-roe")', self.modals)
        self.assertIn('tpl.value = ""', self.modals)

    def test_modal_labels_are_scoped_larger(self):
        """用户反馈默认 11.5px 灰字看不清：本弹窗 label 加大加黑，且不能改全局。"""
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".np-form .field label", css)
        self.assertIn("font-size: 14px", css)
        self.assertIn("font-weight: 700", css)
        self.assertIn('color: var(--text)', css)
        self.assertIn('<div class="modal-body np-form">', self.modals)
        # 全局 label 保持原样，别误伤其它表单
        self.assertIn(".field label { font-size: 11.5px", css)


if __name__ == "__main__":
    unittest.main()
