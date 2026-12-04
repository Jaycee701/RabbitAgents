"""派发等待与失败自动重发。

这两块修的是同一类反馈里的两个断点：

1. **「显示可用但未分配」** —— 池子里全是拉取型桥（kind=remote）。
   `registry.candidates()` 对它们一律给 0 分（平台没有可推地址），
   于是 `master.route()` 返回 None，`_dispatch` 一头栽进「没有 Agent」分支：
   发 agent.none 告警，等满 120 秒把任务判失败，下游跟着级联阻塞。
   可桥在线、能力也够，下一轮 claim 就会领走 —— 这是**正常等待**，
   不是「派不出去」。

2. **「失败了为什么不能自动重新发」** —— 五层重试的预算（默认 2 次）用完后，
   status 直接写成 Failed，再没有任何代码会碰它。这里加一层独立预算的自动重发，
   只对可恢复类失败生效，并把下游被级联判死的任务一起复活。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend import db, registry, workers
from backend.engine import orchestrator
from backend.events import bus
from backend.master import decomposer


def _project(pid: str = "pj_wait", targets: str = "[]") -> None:
    now = db.now()
    db.x(
        "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pid, "等待验证", "验证", targets, "Running", "agent", "", "{}", now, now),
    )


def _task(tid: str, pid: str = "pj_wait", status: str = "Ready",
          capability: str = "agent_task", meta: dict | None = None,
          error: str = "") -> None:
    now = db.now()
    db.x(
        "INSERT INTO tasks(id,project_id,title,capability,status,risk,payload,meta,error,"
        "attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, pid, f"任务 {tid}", capability, status, "passive", "{}",
         db.jdumps(meta or {}), error, 0, now, now),
    )


def _edge(child: str, parent: str) -> None:
    db.x("INSERT OR IGNORE INTO task_edges(task_id,depends_on,relation) VALUES(?,?,?)",
         (child, parent, "sequential"))


def _reset_engine_state() -> None:
    orchestrator._tried.clear()
    orchestrator._none_events.clear()
    orchestrator._claim_events.clear()
    orchestrator._inflight.clear()


class TestPullWaiting(unittest.TestCase):
    """拉取型在线时，任务处于「等它来领」而不是「派不出去」。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project()
        self.w = workers.register("等待桥", ["agent_task"], "cli://wait", 1, "",
                                  accept="read,write,exec")
        registry.set_master(self.w["id"])

    def test_pull_waiter_found_even_when_busy(self):
        """并发满也算「会来领」—— 桥的任务动辄跑几分钟，等到槽位腾出是常态。"""
        _task("tk_a")
        # 制造一个并发满的场景：max_concurrency=1 且已有一个在跑
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             ("ex_busy", "tk_a", "pj_wait", self.w["id"], 1, "Running", db.now(), 0, "", "", "{}"))
        db.x("UPDATE tasks SET status='Assigned', current_execution_id='ex_busy' WHERE id='tk_a'")
        _task("tk_b")
        task = db.load_task("tk_b")
        waiters = orchestrator._pull_waiters(task)
        self.assertEqual([w["name"] for w in waiters], ["等待桥"])
        self.assertTrue(waiters[0]["busy"], "并发已满要标出来，文案会据此区分")

    def test_dispatch_keeps_task_ready_not_failed(self):
        """派不出去也不该死：任务留在 Ready，写清「等谁来领」。"""
        _task("tk_c")
        task = db.load_task("tk_c")
        project = db.q1("SELECT * FROM projects WHERE id='pj_wait'")
        project["targets"] = db.jloads(project.get("targets"), [])
        with patch("backend.reviewgate.enabled", return_value=False):
            orchestrator._dispatch(task, project)
        row = db.load_task("tk_c")
        self.assertEqual(row["status"], "Ready")
        self.assertIn("等待", row["error"])
        self.assertIn("等待桥", row["error"])
        self.assertTrue(db.jloads(row["meta"], {}).get("waiting_claim"),
                        "要打上等领取标记，看板据此显示而不是报错")

    def test_dispatch_never_times_out_a_waiting_pull_task(self):
        """即使 no_agent_since 已经超过 120 秒，也不能判失败 —— 桥马上就来领了。"""
        old = (datetime.now().astimezone() - timedelta(seconds=600)).isoformat(timespec="seconds")
        _task("tk_d", meta={"no_agent": True, "no_agent_since": old})
        task = db.load_task("tk_d")
        project = db.q1("SELECT * FROM projects WHERE id='pj_wait'")
        project["targets"] = db.jloads(project.get("targets"), [])
        with patch("backend.reviewgate.enabled", return_value=False):
            orchestrator._dispatch(task, project)
        row = db.load_task("tk_d")
        self.assertEqual(row["status"], "Ready", "拉取型在线时不存在「等待超时判死」")
        meta = db.jloads(row["meta"], {})
        self.assertNotIn("no_agent", meta, "等领取与「没 Agent」是互斥状态，标记要清掉")
        self.assertTrue(meta.get("waiting_claim"))

    def test_waiting_event_is_info_not_warning(self):
        _task("tk_e")
        task = db.load_task("tk_e")
        project = db.q1("SELECT * FROM projects WHERE id='pj_wait'")
        project["targets"] = db.jloads(project.get("targets"), [])
        with patch("backend.reviewgate.enabled", return_value=False):
            orchestrator._dispatch(task, project)
        events = bus.recent(50, project_id="pj_wait")
        waiting = [e for e in events if e["type"] == "agent.waiting"]
        self.assertTrue(waiting, "应当发一条 agent.waiting，让用户知道在等谁")
        self.assertEqual(waiting[-1]["level"], "info", "这是常态，不是告警")
        self.assertFalse([e for e in events if e["type"] == "agent.none"],
                         "不该再报「派不出去」")

    def test_no_agent_reason_says_waiting(self):
        _task("tk_f")
        reason = orchestrator._no_agent_reason(db.load_task("tk_f"))
        self.assertIn("等待桥", reason)
        self.assertIn("claim", reason)
        self.assertNotIn("未匹配", reason, "「可用但本轮未匹配」是误导，拉取型不是没匹配上")


