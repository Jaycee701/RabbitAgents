"""编排 / ROE / 证据链 / 技能包 / 定时任务 / 多 provider / 容器驱动 的回归测试。

覆盖：
- 运行时编排（create_child_task + 上限 + 批量回传 + 急停门控）
- ROE 强制注入、per-engagement 凭据、工具 guidelines、技能包
- 证据链（evidence_refs + 无证据高危标待核实）
- 定时重扫、多 provider 目录、容器驱动参数校验
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta

from backend import config, db, engine, runtimes, security, skills
from tests import structured


def _project(status: str = "Running", targets: list[str] | None = None, roe: str = "") -> str:
    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "测试项目", "做一次安全评估", json.dumps(targets or []), status, "heuristic", roe,
         db.now(), db.now()),
    )
    return pid


def _task(project_id: str, capability: str = "agent_task", status: str = "Running",
          meta: dict | None = None, parent_task: str = "") -> str:
    tid = db.new_id("tk")
    db.insert(
        "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, risk, "
        "payload, meta, created_at, updated_at, parent_task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project_id, f"任务-{capability}", "desc", capability, status, 5, "", "{}",
         json.dumps(meta or {}), db.now(), db.now(), parent_task),
    )
    return tid


class TestOrchestrationLimits(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator
        self.pid = _project()
        self.parent = _task(self.pid, status="Running")

    def test_child_task_creation_wires_parent_and_column(self):
        child = self.orch.create_child_task(self.parent, "验证 /admin 未授权访问", capability="http_probe")
        self.assertTrue(child["id"].startswith("tk_"))
        self.assertEqual(child["parent_task"], self.parent)
        self.assertEqual(child["status"], "Ready")
        parent = db.load_task(self.parent)
        self.assertIn(child["id"], parent["meta"]["children"])

    def test_per_parent_children_limit(self):
        limit = engine.ORCH_MAX_CHILDREN
        for i in range(limit):
            self.orch.create_child_task(self.parent, f"子任务 {i}")
        with self.assertRaises(RuntimeError) as ctx:
            self.orch.create_child_task(self.parent, "再来一个")
        self.assertIn("子任务数超限", str(ctx.exception))

    def test_without_parent_task_put(self):
        # 超长 goal 应当是"参数错误"（400），不是业务冲突。
        # 2026-11-09：上限从 4000 放宽到 16000（分支描述写细不再被砍）。
        with self.assertRaises(ValueError) as ctx:
            self.orch.create_child_task(self.parent, "x" * 17000)
        self.assertIn("过长", str(ctx.exception))

    def test_empty_goal_rejected(self):
        with self.assertRaises(ValueError):
            self.orch.create_child_task(self.parent, "   ")

    def test_depth_limit(self):
        current = self.parent
        depth = 1
        while depth < engine.ORCH_MAX_DEPTH:
            child = self.orch.create_child_task(current, f"第 {depth} 层")
            db.x("UPDATE tasks SET status='Running' WHERE id=?", (child["id"],))
            current = child["id"]
            depth += 1
        with self.assertRaises(RuntimeError) as ctx:
            self.orch.create_child_task(current, "再深一层")
        self.assertIn("深度超限", str(ctx.exception))

    def test_tree_limit(self):
        saved = engine.ORCH_MAX_TREE
        engine.ORCH_MAX_TREE = 2
        try:
            self.orch.create_child_task(self.parent, "a")
            self.orch.create_child_task(self.parent, "b")
            with self.assertRaises(RuntimeError) as ctx:
                self.orch.create_child_task(self.parent, "c")
            self.assertIn("树规模超限", str(ctx.exception))
        finally:
            engine.ORCH_MAX_TREE = saved

    def test_project_must_be_running(self):
        pid = _project(status="Completed")
        parent = _task(pid, status="Running")
        with self.assertRaises(RuntimeError):
            self.orch.create_child_task(parent, "x")

    def test_capability_is_preserved_on_child_task(self):
        """白名单改写已删除：create_child_task 原样保留 lead 传入的 capability。"""
        child = self.orch.create_child_task(self.parent, "x", capability="bogus_cap")
        self.assertEqual(child["capability"], "bogus_cap")


class TestLeadReopen(unittest.TestCase):
    """lead 先跑完、分支后派生：必须能重新挂起并回传。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator
        self.pid = _project()
        self.lead = _task(self.pid, capability="orchestrate", status="Completed",
                          meta={"is_lead": True})

    def test_child_on_finished_lead_reopens_it(self):
        child = self.orch.create_child_task(self.lead, "分支取证", capability="file_inventory")
        lead = db.load_task(self.lead)
        self.assertEqual(lead["status"], "Blocked")
        self.assertTrue(lead["meta"]["await_children"])
        self.assertIn(child["id"], lead["meta"]["children"])

    def test_sweep_returns_and_lead_can_finish(self):
        child = self.orch.create_child_task(self.lead, "分支取证", capability="file_inventory")
        db.x("UPDATE tasks SET status='Completed', output='分支结论' WHERE id=?", (child["id"],))
        self.orch._orchestration_sweep()
        lead = db.load_task(self.lead)
        self.assertEqual(lead["status"], "Ready")
        self.assertFalse(lead["meta"]["await_children"])
        self.assertEqual(len(lead["meta"]["children_results"]), 1)
        # 二次派发时上下文里必须带「分支回传 + 先核对」纪律
        context = self.orch._context(lead)
        blob = json.dumps(context, ensure_ascii=False)
        self.assertIn("分支回传", blob)
        self.assertIn("先核对", blob)
        self.assertEqual(context["orchestration"]["role"], "lead")

    def test_refresh_blocked_leaves_awaiting_lead_alone(self):
        """decomposer.refresh_blocked 不能把等分支的 lead 翻回 Ready，否则空转。"""
        from backend.master import decomposer

        child = self.orch.create_child_task(self.lead, "分支取证")
        self.assertEqual(db.load_task(self.lead)["status"], "Blocked")
        decomposer.refresh_blocked(self.pid)
        self.assertEqual(db.load_task(self.lead)["status"], "Blocked")
        # 但普通 Blocked 任务仍应被正常解锁
        normal = _task(self.pid, status="Blocked")
        decomposer.refresh_blocked(self.pid)
        self.assertEqual(db.load_task(normal)["status"], "Ready")
        self.assertEqual(child["status"], "Ready")


