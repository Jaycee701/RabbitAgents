"""回归测试：本轮审计发现并修复的缺陷，一条测试钉住一个。

这些用例都跑纯逻辑/DB（不起 HTTP），所以能进 `unittest discover` 且很快。
"""
from __future__ import annotations

import threading
import unittest

from backend import config, db, mcp, policy, security, templates
from backend.engine import orchestrator
from backend.master import decomposer, planner, reviewer
from backend.registry import record_result, update_agent


def _project(pid: str = "pj_reg", targets: list[str] | None = None) -> dict:
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (pid, "回归项目", "做一件事", db.jdumps(targets or []), "Running", "heuristic", db.now(), db.now()),
    )
    return {"id": pid, "targets": targets or []}


def _task(tid: str = "tk_reg", **over) -> dict:
    row = {
        "id": tid, "project_id": "pj_reg", "title": "任务", "description": "", "capability": "http_probe",
        "status": "Assigned", "agent_id": "ag_reg", "priority": 5, "risk": "passive",
        "payload": db.jdumps({"target": "http://127.0.0.1:8000"}), "output": "", "output_data": "{}",
        "error": "", "attempts": 1, "meta": "{}", "created_at": db.now(), "updated_at": db.now(),
    }
    row.update(over)
    cols = ", ".join(row)
    marks = ",".join("?" * len(row))
    db.insert(f"INSERT INTO tasks({cols}) VALUES({marks})", tuple(row.values()))
    return db.load_task(tid) or {}


class TestOfflineAgentNotRouted(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_offline_master_is_not_used_as_fallback(self):
        """主 Agent 下线后，兜底逻辑不能再把普通任务派给它。

        以前 candidates() 的 fallback 只看 capacity_left，不看 status，
        点「下线」后任务照样被派过去执行 —— 界面显示离线，实际还在干活。
        """
        from backend import registry

        db.insert(
            "INSERT INTO agents(id, name, kind, endpoint, capabilities, tools, status, max_concurrency, "
            "registered_at, last_health_at, meta, role, parent_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ag_off", "离线主 Agent", "native", "", db.jdumps(["analysis"]), "[]", "offline",
             2, db.now(), None, "{}", "master", ""),
        )
        task = {"id": "tk_off", "capability": "analysis", "risk": "passive", "payload": {}, "title": "t"}
        ranked = registry.candidates(task)
        self.assertFalse([r for r in ranked if r.get("score")], ranked)


class TestDbSeeding(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_default_settings_are_seeded(self):
        """默认配置项必须真的落库：这段代码曾被误缩进进一个提前 return 的分支里。"""
        keys = {row["key"] for row in db.q("SELECT key FROM settings")}
        self.assertTrue(set(config.DEFAULT_SETTINGS) <= keys, set(config.DEFAULT_SETTINGS) - keys)


class TestRiskFloor(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        policy.limiter.reset()

    def test_active_capability_cannot_be_downgraded_to_passive(self):
        self.assertEqual(
            security.classify_risk({"capability": "port_scan", "risk": "passive"}), "active"
        )

    def test_passive_local_capability_stays_passive(self):
        self.assertEqual(
            security.classify_risk({"capability": "file_inventory", "risk": "passive"}), "passive"
        )

    def test_passive_task_with_out_of_scope_target_needs_approval(self):
        verdict = security.evaluate(
            {"id": "tk", "capability": "http_probe", "risk": "passive",
             "payload": {"target": "http://10.9.9.9"}},
            {"id": "pj", "targets": ["127.0.0.1"]},
        )
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])


