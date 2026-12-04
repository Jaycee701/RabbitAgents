"""状态对账的回归用例：执行记录与任务状态撕裂时能自愈。

为什么值得单独测
================
`_settle` 的写入是「先任务 Completed → 再执行 Succeeded」，两步之间没有事务。
任何一个环节断掉（进程重启、库锁、回报被判旧 attempt 丢弃），都会留下撕裂。
其中「任务 Running / 执行 Succeeded」最恶心：任务不在 Ready 里，调度器不管；
执行已结束，超时判定也不管 —— **永久卡死**，界面上就是进度永远差一格。

这些用例直接造出撕裂状态再调 `_reconcile_states()`，不依赖 tick 的 10s 节流，
所以跑得快、也不受调度器行为干扰。
"""
from __future__ import annotations

import json
import unittest

from backend import db, engine


def _project(status: str = "Running") -> str:
    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "对账测试", "验证状态自愈", "[]", status, "agent", "", db.now(), db.now()),
    )
    return pid


def _task(project_id: str, status: str = "Running", exec_id: str = "") -> str:
    tid = db.new_id("tk")
    db.insert(
        "INSERT INTO tasks(id, project_id, title, description, task_type, capability, status, "
        "priority, risk, payload, meta, created_at, updated_at, current_execution_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project_id, "对账任务", "d", "generic", "recon", status, 5, "passive",
         "{}", json.dumps({}), db.now(), db.now(), exec_id),
    )
    return tid


def _exec(task_id: str, status: str = "Succeeded", output: str = "已跑完的结果") -> str:
    eid = db.new_id("ex")
    db.insert(
        "INSERT INTO executions(id, project_id, task_id, agent_id, worker_id, status, started_at, "
        "finished_at, output) VALUES(?,?,?,?,?,?,?,?,?)",
        (eid, "pj_x", task_id, "ag_x", "ag_x", status, db.now(),
         db.now() if status != "Running" else None, output),
    )
    return eid


class TestReconcileStates(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_running_task_with_succeeded_exec_becomes_completed(self):
        """任务 Running / 执行 Succeeded —— 最恶心的一种，必须自动补齐。"""
        pid = _project()
        tid = _task(pid, status="Running")
        eid = _exec(tid, "Succeeded", "扫描完成，开放 1 个端口")
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (eid, tid))

        fixed = engine.orchestrator._reconcile_states()

        row = db.q1("SELECT status, output FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["status"], "Completed", "执行成功，任务就该收在 Completed")
        self.assertIn("扫描完成", row["output"] or "", "执行产出要一并补回去，不能只剩个状态")
        self.assertTrue(any(f["task_id"] == tid for f in fixed), f"应记录修复动作：{fixed}")

    def test_running_task_with_interrupted_exec_goes_back_to_ready(self):
        """执行被判作废（旧 attempt / 人工重排队），任务应退回 Ready 重排。"""
        pid = _project()
        tid = _task(pid, status="Running")
        eid = _exec(tid, "Interrupted")
        db.x("UPDATE tasks SET current_execution_id=?, agent_id='ag_x' WHERE id=?", (eid, tid))

        engine.orchestrator._reconcile_states()

        row = db.q1("SELECT status, agent_id, current_execution_id FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["status"], "Ready", "作废的执行不该把任务判死，退回待派发")
        self.assertEqual(row["current_execution_id"] or "", "", "要清掉失效的执行引用")

    def test_completed_task_with_running_exec_closes_the_exec(self):
        """任务已 Completed / 执行还 Running —— 崩在两步之间，把执行记录收尾。"""
        pid = _project(status="Completed")
        tid = _task(pid, status="Completed")
        eid = _exec(tid, "Running")
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (eid, tid))

        engine.orchestrator._reconcile_states()

        row = db.q1("SELECT status FROM executions WHERE id=?", (eid,))
        self.assertEqual(row["status"], "Succeeded", "任务已完成，执行记录应回填成功")
        task = db.q1("SELECT status FROM tasks WHERE id=?", (tid,))
        self.assertEqual(task["status"], "Completed", "不能反过来把已完成的任务改回去")

    def test_healthy_task_is_untouched(self):
        """正常在跑的任务不能被对账误伤 —— 这是最容易写出事故的地方。"""
        pid = _project()
        tid = _task(pid, status="Running")
        eid = _exec(tid, "Running")
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (eid, tid))

        fixed = engine.orchestrator._reconcile_states()

        row = db.q1("SELECT status FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["status"], "Running", "执行还在跑，任务就该继续 Running")
        self.assertEqual(fixed, [], "没有任何撕裂时不该产生修复动作")

    def test_stale_exec_from_old_attempt_is_ignored(self):
        """不是当前这次执行的记录，一概不碰（旧 attempt 的残留）。"""
        pid = _project()
        tid = _task(pid, status="Running")
        old_eid = _exec(tid, "Succeeded")
        cur_eid = _exec(tid, "Running")
        # current 指向新的那次，老的 Succeeded 只是历史
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (cur_eid, tid))

        fixed = engine.orchestrator._reconcile_states()

        row = db.q1("SELECT status FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["status"], "Running", "只认 current_execution_id，旧记录不该影响判断")
        self.assertEqual(fixed, [])

    def test_reconcile_is_idempotent(self):
        """重复跑不出重复修复 —— 否则事件流会被刷屏。"""
        pid = _project()
        tid = _task(pid, status="Running")
        eid = _exec(tid, "Succeeded")
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (eid, tid))

        first = engine.orchestrator._reconcile_states()
        second = engine.orchestrator._reconcile_states()

        self.assertTrue(first)
        self.assertEqual(second, [], "第二次已无撕裂可修，应当什么都不做")


if __name__ == "__main__":
    unittest.main()
