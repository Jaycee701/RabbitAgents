"""多 Agent 协同：分路拆分、契约字段、冲突检测。

这些用例不启动任何外部 CLI —— 纯逻辑层，钉住「协同机制本身对不对」。
真正跑两个桥并行分工的端到端验证在 test_api.py 里用 echo provider 做。
"""
from __future__ import annotations

import unittest

from backend.master import conflict, decomposer, planner


class TestContractFields(unittest.TestCase):
    """任务描述的结构化四要素：目标 / 约束 / 交付物 / 验收标准。"""

    def test_validate_keeps_contract_fields(self):
        raw = {
            "summary": "x",
            "steps": [{
                "key": "a", "title": "标题", "description": "做法",
                "objective": "达成什么", "constraints": ["不得越界", "只读"],
                "deliverable": "Markdown 报告", "acceptance": "含 3 条发现",
                "capability": "analysis", "risk": "passive", "depends_on": [], "payload": {},
            }],
        }
        out = planner._validate(raw)
        step = out["steps"][0]
        self.assertEqual(step["objective"], "达成什么")
        self.assertEqual(step["constraints"], ["不得越界", "只读"])
        self.assertEqual(step["deliverable"], "Markdown 报告")
        self.assertEqual(step["acceptance"], "含 3 条发现")

    def test_constraints_accepts_single_string(self):
        """模型有时把约束写成一句话而不是数组，要能收下。"""
        raw = {
            "summary": "x",
            "steps": [{
                "key": "a", "title": "t", "description": "d", "constraints": "只读",
                "capability": "analysis", "risk": "passive", "depends_on": [], "payload": {},
            }],
        }
        out = planner._validate(raw)
        self.assertEqual(out["steps"][0]["constraints"], ["只读"])

    def test_missing_contract_fields_default_to_empty(self):
        raw = {
            "summary": "x",
            "steps": [{"key": "a", "title": "t", "description": "d",
                       "capability": "analysis", "risk": "passive", "depends_on": [], "payload": {}}],
        }
        out = planner._validate(raw)
        step = out["steps"][0]
        self.assertEqual(step["objective"], "")
        self.assertEqual(step["constraints"], [])
        self.assertEqual(step["deliverable"], "")

    def test_deliverable_fallback_is_neutral(self):
        """没写交付物时给中性兜底 —— 但不再按 capability 分类猜测形态。

        2026-11-12 起 `DEFAULT_DELIVERABLE` 映射表已删除：平台不替任务类型
        决定该交什么，主 Agent 在计划里写的 deliverable 优先。
        """
        for cap in ("report_writing", "agent_task", "任意未知能力", ""):
            got = decomposer._guess_deliverable(cap)
            self.assertEqual(got, decomposer.DEFAULT_DELIVERABLE_TEXT)
            self.assertTrue(got, "兜底文案不能为空，否则验收无从对照")
        self.assertFalse(hasattr(decomposer, "DEFAULT_DELIVERABLE"),
                         "按能力分类的交付物映射表必须已移除")


class TestConflictDetection(unittest.TestCase):
    """分路冲突检测：宁可漏报也不误报。"""

    def test_single_lane_has_no_conflict(self):
        report = conflict.detect("不存在的项目")
        self.assertEqual(report["conflicts"], [])

    def test_severity_mismatch_is_high_conflict(self):
        """同一件事被两路评成不同严重度 → 高危冲突。"""
        from backend import db

        db.init_db()
        db.reset_all()
        pid = db.new_id("pj")
        db.insert("INSERT INTO projects(id, name, goal, targets, status, mode, created_at, updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (pid, "p", "g", "[]", "Running", "heuristic", db.now(), db.now()))
        for lane, sev in ((1, "high"), (2, "low")):
            tid = db.new_id("tk")
            db.insert(
                "INSERT INTO tasks(id, project_id, title, description, capability, status, risk, payload, "
                "output, output_data, attempts, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, pid, f"外部 Agent {lane}", "d", "agent_task", "Completed", "passive",
                 db.jdumps({"lane": lane, "lane_label": f"L{lane}"}), "out",
                 db.jdumps({"findings": [{"title": "SQL 注入", "severity": sev, "detail": "x"}]}),
                 0, db.now(), db.now()),
            )
        report = conflict.detect(pid)
        kinds = {c["kind"] for c in report["conflicts"]}
        self.assertIn("severity_mismatch", kinds)
        high = [c for c in report["conflicts"] if c["severity"] == "high"]
        self.assertTrue(high, "严重度分歧必须是高危冲突")

    def test_same_severity_is_not_a_conflict(self):
        """严重度一致不算冲突 —— 否则全是噪音。"""
        from backend import db

        db.init_db()
        db.reset_all()
        pid = db.new_id("pj")
        db.insert("INSERT INTO projects(id, name, goal, targets, status, mode, created_at, updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (pid, "p", "g", "[]", "Running", "heuristic", db.now(), db.now()))
        for lane in (1, 2):
            tid = db.new_id("tk")
            db.insert(
                "INSERT INTO tasks(id, project_id, title, description, capability, status, risk, payload, "
                "output, output_data, attempts, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, pid, f"外部 Agent {lane}", "d", "agent_task", "Completed", "passive",
                 db.jdumps({"lane": lane}), "out",
                 db.jdumps({"findings": [{"title": "SQL 注入", "severity": "high", "detail": "x"}]}),
                 0, db.now(), db.now()),
            )
        report = conflict.detect(pid)
        self.assertEqual(report["conflicts"], [])

    def test_contradiction_detected(self):
        """一路说「存在 X」、另一路说「不存在 X」→ 软冲突。"""
        from backend import db

        db.init_db()
        db.reset_all()
        pid = db.new_id("pj")
        db.insert("INSERT INTO projects(id, name, goal, targets, status, mode, created_at, updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (pid, "p", "g", "[]", "Running", "heuristic", db.now(), db.now()))
        texts = {1: "确认存在 SQL 注入，位置在 login.php", 2: "未发现 SQL 注入问题"}
        for lane, text in texts.items():
            tid = db.new_id("tk")
            db.insert(
                "INSERT INTO tasks(id, project_id, title, description, capability, status, risk, payload, "
                "output, output_data, attempts, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, pid, f"外部 Agent {lane}", "d", "agent_task", "Completed", "passive",
                 db.jdumps({"lane": lane}), text, db.jdumps({}), 0, db.now(), db.now()),
            )
        report = conflict.detect(pid)
        self.assertTrue(report["conflicts"], "互斥结论必须被检出")
        kinds = {c["kind"] for c in report["conflicts"]}
        self.assertIn("contradiction", kinds)

    def test_summary_text_is_empty_without_conflicts(self):
        self.assertEqual(conflict.summary_text({"conflicts": []}), "")
        text = conflict.summary_text({"conflicts": [{"detail": "第 1 路说 A，第 2 路说非 A",
                                                      "severity": "high"}]})
        self.assertIn("分路冲突提示", text)
        self.assertIn("第 1 路", text)


if __name__ == "__main__":
    unittest.main()