class TestAutoRequeue(unittest.TestCase):
    """可恢复失败在判死前自动重发，预算独立于 attempts。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project()

    def _fail(self, tid: str, reason: str) -> dict:
        task = db.load_task(tid)
        orchestrator._handle_failure(task, reason, agent_id="")
        return db.load_task(tid)

    def test_transient_failure_is_requeued(self):
        _task("tk_r1", status="Running", meta={})
        db.x("UPDATE tasks SET attempts=2 WHERE id='tk_r1'")  # 已达 provider 层预算
        row = self._fail("tk_r1", "HTTP 502 upstream connect failed")
        self.assertEqual(row["status"], "Ready", "预算用完也要自动重发，不能直接判死")
        meta = db.jloads(row["meta"], {})
        self.assertEqual(meta.get("auto_requeues"), 1)
        until = datetime.fromisoformat(meta["retry_after"])
        self.assertGreater(until, datetime.now(until.tzinfo), "重发要带退避时间")
        events = [e["type"] for e in bus.recent(50, project_id="pj_wait")]
        self.assertIn("task.requeued", events)

    def test_requeue_budget_is_finite(self):
        _task("tk_r2", status="Running", meta={"auto_requeues": 3})
        db.x("UPDATE tasks SET attempts=2 WHERE id='tk_r2'")
        row = self._fail("tk_r2", "HTTP 503 service unavailable")
        self.assertEqual(row["status"], "Failed")
        self.assertIn("已自动重发 3 次", row["error"],
                      "预算用完要把「重试过」写进原因，否则用户以为从没重发")

    def test_intent_failure_is_not_requeued(self):
        """计划本身不对：重发多少次都一样，必须停下来让人看。"""
        _task("tk_r3", status="Running", meta={})
        db.x("UPDATE tasks SET attempts=3 WHERE id='tk_r3'")
        row = self._fail("tk_r3", "主 Agent 给的计划无法使用：解析失败")
        self.assertEqual(row["status"], "Failed")
        self.assertNotIn("auto_requeues", db.jloads(row["meta"], {}) or {})

    def test_requeue_revives_cascade_failed_dependents(self):
        _task("tk_up", status="Running", meta={})
        _task("tk_down", status="Failed", error="上游任务失败，依赖无法满足，永久阻塞")
        _edge("tk_down", "tk_up")
        db.x("UPDATE tasks SET attempts=2 WHERE id='tk_up'")
        self._fail("tk_up", "请求超时")
        down = db.load_task("tk_down")
        self.assertEqual(down["status"], "Blocked", "上游重发了，下游要回到等待队列")
        self.assertEqual(down["error"], "")


class TestManualRetryRevivesDependents(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project()

    def test_retry_task_revives_downstream(self):
        _task("tk_m1", status="Failed", error="boom")
        _task("tk_m2", status="Failed", error="上游任务失败，依赖无法满足，永久阻塞")
        _task("tk_m3", status="Failed", error="上游任务失败，依赖无法满足，永久阻塞")
        _edge("tk_m2", "tk_m1")
        _edge("tk_m3", "tk_m2")
        db.x("UPDATE tasks SET attempts=2 WHERE id='tk_m1'")
        orchestrator.retry_task("tk_m1")
        self.assertEqual(db.load_task("tk_m1")["status"], "Ready")
        # 传递闭包：A→B→C，A 复活时 C 也要活
        self.assertEqual(db.load_task("tk_m2")["status"], "Blocked")
        self.assertEqual(db.load_task("tk_m3")["status"], "Blocked")

    def test_manual_retry_resets_auto_requeue_budget(self):
        """人工重排 = 重新给一次机会，自动重发预算一起清零。"""
        _task("tk_m4", status="Failed", error="boom", meta={"auto_requeues": 3})
        orchestrator.retry_task("tk_m4")
        self.assertNotIn("auto_requeues", db.jloads(db.load_task("tk_m4")["meta"], {}))

    def test_revive_ignores_unrelated_branch(self):
        _task("tk_u1", status="Failed", error="boom")
        _task("tk_u2", status="Failed", error="上游任务失败，依赖无法满足，永久阻塞")
        self.assertEqual(decomposer.revive_dependents("pj_wait", "tk_u1"), 0,
                         "没有依赖关系就不该被动到")


class TestRetryAfterGuard(unittest.TestCase):
    """retry_after 必须对所有任务生效，而不只是 no_agent 那几个标记在时。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        _reset_engine_state()
        _project()
        self.w = workers.register("守卫桥", ["agent_task"], "cli://guard", 2, "",
                                  accept="read,write,exec")
        registry.set_master(self.w["id"])
        self._saved_size = orchestrator._executor_size
        orchestrator._executor_size = 4

    def tearDown(self):
        orchestrator._executor_size = self._saved_size

    def test_future_retry_after_is_skipped(self):
        future = (datetime.now().astimezone() + timedelta(seconds=120)).isoformat(timespec="seconds")
        _task("tk_g1", meta={"retry_after": future})
        _task("tk_g2")
        orchestrator._tick_project(db.q1("SELECT * FROM projects WHERE id='pj_wait'"))
        self.assertFalse(db.jloads(db.load_task("tk_g1")["meta"], {}).get("waiting_claim"),
                         "冷却期内的任务不该被重新评分派发")
        self.assertTrue(db.jloads(db.load_task("tk_g2")["meta"], {}).get("waiting_claim"),
                        "没有冷却的任务照常进入等领取")

    def test_route_is_registered(self):
        """批量重排接口必须真的挂上路由 —— 前端按钮点下去不能是 404。"""
        from backend import api

        paths = [p for m, p, _f in api.ROUTES if m == "POST"]
        self.assertTrue(any("retry-failed" in str(p.pattern) for p in paths),
                        "POST /api/projects/{id}/retry-failed 未注册")


if __name__ == "__main__":
    unittest.main()
