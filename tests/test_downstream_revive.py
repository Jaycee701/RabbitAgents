"""前置失败 → 下游判死 → 前置补完后自动复活并派发（就地，不新增任务）。

用户描述的场景
--------------
「因为前置任务失败，后面任务无法完成的，当前置任务完成我需要自动重新规划派发。
 重新规划派发任务时，直接在失败的任务里重新进行，不需要再加新的相同的任务。」

两个断点：
1. 死局收敛（engine._tick_project）会把整批 Blocked 判成
   `Failed: 上游任务失败，依赖无法满足，永久阻塞`。这一步本身是对的 ——
   否则项目永远挂在 Running。但它是**当时**成立：一旦上游补完，
   下游其实又活了。早先只有「人工重新排队 / 自动重发」这两条路会把下游
   Failed 退回 Blocked，**上游正常完成时没有任何人管下游**。
   于是用户看到：上游绿了，下游一片红，只能一个个手点重排。

2. 重新规划走 `apply_plan`，它是纯追加：同一份计划再落一次就多出一整套
   同名的任务，看板上两批一模一样的节点各跑一遍。用户明确要求「在失败的
   任务里重新进行，不需要再加新的相同的任务」。

这里钉住的就是这两条：复活必须复用原任务行（同 id、同标题），
重新规划也必须按 key/标题复用已有行。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from backend import db, workers
from backend.engine import orchestrator
from backend.events import bus
from backend.master import decomposer


def _project(pid: str = "pj_rev", status: str = "Failed") -> None:
    now = db.now()
    db.x(
        "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pid, "级联验证", "验证下游复活", "[]", status, "agent", "", "{}", now, now),
    )


def _task(tid: str, pid: str = "pj_rev", status: str = "Ready",
          title: str = "", error: str = "", plan_key: str = "",
          attempts: int = 0, output: str = "") -> None:
    now = db.now()
    payload = db.jdumps({"plan_key": plan_key} if plan_key else {})
    db.x(
        "INSERT INTO tasks(id,project_id,title,capability,status,risk,payload,meta,error,"
        "attempts,output,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, pid, title or f"任务 {tid}", "agent_task", status, "passive",
         payload, "{}", error, attempts, output, now, now),
    )


def _edge(child: str, parent: str) -> None:
    db.x("INSERT OR IGNORE INTO task_edges(task_id,depends_on,relation) VALUES(?,?,?)",
         (child, parent, "sequential"))


def _reset_engine_state() -> None:
    orchestrator._tried.clear()
    orchestrator._none_events.clear()
    orchestrator._claim_events.clear()
    orchestrator._inflight.clear()


class TestReviveAfterUpstreamSuccess(unittest.TestCase):
    """上游完成 → 下游就地复活（同 id），项目回到 Running。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project()

    def test_cascade_failed_chain_revives_in_place(self):
        """A→B→C：A 补完后 B 该 Ready、C 该 Blocked，且**不新增任何任务**。"""
        _task("tk_a", status="Completed", title="信息收集")
        _task("tk_b", status="Failed", title="漏洞验证", error=decomposer.CASCADE_FAIL)
        _task("tk_c", status="Failed", title="报告汇总", error=decomposer.CASCADE_FAIL)
        _edge("tk_b", "tk_a")
        _edge("tk_c", "tk_b")
        before = {r["id"] for r in db.q("SELECT id FROM tasks WHERE project_id='pj_rev'")}

        result = decomposer.revive_after_success("pj_rev", "tk_a")

        b = db.load_task("tk_b")
        c = db.load_task("tk_c")
        self.assertEqual(b["status"], "Ready", "前置已完成，紧邻下游该直接可派")
        self.assertEqual(b["error"], "", "级联失败原因要清掉，否则看板还在报红")
        self.assertEqual(c["status"], "Blocked", "再下游要先等 B，不能一步跳到 Ready")
        self.assertIn("等待前置完成", c["blocked_reason"])
        after = {r["id"] for r in db.q("SELECT id FROM tasks WHERE project_id='pj_rev'")}
        self.assertEqual(before, after, "复活必须复用原任务行，不能新建")
        self.assertEqual(result["revived"], 2)
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id='pj_rev'")["status"], "Running",
                         "项目收尾过了也要能重新调度，否则没人来派这些任务")

    def test_blocked_downstream_unlocks_too(self):
        """下游还停在 Blocked（没被收敛判死）时，上游完成也要解锁。"""
        _task("tk_a", status="Completed", title="信息收集")
        _task("tk_b", status="Blocked", title="漏洞验证")
        _edge("tk_b", "tk_a")
        result = decomposer.revive_after_success("pj_rev", "tk_a")
        self.assertEqual(db.load_task("tk_b")["status"], "Ready")
        self.assertEqual(result["unlocked"], 1)

    def test_unrelated_branch_untouched(self):
        """只复活真的依赖它的分支，无关的失败任务不许被顺手救活。"""
        _task("tk_a", status="Completed")
        _task("tk_x", status="Failed", error=decomposer.CASCADE_FAIL)
        _task("tk_other", status="Failed", title="另一条线", error="HTTP 502 upstream connect failed")
        _edge("tk_x", "tk_a")
        decomposer.revive_after_success("pj_rev", "tk_a")
        self.assertEqual(db.load_task("tk_x")["status"], "Ready")
        self.assertEqual(db.load_task("tk_other")["status"], "Failed",
                         "自己失败的（不是被级联判死）要靠重试策略，不该被上游一并复活")

    def test_publishes_revive_event(self):
        _task("tk_a", status="Completed")
        _task("tk_b", status="Failed", error=decomposer.CASCADE_FAIL)
        _edge("tk_b", "tk_a")
        decomposer.revive_after_success("pj_rev", "tk_a")
        events = [e["type"] for e in bus.recent(50, project_id="pj_rev")]
        self.assertIn("task.revived", events, "复活要有事件，否则界面无缘无故变绿")

    def test_cancelled_project_is_not_reopened(self):
        """取消是用户的明确决定，不能因为一个上游完成就偷偷拉回运行。"""
        db.x("UPDATE projects SET status='Cancelled' WHERE id='pj_rev'")
        _task("tk_a", status="Completed")
        _task("tk_b", status="Failed", error=decomposer.CASCADE_FAIL)
        _edge("tk_b", "tk_a")
        decomposer.revive_after_success("pj_rev", "tk_a")
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id='pj_rev'")["status"],
                         "Cancelled")


