"""Todolist 视图：推进链显式化。

核心价值：任务卡住时能说清「在等谁」，而不是只显示一个 Blocked。
"""
from __future__ import annotations

import unittest

from backend import db, todolist


class TestTodolist(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "pj_todo_test"
        if db.q1("SELECT id FROM projects WHERE id=?", (self.pid,)):
            db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (self.pid,))
            db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
            db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "T", "g", "[]", "Running", db.now(), db.now()),
        )

    def tearDown(self):
        db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (self.pid,))
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def _task(self, tid: str, status: str = "Ready", meta: dict | None = None,
              blocked_reason: str = "") -> None:
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at,meta,"
            "blocked_reason) VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, self.pid, "任务" + tid, "http_probe", status, db.now(), db.now(),
             db.jdumps(meta or {}), blocked_reason),
        )

    def _edge(self, tid: str, dep: str, relation: str = "depends_on") -> None:
        db.x("INSERT OR IGNORE INTO task_edges(task_id,depends_on,relation) VALUES(?,?,?)",
             (tid, dep, relation))

    def test_empty_project(self):
        got = todolist.build(self.pid)
        self.assertEqual(got["items"], [])
        self.assertEqual(got["summary"]["total"], 0)

    def test_stage_classification(self):
        self._task("tk_a", "Completed")
        self._task("tk_b", "Running")
        self._task("tk_c", "Blocked")
        self._task("tk_d", "Ready")
        got = todolist.build(self.pid)
        stages = {i["id"]: i["stage"] for i in got["items"]}
        self.assertEqual(stages["tk_a"], todolist.STAGE_DONE)
        self.assertEqual(stages["tk_b"], todolist.STAGE_ACTIVE)
        self.assertEqual(stages["tk_c"], todolist.STAGE_WAITING)
        self.assertEqual(stages["tk_d"], todolist.STAGE_ACTIVE)

    def test_waiting_reason_computed(self):
        """在等谁 —— 平台没写 blocked_reason 时也要能算出来。"""
        self._task("tk_dep", "Running")
        self._task("tk_next", "Blocked")
        self._edge("tk_next", "tk_dep")
        got = todolist.build(self.pid)
        item = next(i for i in got["items"] if i["id"] == "tk_next")
        self.assertIn("tk_dep", item["blocked_reason"])

    def test_blocked_reason_from_db(self):
        self._task("tk_x", "Blocked", blocked_reason="等待人工审批")
        got = todolist.build(self.pid)
        item = next(i for i in got["items"] if i["id"] == "tk_x")
        self.assertEqual(item["blocked_reason"], "等待人工审批")

    def test_await_children_is_blocked_stage(self):
        self._task("tk_lead", "Blocked", meta={"await_children": True})
        got = todolist.build(self.pid)
        item = next(i for i in got["items"] if i["id"] == "tk_lead")
        self.assertEqual(item["stage"], todolist.STAGE_BLOCKED)
        self.assertIn("分支", item["blocked_reason"])

    def test_relations_shown(self):
        self._task("tk_a", "Completed")
        self._task("tk_b", "Ready")
        self._edge("tk_b", "tk_a", "derived_from")
        got = todolist.build(self.pid)
        item = next(i for i in got["items"] if i["id"] == "tk_b")
        self.assertEqual(item["relations"][0]["relation"], "derived_from")

    def test_summary_counts(self):
        self._task("tk_a", "Completed")
        self._task("tk_b", "Completed")
        self._task("tk_c", "Running")
        self._task("tk_d", "Blocked")
        s = todolist.build(self.pid)["summary"]
        self.assertEqual(s["total"], 4)
        self.assertEqual(s["done"], 2)
        self.assertEqual(s["active"], 1)
        self.assertEqual(s["waiting"], 1)
        self.assertAlmostEqual(s["progress"], 0.5)

    def test_next_actions_only_ready_with_deps_met(self):
        self._task("tk_dep", "Running")
        self._task("tk_wait", "Ready")
        self._edge("tk_wait", "tk_dep")
        self._task("tk_free", "Ready")
        nxt = todolist.next_actions(self.pid)
        ids = [i["id"] for i in nxt]
        self.assertIn("tk_free", ids)
        self.assertNotIn("tk_wait", ids, "前置未完成的不能进下一步")

    def test_no_agent_flag_is_not_rendered_as_true(self):
        """no_agent 是布尔标记，不能直接当文案渲染出 "True"。

        实际后果：看板「资产与推进」卡片上整列显示 True，用户完全看不出在等什么。
        真正的原因在 tasks.error（_dispatch 的等待分支写进去的就是人话）。
        """
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at,meta,error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("tk_wait", self.pid, "等桥的任务", "agent_task", "Ready", db.now(), db.now(),
             db.jdumps({"no_agent": True}), "等待 Claude Code、pi Agent 领取（拉取型 Agent）"),
        )
        item = next(i for i in todolist.build(self.pid)["items"] if i["id"] == "tk_wait")
        self.assertNotEqual(item["blocked_reason"], "True")
        self.assertIn("领取", item["blocked_reason"], "应当给出等待原因，而不是一个布尔值")

    def test_no_agent_without_error_gets_human_text(self):
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at,meta) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("tk_wait2", self.pid, "等桥的任务2", "agent_task", "Ready", db.now(), db.now(),
             db.jdumps({"no_agent": True})),
        )
        item = next(i for i in todolist.build(self.pid)["items"] if i["id"] == "tk_wait2")
        self.assertEqual(item["blocked_reason"], "没有可派发的 Agent")


if __name__ == "__main__":
    unittest.main()