class TestOrchestrateTool(unittest.TestCase):
    def test_native_lead_summarizes_branch_returns(self):
        result = runtimes.tool_orchestrate({"upstream": [{
            "capability": "orchestrate",
            "data": {"children": [
                {"title": "分支A", "status": "Completed", "output": "A 的结论"},
                {"title": "分支B", "status": "Failed", "error": "超时",
                 "findings": [{"title": "未授权", "severity": "high", "detail": "/x"}]},
            ]},
        }]})
        self.assertIn("1 完成 / 1 未完成", result["output"])
        self.assertIn("A 的结论", result["output"])
        self.assertIn("超时", result["output"])
        self.assertIn("HIGH", result["output"])
        self.assertEqual(result["data"]["branches"], 2)

    def test_native_lead_reports_pending_without_branches(self):
        result = runtimes.tool_orchestrate({"upstream": []})
        self.assertTrue(result["data"]["pending"])


class TestBatchReturn(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator
        self.pid = _project(targets=["127.0.0.1:8000"])
        self.parent = _task(self.pid, status="Blocked",
                            meta={"children": [], "await_children": True, "child_gate": "continue"})

    def test_pending_children_detected_until_terminal(self):
        child = _task(self.pid, status="Running", parent_task=self.parent)
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [child]}), self.parent))
        pending = self.orch._pending_children(db.load_task(self.parent))
        self.assertEqual(pending, [child])
        db.x("UPDATE tasks SET status='Completed', output='子分支结论' WHERE id=?", (child,))
        self.assertEqual(self.orch._pending_children(db.load_task(self.parent)), [])

    def test_sweep_returns_children_and_unblocks_parent(self):
        child_a = _task(self.pid, status="Completed", parent_task=self.parent)
        child_b = _task(self.pid, status="Failed", parent_task=self.parent)
        db.x("UPDATE tasks SET output='A 的结论', output_data=? WHERE id=?",
             (json.dumps({"findings": [{"title": "未授权访问", "severity": "high"}]}), child_a))
        db.x("UPDATE tasks SET error='扫描失败' WHERE id=?", (child_b,))
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [child_a, child_b], "await_children": True}), self.parent))
        self.orch._orchestration_sweep()
        parent = db.load_task(self.parent)
        self.assertEqual(parent["status"], "Ready")
        self.assertFalse(parent["meta"]["await_children"])
        results = parent["meta"]["children_results"]
        self.assertEqual(len(results), 2)
        statuses = {r["task_id"]: r["status"] for r in results}
        self.assertEqual(statuses[child_a], "Completed")
        self.assertEqual(statuses[child_b], "Failed")

    def test_sweep_leaves_parent_blocked_while_child_runs(self):
        child = _task(self.pid, status="Running", parent_task=self.parent)
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [child], "await_children": True}), self.parent))
        self.orch._orchestration_sweep()
        self.assertEqual(db.load_task(self.parent)["status"], "Blocked")

    def test_context_carries_branch_return_preamble(self):
        self.orch.create_child_task  # noqa: B018 - 只为确认方法存在
        child = _task(self.pid, status="Completed", parent_task=self.parent)
        db.x("UPDATE tasks SET output='分支结论：/admin 可直接访问' WHERE id=?", (child,))
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [child], "children_results": [{
                 "task_id": child, "title": "分支", "status": "Completed",
                 "output": "分支结论：/admin 可直接访问", "error": "", "findings": [],
             }]}), self.parent))
        context = self.orch._context(db.load_task(self.parent))
        blob = json.dumps(context, ensure_ascii=False)
        self.assertIn("分支回传", blob)
        self.assertIn("不要因这条回传自动重试", blob)
        self.assertIn("/admin 可直接访问", blob)