class TestSettleTriggersRevive(unittest.TestCase):
    """正常完成路径要自动触发，不能只靠人工点重排。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project(status="Running")
        self.agent = workers.register("完成者", ["agent_task"], "cli://done", 1, "",
                                      accept="read,write,exec")

    def _run_settle(self, tid: str) -> None:
        now = db.now()
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
            "latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_done", tid, "pj_rev", self.agent["id"], 1, "Running", now, 0, "", "", "{}"),
        )
        db.x("UPDATE tasks SET status='Running', agent_id=?, current_execution_id='ex_done' WHERE id=?",
             (self.agent["id"], tid))
        task = db.load_task(tid)
        with patch("backend.engine.master.review", return_value={"passed": True, "verdict": "ok"}):
            orchestrator._settle(task, self.agent, "ex_done", {"ok": True, "output": "done"})

    def test_completed_task_revives_cascade_downstream(self):
        _task("tk_up", status="Ready", title="前置")
        _task("tk_down", status="Failed", title="下游", error=decomposer.CASCADE_FAIL)
        _edge("tk_down", "tk_up")
        self._run_settle("tk_up")
        self.assertEqual(db.load_task("tk_up")["status"], "Completed")
        down = db.load_task("tk_down")
        self.assertIn(down["status"], ("Ready", "Blocked"),
                      "上游完成的那一刻就该把下游拉回来，而不是等下一个 tick 或人工干预")
        self.assertEqual(down["error"], "")


class TestReplanReusesTasks(unittest.TestCase):
    """重新规划必须就地复用，不许追加同名任务。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project(status="Running")
        self.project = db.q1("SELECT * FROM projects WHERE id='pj_rev'")

    def _plan(self, steps):
        return {"intent": "generic", "steps": steps}

    def test_same_key_reuses_existing_task(self):
        _task("tk_s1", status="Failed", title="信息收集", plan_key="s1",
              error="HTTP 502 upstream connect failed", attempts=2, output="旧产出")
        result = decomposer.apply_plan(
            self.project, self._plan([{"key": "s1", "title": "信息收集", "capability": "agent_task"}]),
            reason="replan",
        )
        rows = db.q("SELECT id,status,error,attempts,output FROM tasks WHERE project_id='pj_rev'")
        self.assertEqual(len(rows), 1, f"不该新增同名任务，实际 {[r['id'] for r in rows]}")
        self.assertEqual(rows[0]["id"], "tk_s1", "复用原任务行")
        self.assertEqual(rows[0]["status"], "Ready", "复用后要重新排队执行")
        self.assertEqual(rows[0]["error"], "", "旧的失败原因要清掉")
        self.assertEqual(rows[0]["attempts"], 0, "新的一轮，重试次数归零")
        self.assertEqual(rows[0]["output"], "", "旧产出不能带进新一轮")
        self.assertEqual(result["reused"], 1)
        self.assertEqual(result["task_ids"], ["tk_s1"])

    def test_reuses_by_title_when_key_missing(self):
        """老计划里的任务没有 plan_key，按标题认领，别再造一份。"""
        _task("tk_old", status="Failed", title="端口扫描")
        decomposer.apply_plan(
            self.project, self._plan([{"key": "s9", "title": "端口扫描", "capability": "agent_task"}]),
            reason="replan",
        )
        rows = db.q("SELECT id,status FROM tasks WHERE project_id='pj_rev'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "tk_old")
        self.assertEqual(rows[0]["status"], "Ready")

    def test_only_genuinely_new_steps_are_created(self):
        _task("tk_s1", status="Failed", title="信息收集", plan_key="s1")
        result = decomposer.apply_plan(
            self.project,
            self._plan([
                {"key": "s1", "title": "信息收集", "capability": "agent_task"},
                {"key": "s2", "title": "漏洞验证", "capability": "agent_task", "depends_on": ["s1"]},
            ]),
            reason="replan",
        )
        rows = db.q("SELECT id,title,status FROM tasks WHERE project_id='pj_rev' ORDER BY id")
        self.assertEqual(len(rows), 2, "只该补真正缺的那一步")
        self.assertEqual(result["reused"], 1)
        self.assertEqual(result["created"], 1)
        new = [r for r in rows if r["id"] != "tk_s1"][0]
        self.assertEqual(new["status"], "Blocked", "新步骤有依赖，排 Blocked")

    def test_edges_are_rebuilt_not_duplicated(self):
        """复用任务时旧边要换掉，否则同一个依赖会留下两条一模一样的边。"""
        _task("tk_s1", status="Completed", title="信息收集", plan_key="s1")
        _task("tk_s2", status="Failed", title="漏洞验证", plan_key="s2")
        _edge("tk_s2", "tk_s1")
        decomposer.apply_plan(
            self.project,
            self._plan([
                {"key": "s1", "title": "信息收集", "capability": "agent_task"},
                {"key": "s2", "title": "漏洞验证", "capability": "agent_task", "depends_on": ["s1"]},
            ]),
            reason="replan",
        )
        n = db.q1("SELECT COUNT(*) AS c FROM task_edges WHERE task_id='tk_s2' AND depends_on='tk_s1'")["c"]
        self.assertEqual(n, 1, f"边被重复插入了 {n} 条")
        self.assertEqual(db.load_task("tk_s2")["status"], "Ready",
                         "上游已完成，复用后应该直接 Ready")


class TestReplanDoesNotStall(unittest.TestCase):
    """重规划动作必须真的重排，不能停在 Retrying 没人管。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project(status="Running")

    def test_replan_marker_is_consumed_in_place(self):
        _task("tk_i", status="Retrying", title="意图不清的步骤")
        db.x("UPDATE tasks SET meta=? WHERE id='tk_i'",
             (db.jdumps({"replan_requested": True}),))
        before = db.q1("SELECT COUNT(*) AS c FROM tasks WHERE project_id='pj_rev'")["c"]
        orchestrator._tick_project(db.q1("SELECT * FROM projects WHERE id='pj_rev'"))
        task = db.load_task("tk_i")
        self.assertEqual(task["status"], "Ready", "打了重规划标记就该回到可派发")
        self.assertNotIn("replan_requested", db.jloads(task["meta"], {}), "标记要消费掉，否则每轮都重复处理")
        after = db.q1("SELECT COUNT(*) AS c FROM tasks WHERE project_id='pj_rev'")["c"]
        self.assertEqual(before, after, "重排是就地重排，不许新建任务")


class TestEndToEndThroughClaimReport(unittest.TestCase):
    """端到端：走真实的 claim / report，不直接调内部函数。

    场景就是用户描述的那条：
      A 失败 → B 卡住 → 死局收敛把 B 判死、项目收尾
      → 补跑 A 成功 → B 必须**自动**恢复并按原 task id 重新被领取执行
      → 项目收尾，任务总数始终是 2（没有多出一套同名任务）。
    """

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project(pid="pj_e2e", status="Running")
        self.worker = workers.register("e2e 桥", ["agent_task"], "cli://e2e", 2, "")

    def _tick(self):
        orchestrator._tick_project(db.q1("SELECT * FROM projects WHERE id='pj_e2e'"))

    def _claim_and_report(self, ok: bool, text: str) -> dict:
        job = workers.claim(self.worker["id"])
        self.assertIsNotNone(job, "应当能领到任务")
        tid = job["task"]["id"]
        workers.report(self.worker["id"], tid, job["execution_id"],
                       {"ok": ok, "output": text})
        return {"task_id": tid, "execution_id": job["execution_id"]}

    def test_upstream_success_auto_resumes_downstream_in_place(self):
        _task("tk_a", pid="pj_e2e", status="Ready", title="信息收集")
        _task("tk_b", pid="pj_e2e", status="Blocked", title="漏洞验证")
        _edge("tk_b", "tk_a")

        # 1) A 领走并失败（不可恢复类：直接判死，不进自动重发）
        got = self._claim_and_report(False, "不在授权范围，拒绝执行")
        self.assertEqual(got["task_id"], "tk_a")
        self.assertEqual(db.load_task("tk_a")["status"], "Failed")

        # 2) 死局收敛：B 被判死，项目收尾
        self._tick()
        b = db.load_task("tk_b")
        self.assertEqual(b["status"], "Failed", "没有任何可推进任务时该收敛，否则项目永远挂着")
        self.assertEqual(b["error"], decomposer.CASCADE_FAIL)

        # 3) 补跑 A：人工重排 → 领走 → 成功
        orchestrator.retry_task("tk_a")
        self._tick()
        got = self._claim_and_report(True, "拿到 nginx/1.18.0 与 3 个开放端口")
        self.assertEqual(got["task_id"], "tk_a")

        # 4) B 必须自动回到可领取状态，且**还是原来那条任务**
        self._tick()
        b = db.load_task("tk_b")
        self.assertEqual(b["status"], "Ready", "上游一成功，下游就该自动恢复待派发")
        self.assertNotEqual(b["error"], decomposer.CASCADE_FAIL,
                            "级联失败原因必须清掉；此时 error 里若是「等待某桥领取」属正常提示")
        rows = db.q("SELECT id FROM tasks WHERE project_id='pj_e2e'")
        self.assertEqual([r["id"] for r in rows].sort(), ["tk_a", "tk_b"].sort(),
                         "不许新增同名任务")

        # 5) B 被领取并完成 → 项目收尾
        got = self._claim_and_report(True, "未发现可利用漏洞，附证据")
        self.assertEqual(got["task_id"], "tk_b", "下游要按原 id 执行，不是新建的替身")
        self._tick()
        self.assertEqual(db.load_task("tk_b")["status"], "Completed")
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id='pj_e2e'")["status"],
                         "Completed", "两个任务都完成了，项目该收敛为完成")


    def test_downstream_revives_even_without_retry_path(self):
        """上游**不经** retry_task 直接重跑成功时，下游也必须自动恢复。

        这是修复前真正的死角：`retry_task` / 自动重发会顺手调
        `revive_dependents` 把下游退回 Blocked，所以那两条路看起来是好的。
        但如果上游是别的原因又跑起来了（桥重连后补跑、外部直接回报成功），
        下游会一直停在 Failed —— 没有任何代码会碰它。

        这里故意绕开 retry_task，验证的是「完成那一刻」的自动复活：
        断言放在 **不调用 _tick 之前**，否则下一个 tick 的 refresh_blocked
        会把功劳算错。
        """
        _task("tk_a", pid="pj_e2e", status="Ready", title="信息收集")
        _task("tk_b", pid="pj_e2e", status="Blocked", title="漏洞验证")
        _edge("tk_b", "tk_a")

        self._claim_and_report(False, "不在授权范围，拒绝执行")
        self._tick()  # 收敛：B 被判死，项目收尾
        self.assertEqual(db.load_task("tk_b")["error"], decomposer.CASCADE_FAIL)

        # 绕开 retry_task：直接把 A 放回队列并让项目重新可调度（模拟外部补跑）
        db.x("UPDATE tasks SET status='Ready', agent_id=NULL, attempts=0, error='' WHERE id='tk_a'")
        db.x("UPDATE projects SET status='Running' WHERE id='pj_e2e'")

        got = self._claim_and_report(True, "拿到 nginx/1.18.0")
        self.assertEqual(got["task_id"], "tk_a")

        b = db.load_task("tk_b")
        self.assertEqual(b["status"], "Ready",
                         "完成的那一刻就该复活下游，而不是等下一次 tick 或人工点重排")
        self.assertEqual(b["error"], "")


if __name__ == "__main__":
    unittest.main()
