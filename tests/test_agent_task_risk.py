"""agent_task 风险下限：外部 Agent 的任务不能「自报无害」绕过闸口。

背景
----
四个 LLM CLI 桥拆出来的任务全是 `agent_task`，平台看不见桥实际执行什么命令。
早先 `RISK_BY_CAPABILITY["agent_task"] = "passive"`，主 Agent 填一句 passive
就命中「被动任务，无需目标外联」直接放行，限速 / 范围校验 / 审批全被跳过。

改成 active 后，`classify_risk` 的「显式值只能升级不能降级」机制会兜住，
一次激活三道既有闸。这组测试守住这个下限不被改回去。
"""
from __future__ import annotations

import unittest

from backend import db, policy, security


class TestAgentTaskRiskFloor(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.saved_policy = dict(policy.DEFAULT_POLICY)
        self.saved_setting = db.get_setting("security.allow_active_scan_in_scope", None)

    def tearDown(self):
        policy.DEFAULT_POLICY.clear()
        policy.DEFAULT_POLICY.update(self.saved_policy)
        if self.saved_setting is None:
            db.x("DELETE FROM settings WHERE key='security.allow_active_scan_in_scope'")
        else:
            db.set_setting("security.allow_active_scan_in_scope", self.saved_setting)
        policy.limiter.reset()

    def test_floor_is_active(self):
        self.assertEqual(security.RISK_BY_CAPABILITY["agent_task"], "active")

    def test_explicit_passive_cannot_downgrade(self):
        """核心：主 Agent 自报 passive 也必须被升级成 active。"""
        t = {"capability": "agent_task", "payload": {}, "risk": "passive"}
        self.assertEqual(security.classify_risk(t), "active")

    def test_explicit_destructive_still_upgrades(self):
        t = {"capability": "agent_task", "payload": {}, "risk": "destructive"}
        self.assertEqual(security.classify_risk(t), "destructive")

    def test_passive_capabilities_unchanged(self):
        """纯本地分析能力不能被误伤。"""
        for cap in ("analysis", "file_inventory", "planning", "report_writing",
                    "text_summarize", "code_review", "data_analysis"):
            with self.subTest(cap=cap):
                self.assertEqual(security.RISK_BY_CAPABILITY[cap], "passive")
                self.assertEqual(
                    security.classify_risk({"capability": cap, "payload": {}}), "passive"
                )

    def test_in_scope_task_still_allowed(self):
        """不卡流程：范围内仍自动放行（allow_active_scan_in_scope=true）。"""
        db.set_setting("security.allow_active_scan_in_scope", "true")
        proj = {"id": "pj_x", "targets": ["http://127.0.0.1:8000"]}
        t = {"capability": "agent_task", "payload": {}, "risk": "passive"}
        v = security.evaluate(t, proj, approved=False)
        self.assertTrue(v["allowed"], v["reason"])
        self.assertEqual(v["risk"], "active")

    def test_out_of_scope_blocked(self):
        proj = {"id": "pj_x", "targets": ["http://127.0.0.1:8000"]}
        t = {"capability": "agent_task",
             "payload": {"target": "http://203.0.113.9"}, "risk": "passive"}
        v = security.evaluate(t, proj, approved=False)
        self.assertFalse(v["allowed"])
        self.assertTrue(v["need_approval"])

    def test_no_targets_local_work_still_allowed(self):
        """无授权目标的纯本地项目不该被「必须声明范围」卡住。

        真打时用户一定声明 targets，那条路径走严格范围校验（上面的用例）；
        这里是代码审查 / 分析类项目的兼容豁免，限速仍由策略层生效。
        """
        proj = {"id": "pj_x", "targets": []}
        t = {"capability": "agent_task", "payload": {}, "risk": "passive"}
        v = security.evaluate(t, proj, approved=False)
        self.assertTrue(v["allowed"], v["reason"])
        self.assertEqual(v["risk"], "active")
        self.assertIn("本地工作", v["reason"])

    def test_no_targets_with_explicit_target_still_checked(self):
        """任务自己带了越界 target，即使项目没声明范围也不能放行。"""
        proj = {"id": "pj_x", "targets": []}
        t = {"capability": "agent_task",
             "payload": {"target": "http://203.0.113.9"}, "risk": "passive"}
        v = security.evaluate(t, proj, approved=False)
        self.assertFalse(v["allowed"])

    def test_turning_off_auto_allow_requires_approval(self):
        """floor 改 active 后，关开关才真正生效（此前 passive 分支会提前 return）。"""
        db.set_setting("security.allow_active_scan_in_scope", "false")
        proj = {"id": "pj_x", "targets": ["http://127.0.0.1:8000"]}
        t = {"capability": "agent_task", "payload": {}, "risk": "passive"}
        v = security.evaluate(t, proj, approved=False)
        self.assertFalse(v["allowed"])
        self.assertTrue(v["need_approval"])

    def test_rate_limit_counts_agent_task(self):
        """限速对外部 Agent 任务生效（此前 passive 直接跳过）。"""
        db.set_setting("security.allow_active_scan_in_scope", "true")
        proj = {"id": "pj_rate_probe", "targets": ["http://127.0.0.1:8000"]}
        t = {"capability": "agent_task", "payload": {}, "risk": "passive"}
        # 把限额压到 1，第二次应触发 rate_limited
        policy.DEFAULT_POLICY["rate"] = {"active_per_minute": 1}
        policy.limiter.reset()
        first = security.evaluate(t, proj, approved=False)
        second = security.evaluate(t, proj, approved=False)
        self.assertTrue(first["allowed"] or first["rate_limited"])
        self.assertTrue(second["rate_limited"], "主动任务必须计入限速")


if __name__ == "__main__":
    unittest.main()