class TestGateStop(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator
        self.pid = _project()
        self.parent = _task(self.pid, status="Blocked",
                            meta={"children": [], "await_children": True})
        self.child_a = _task(self.pid, status="Running", parent_task=self.parent)
        self.child_b = _task(self.pid, status="Ready", parent_task=self.parent)
        self.grand = _task(self.pid, status="Running", parent_task=self.child_a)
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [self.child_a, self.child_b], "await_children": True}), self.parent))
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [self.grand]}), self.child_a))

    def test_stop_cancels_whole_subtree(self):
        result = self.orch.set_child_gate(self.parent, "stop")
        self.assertEqual(result["gate"], "stop")
        self.assertIn(self.child_a, result["cancelled"])
        self.assertIn(self.child_b, result["cancelled"])
        self.assertIn(self.grand, result["cancelled"])
        for tid in (self.child_a, self.child_b, self.grand):
            self.assertEqual(db.q1("SELECT status FROM tasks WHERE id=?", (tid,))["status"], "Cancelled")
        parent = db.load_task(self.parent)
        self.assertEqual(parent["status"], "Ready")
        self.assertFalse(parent["meta"]["await_children"])

    def test_stop_marks_running_execution_interrupted(self):
        ex = db.new_id("ex")
        db.insert(
            "INSERT INTO executions(id, task_id, project_id, agent_id, attempt, status, started_at, "
            "latency_ms, output, error, meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (ex, self.child_a, self.pid, "ag_x", 1, "Running", db.now(), 0, "", "", "{}"),
        )
        self.orch.set_child_gate(self.parent, "stop")
        self.assertEqual(db.q1("SELECT status FROM executions WHERE id=?", (ex,))["status"], "Interrupted")

    def test_continue_keeps_children_running(self):
        self.orch.set_child_gate(self.parent, "continue")
        self.assertEqual(db.q1("SELECT status FROM tasks WHERE id=?", (self.child_a,))["status"], "Running")

    def test_gate_requires_children(self):
        lonely = _task(self.pid, status="Running")
        with self.assertRaises(ValueError):
            self.orch.set_child_gate(lonely, "stop")

    def test_bad_gate_rejected(self):
        with self.assertRaises(ValueError):
            self.orch.set_child_gate(self.parent, "explode")


