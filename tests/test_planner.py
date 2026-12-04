"""规划器：意图分类、JSON 清洗与校验、启发式模板、思考事件。"""
from __future__ import annotations

import unittest

from backend import db, policy
from backend.events import bus
from backend.master import planner
from tests import structured


def setUpModule():  # noqa: N802
    """先建库再断言。

    单跑本模块时 settings 表还不存在，`planner.freedom_enabled()` 读设置会抛错
    并按「自由模式」兜底 —— 于是 risk 归一化、步数上限这些结构化断言会假失败。
    全量跑时前面的用例已经建过库，所以只在单跑时暴露。
    """
    db.init_db()
    db.reset_all()


class TestClassify(unittest.TestCase):
    def test_security_by_keyword_score(self):
        self.assertEqual(planner.classify("对 127.0.0.1 做授权安全评估与端口扫描"), "security")

    def test_code_review_beats_single_scan_word(self):
        """「审查代码 + 风险点扫描」曾被 first-match 判成 security，跑出一堆要 target 的任务。"""
        self.assertEqual(
            planner.classify("审查 backend 目录的代码：盘点文件、结构分析、风险点扫描、质量评估，最后出审查报告"),
            "code",
        )

    def test_data(self):
        self.assertEqual(planner.classify("分析这批 CSV 数据并出统计报表"), "data")

    def test_generic_when_no_keyword(self):
        self.assertEqual(planner.classify("帮我写一封邮件"), "generic")

    def test_empty_goal_is_generic(self):
        self.assertEqual(planner.classify(""), "generic")


class TestValidate(unittest.TestCase):
    def test_accepts_valid_plan(self):
        raw = {"summary": "s", "steps": [
            {"key": "a", "title": "A", "capability": "recon", "risk": "passive", "depends_on": []},
            {"key": "b", "title": "B", "capability": "analysis", "risk": "active", "depends_on": ["a"]},
        ]}
        got = planner._validate(raw)
        self.assertEqual(len(got["steps"]), 2)
        # mode 缺省值是 "agent"：计划的来源只有主 Agent 一条路，
        # 不再有 "llm"（平台直调）/"heuristic"（模板）之类的分支。
        self.assertEqual(got["mode"], "agent")

    def test_rejects_non_dict(self):
        self.assertIsNone(planner._validate([]))
        self.assertIsNone(planner._validate("nope"))

    def test_rejects_empty_steps(self):
        self.assertIsNone(planner._validate({"steps": []}))

    @structured
    def test_rejects_too_many_steps(self):
        # 上限 64：按攻击面拆细不再被卡在 12/20 步。
        steps = [{"key": f"k{i}", "title": f"T{i}"} for i in range(65)]
        self.assertIsNone(planner._validate({"steps": steps}))

    def test_rejects_step_without_title(self):
        self.assertIsNone(planner._validate({"steps": [{"key": "a"}]}))

    def test_drops_forward_reference(self):
        """LLM 偶尔引用后文才出现的 key，必须丢掉，否则落库就成环。"""
        raw = {"steps": [
            {"key": "a", "title": "A", "depends_on": ["b"]},
            {"key": "b", "title": "B", "depends_on": []},
        ]}
        got = planner._validate(raw)
        self.assertEqual(got["steps"][0]["depends_on"], [])

    def test_normalizes_unknown_risk(self):
        got = planner._validate({"steps": [{"key": "a", "title": "A", "risk": "whatever"}]})
        self.assertEqual(got["steps"][0]["risk"], "passive")

    def test_sanitizes_key_characters(self):
        got = planner._validate({"steps": [{"key": "有 空格!", "title": "A"}]})
        self.assertRegex(got["steps"][0]["key"], r"^[A-Za-z0-9_\-]+$")

    def test_duplicate_keys_deduped(self):
        got = planner._validate({"steps": [
            {"key": "a", "title": "A"}, {"key": "a", "title": "B"},
        ]})
        self.assertEqual(len({s["key"] for s in got["steps"]}), 2)