class TestPlannerLanes(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

class TestDecomposerPreflight(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_cyclic_plan_is_rejected_before_any_task_is_written(self):
        project = _project()
        plan = {"intent": "generic", "steps": [
            {"key": "a", "title": "A", "capability": "analysis", "depends_on": ["b"]},
            {"key": "b", "title": "B", "capability": "analysis", "depends_on": ["a"]},
        ]}
        with self.assertRaises(RuntimeError):
            decomposer.apply_plan(project, plan)
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM tasks")["n"], 0)
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM plan_versions")["n"], 0)

    def test_unknown_dependency_is_rejected(self):
        project = _project()
        plan = {"steps": [
            {"key": "a", "title": "A", "capability": "analysis", "depends_on": ["nope"]},
        ]}
        with self.assertRaises(RuntimeError):
            decomposer.apply_plan(project, plan)


class TestReviewerGate(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_placeholder_analysis_is_not_completed(self):
        verdict = reviewer.review(
            {"capability": "analysis", "title": "结构分析", "deliverable": "分析结论", "acceptance": ""},
            {"ok": True, "output": "汇总 0 个上游结论：\n- 无上游结果", "data": {}},
        )
        self.assertFalse(verdict["passed"])

    def test_single_heading_report_is_accepted(self):
        verdict = reviewer.review(
            {"capability": "report_writing", "title": "审查报告",
             "deliverable": "Markdown 报告（含章节结构）", "acceptance": ""},
            {"ok": True, "output": "## 结论\n\n未发现高危问题，建议保持现有配置。", "data": {}},
        )
        self.assertTrue(verdict["passed"], verdict)


class TestSettlementGeneration(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def _seed(self) -> tuple[dict, str]:
        _project()
        task = _task(current_execution_id="ex_new", status="Assigned")
        for eid in ("ex_old", "ex_new"):
            db.insert(
                "INSERT INTO executions(id, task_id, project_id, agent_id, attempt, status, started_at, "
                "latency_ms, output, error, meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (eid, task["id"], "pj_reg", "ag_reg", 1, "Running", db.now(), 0, "", "", "{}"),
            )
        return task, "ex_old"

    def test_stale_execution_cannot_settle_current_attempt(self):
        task, old = self._seed()
        outcome = orchestrator.settle_remote(
            task["id"], old, {"ok": True, "output": "旧 attempt 的迟到结果", "data": {}}
        )
        self.assertFalse(outcome["ok"])
        fresh = db.load_task(task["id"]) or {}
        self.assertEqual(fresh["status"], "Assigned")
        self.assertEqual(fresh["output"], "")
        self.assertEqual(db.q1("SELECT status FROM executions WHERE id=?", (old,))["status"], "Interrupted")


class TestMetricsAtomic(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.x("INSERT OR IGNORE INTO agent_metrics(agent_id, updated_at) VALUES(?,?)", ("ag_m", db.now()))

    def test_concurrent_record_result_does_not_lose_updates(self):
        def worker():
            for _ in range(20):
                record_result("ag_m", True, 10)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total = db.q1("SELECT total FROM agent_metrics WHERE agent_id=?", ("ag_m",))["total"]
        self.assertEqual(total, 160)


class TestAgentUpdateValidation(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.insert(
            "INSERT INTO agents(id, name, kind, endpoint, capabilities, tools, status, max_concurrency, "
            "registered_at, meta) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("ag_v", "验证 Agent", "native", "", "[]", "[]", "online", 2, db.now(), "{}"),
        )

    def test_non_int_concurrency_is_rejected_and_db_stays_clean(self):
        with self.assertRaises(ValueError):
            update_agent("ag_v", max_concurrency="two")
        self.assertEqual(int(db.q1("SELECT max_concurrency FROM agents WHERE id=?", ("ag_v",))["max_concurrency"]), 2)

    def test_bad_status_is_rejected(self):
        with self.assertRaises(ValueError):
            update_agent("ag_v", status={"x": 1})


class TestMcpHardening(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_file_url_rejected(self):
        with self.assertRaises(mcp.McpError):
            mcp.add_server("f", "file:///C:/Windows/win.ini")

    def test_shell_command_rejected(self):
        with self.assertRaises(mcp.McpError):
            mcp.add_server("s", "", transport="stdio", command="cmd.exe", args=["/c", "echo x"])


class TestTemplateSeverity(unittest.TestCase):
    def test_chinese_severity_is_normalized_and_sorted(self):
        ctx = {
            "project": {"name": "p", "goal": "g", "targets": [], "mode": "heuristic"},
            "tasks": [], "findings": [
                {"severity": "高危", "title": "注入"},
                {"severity": "LOW", "title": "版本泄露"},
            ],
            "risk_level": "高危", "risk_score": 90, "generated_at": "",
            "stats": {"total": 1, "completed": 1, "failed": 0, "executions": 1,
                      "avg_latency": 1, "agents": "-", "mode": "heuristic", "tokens": 0},
        }
        body, _ = templates.render("security", ctx)
        self.assertLess(body.index("注入"), body.index("版本泄露"))
        self.assertIn("| HIGH |", body)
        self.assertEqual(templates.normalize_severity("高危"), "high")


if __name__ == "__main__":
    unittest.main()