class TestPentestContext(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator

    def _ctx(self, task_id: str) -> dict:
        return self.orch._context(db.load_task(task_id))

    def test_roe_is_injected(self):
        pid = _project(targets=["10.0.0.5"], roe="## ROE\n- 只允许 10.0.0.0/24")
        task = _task(pid)
        context = self._ctx(task)
        self.assertIn("只允许 10.0.0.0/24", context["roe"])

    def test_default_roe_mentions_scope_and_destructive(self):
        text = engine.default_roe(["a.example.com"])
        self.assertIn("a.example.com", text)
        self.assertIn("禁止破坏性操作", text)

    def test_credentials_only_for_non_meta_tasks(self):
        pid = _project()
        db.x("UPDATE projects SET credentials=? WHERE id=?",
             (json.dumps({"admin": {"value": "P@ssw0rd"}}), pid))
        worker = _task(pid, capability="http_probe")
        meta = _task(pid, capability="report_writing")
        self.assertEqual(self._ctx(worker)["credentials"]["admin"], "P@ssw0rd")
        self.assertNotIn("credentials", self._ctx(meta))

    @structured
    def test_tool_guidelines_and_playbook_injected(self):
        pid = _project(targets=["127.0.0.1:8000"])
        task = _task(pid, capability="port_scan")
        context = self._ctx(task)
        # 2026-11-09：全端口扫描不再是违规动作，准则改成「可按需扫到全端口」
        self.assertIn("全端口", context["tool_guidelines"])
        self.assertIn("信息收集", context["playbook"])


class TestSkills(unittest.TestCase):
    def test_builtin_skills_are_listed(self):
        items = {s["name"] for s in skills.list_skills()}
        for expected in ("recon-playbook", "web-vuln-playbook", "code-audit-playbook",
                         "data-analysis-playbook", "agent-task-playbook", "report-writing-playbook"):
            self.assertIn(expected, items)

    def test_for_capability_returns_playbook_body(self):
        body = skills.for_capability("port_scan")
        self.assertIn("端口", body)
        self.assertEqual(skills.for_capability("no-such-cap"), "")

    def test_custom_overrides_builtin(self):
        custom = skills.SKILLS_DIR / skills.CUSTOM_SUBDIR
        custom.mkdir(parents=True, exist_ok=True)
        path = custom / "recon.md"
        path.write_text("---\nname: recon-playbook\ndescription: custom\ncapabilities: port_scan\n---\n\n自定义打法\n",
                        encoding="utf-8")
        try:
            self.assertIn("自定义打法", skills.for_capability("port_scan"))
            sources = {s["name"]: s["source"] for s in skills.list_skills()}
            self.assertEqual(sources["recon-playbook"], "custom")
        finally:
            path.unlink(missing_ok=True)


class TestManualTask(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator

    def test_manual_task_created_ready(self):
        pid = _project(status="Running", targets=["127.0.0.1:8000"])
        task = self.orch.create_manual_task(pid, "手工补测", "http_probe")
        self.assertEqual(task["status"], "Ready")
        self.assertEqual(task["payload"].get("target"), "127.0.0.1:8000")

    def test_unknown_capability_rejected(self):
        pid = _project()
        with self.assertRaises(ValueError):
            self.orch.create_manual_task(pid, "x", "not_a_cap")

    def test_finished_project_rejected(self):
        pid = _project(status="Completed")
        with self.assertRaises(RuntimeError):
            self.orch.create_manual_task(pid, "x", "http_probe")


class TestEvidenceChain(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_report_context_attaches_evidence_refs(self):
        from backend.master import reporter

        pid = _project()
        task = _task(pid, capability="path_discover", status="Completed")
        db.x("UPDATE tasks SET output_data=? WHERE id=?",
             (json.dumps({"findings": [{"title": "未授权访问", "severity": "high", "detail": "/admin"}]}), task))
        ctx = reporter.build_context(pid)
        finding = ctx["findings"][0]
        self.assertTrue(finding["evidence"])
        self.assertEqual(finding["evidence"][0]["task_id"], task)
        # 高危且 Agent 没给原始证据 → 标待核实
        self.assertTrue(finding.get("unverified"))

    def test_agent_supplied_evidence_is_kept_and_verified(self):
        from backend.master import reporter

        pid = _project()
        task = _task(pid, capability="vuln_probe", status="Completed")
        db.x("UPDATE tasks SET output_data=? WHERE id=?",
             (json.dumps({"findings": [{
                 "title": "SQL 注入", "severity": "critical",
                 "evidence": [{"request": "GET /id=1'", "response": "500"}],
             }]}), task))
        finding = reporter.build_context(pid)["findings"][0]
        self.assertFalse(finding.get("unverified"))
        self.assertGreaterEqual(len(finding["evidence"]), 2)

    def test_findings_table_renders_unverified_tag(self):
        from backend import templates

        table = templates._findings_table({
            "findings": [{"title": "疑似 SSRF", "severity": "high", "unverified": True,
                          "evidence": [{"task_id": "tk_1"}], "task": "探测"}],
            "stats": {"completed": 1, "total": 1},
        })
        self.assertIn("待核实", table)


class TestContainerRuntime(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.x("DELETE FROM settings WHERE key LIKE 'runtime.%'")

    def test_disabled_by_default(self):
        with self.assertRaises(runtimes.ToolError) as ctx:
            runtimes.runtime_for({"kind": "container"}).execute(
                {"payload": {"image": "alpine", "cmd": ["true"]}}, {}, {})
        self.assertIn("未启用", str(ctx.exception))

    def test_rejects_shell_string_and_bad_image(self):
        db.set_setting("runtime.container.enabled", "true")
        runtime = runtimes.runtime_for({"kind": "container"})
        with self.assertRaises(runtimes.ToolError) as ctx:
            runtime.execute({"payload": {"image": "alpine", "cmd": "sh -c 'id'"}}, {}, {})
        self.assertIn("参数数组", str(ctx.exception))
        with self.assertRaises(runtimes.ToolError) as ctx:
            runtime.execute({"payload": {"image": "alpine; rm -rf /", "cmd": ["true"]}}, {}, {})
        self.assertIn("镜像名", str(ctx.exception))
        with self.assertRaises(runtimes.ToolError) as ctx:
            runtime.execute({"payload": {"image": "alpine", "cmd": ["-v", "/:/host", "true"]}}, {}, {})
        self.assertIn("挂载", str(ctx.exception))

    def test_bridge_network_requires_opt_in(self):
        db.set_setting("runtime.container.enabled", "true")
        with self.assertRaises(runtimes.ToolError) as ctx:
            runtimes.runtime_for({"kind": "container"}).execute(
                {"payload": {"image": "alpine", "cmd": ["true"], "network": "bridge"}}, {}, {})
        self.assertIn("联网未放行", str(ctx.exception))


class TestRiskFloorForNewCapabilities(unittest.TestCase):
    def test_orchestrate_is_passive_container_exec_is_active(self):
        self.assertEqual(security.classify_risk({"capability": "orchestrate"}), "passive")
        self.assertEqual(security.classify_risk({"capability": "container_exec", "risk": "passive"}), "active")


if __name__ == "__main__":
    unittest.main()
