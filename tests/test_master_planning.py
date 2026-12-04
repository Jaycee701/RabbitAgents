"""端到端：主 Agent 拆解 → 平台落库 → 按它的指派派发。

这条链路的关键不是「能拆出任务」，而是**拆分和分派真的由主 Agent 决定**：
- 它说拆 3 步，就落 3 步（不是平台的模板骨架）；
- 它说某步给 A，路由就得给 A（不是平台按能力重算一遍）。

如果只测「能返回计划」，很容易做出一个「解析了但没人听」的假功能 ——
主 Agent 的 assign_to 写进 payload 就没人管了，界面上看起来一切正常。
"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend import db, engine, registry
from backend.master.core import master as rabbit_master
from tests import _api_helpers as api_h
from tests.test_api import TEST_AGENT_ID, call, ensure_test_agent, wait_project


def setUpModule():  # noqa: N802
    """复用存活服务；没有才自起（全量跑时避免服务实例累积拖垮进程）。"""
    if not _server_alive():
        api_h.start_test_server()
    ensure_test_agent(make_master=False)


def _server_alive() -> bool:
    try:
        status, _ = call("GET", "/api/health")
        return status == 200
    except Exception:  # noqa: BLE001
        return False


class _PlannerHandler(BaseHTTPRequestHandler):
    """假的主 Agent：收 POST {task, context}，按预设脚本返回计划文本。"""

    script: dict = {}
    seen: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        _PlannerHandler.seen.append(body)
        reply = _PlannerHandler.script.get("reply", "")
        payload = json.dumps({"ok": True, "output": reply}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静音
        return


class TestMasterAgentPlanning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _PlannerHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.endpoint = f"http://127.0.0.1:{cls.port}/execute"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        ensure_test_agent(make_master=False)
        _PlannerHandler.seen = []

    def tearDown(self):
        # 一定要把主 Agent 摘掉：后面的用例默认走平台启发式
        call("DELETE", "/api/agents/master", None)

    def _make_master(self, reply: str) -> str:
        _PlannerHandler.script["reply"] = reply
        status, body = call("POST", "/api/agents", {
            "name": "规划主 Agent", "kind": "http", "endpoint": self.endpoint,
            "capabilities": ["agent_task"], "status": "online",
        })
        self.assertEqual(status, 200, body)
        aid = body["agent"]["id"]
        self.assertEqual(call("POST", f"/api/agents/{aid}/master", {})[0], 200)
        return aid

    def _plan(self, steps: list[dict]) -> str:
        return "```json\n" + json.dumps(
            {"summary": "按主 Agent 的判断拆", "steps": steps}, ensure_ascii=False
        ) + "\n```"

    def test_plan_steps_come_from_master_not_template(self):
        """落库的任务数与标题，必须来自主 Agent 给的计划。"""
        aid = self._make_master(self._plan([
            {"key": "s1", "title": "先摸清现状", "capability": "agent_task", "objective": "摸清"},
            {"key": "s2", "title": "再给出方案", "capability": "agent_task", "depends_on": ["s1"]},
        ]))
        try:
            status, body = call("POST", "/api/projects", {
                "name": "主 Agent 拆解", "goal": "随便一个目标", "autostart": True,
            })
            self.assertEqual(status, 200, body)
            pid = body["project"]["id"]
            _, proj = call("GET", f"/api/projects/{pid}")
            titles = [t["title"] for t in proj["project"]["tasks"]]
            self.assertEqual(titles, ["先摸清现状", "再给出方案"],
                             "任务标题应当原样来自主 Agent，而不是平台模板")
            # 平台规划器不该被调用：它没有产生这批节点
            self.assertNotEqual(proj["project"].get("mode"), "heuristic")
        finally:
            call("DELETE", f"/api/agents/{aid}")
            try:
                call("POST", f"/api/projects/{pid}/cancel", {})
            except Exception:  # noqa: BLE001
                pass

    def test_assignment_is_respected_by_router(self):
        """主 Agent 说「这步给测试执行器」，路由就必须给它。

        能力用 `analysis` 而不是 `agent_task`：测试执行器是 native 型，
        声明的是 analysis/http_probe 这类具体能力，没有 agent_task。
        用 agent_task 会触发「没人能做 → 主 Agent 兜底」，
        那是另一条正确但不同的分支（见 test_fallback_when_assignee_incapable）。
        """
        aid = self._make_master(self._plan([
            {"key": "s1", "title": "指定派发的活", "capability": "analysis",
             "assign_to": "测试执行器"},
        ]))
        try:
            status, body = call("POST", "/api/projects", {
                "name": "指派验证", "goal": "验证分派", "autostart": True,
            })
            self.assertEqual(status, 200, body)
            pid = body["project"]["id"]
            _, proj = call("GET", f"/api/projects/{pid}")
            task = proj["project"]["tasks"][0]
            self.assertEqual(task["payload"].get("assigned_agent"), TEST_AGENT_ID,
                             "主 Agent 的指派要落到 payload.assigned_agent")

            from backend import registry

            ranked = registry.candidates(task)
            top = next((r for r in ranked if r.get("score")), None)
            self.assertIsNotNone(top)
            self.assertEqual(top["agent"]["id"], TEST_AGENT_ID,
                             "路由必须尊重主 Agent 的指派，而不是重新按能力算一遍")
        finally:
            call("DELETE", f"/api/agents/{aid}")
            try:
                call("POST", f"/api/projects/{pid}/cancel", {})
            except Exception:  # noqa: BLE001
                pass

    def test_bad_plan_fails_loudly(self):
        """主 Agent 交出不可解析的东西时，项目创建要失败并说明原因。"""
        aid = self._make_master("我觉得这个目标还需要再讨论一下。")
        try:
            status, body = call("POST", "/api/projects", {
                "name": "垃圾计划", "goal": "随便", "autostart": True,
            })
            self.assertEqual(status, 500)
            self.assertIn("JSON", body["error"])
        finally:
            call("DELETE", f"/api/agents/{aid}")

    def test_prompt_carries_roster(self):
        """发给主 Agent 的请求里必须带可指派名单，否则它无法分派。"""
        aid = self._make_master(self._plan([
            {"key": "s1", "title": "干活", "capability": "agent_task"},
        ]))
        try:
            call("POST", "/api/projects", {"name": "提示词检查", "goal": "看提示词", "autostart": True})
            self.assertTrue(_PlannerHandler.seen, "主 Agent 应当收到规划请求")
            # 只认规划请求：主 Agent 现在也会被派活（可以给自己分任务），
            # 残留项目派过来的 task 执行也会进 seen，直接取 seen[0] 会抓错包。
            plan_reqs = [
                s for s in _PlannerHandler.seen
                if (s.get("task") or {}).get("capability") == "planning"
            ]
            self.assertTrue(plan_reqs, f"没收到 planning 请求，收到的是：{[ (s.get('task') or {}).get('capability') for s in _PlannerHandler.seen ]}")
            sent = plan_reqs[0]
            text = json.dumps(sent, ensure_ascii=False)
            self.assertIn("可指派名单", text)
            self.assertIn("测试执行器", text, "名单里要有真实的 Agent 名字")
            # 主 Agent 自己也在名单里，并带「（你自己）」标注 —— 它要能给自己派活。
            self.assertIn("（你自己）", text)
        finally:
            call("DELETE", f"/api/agents/{aid}")


class TestPullModeLoop(unittest.TestCase):
    """目标驱动循环的拉取型闭环（2026-12-02 优化补 E2E）。

    拉取型主 Agent（kind=remote）的续轮规划是**异步**的：收尾流程把覆盖账本
    交给它 → 它领走 planning 任务 → 回报续拆计划或宣布收尾 → _settle_plan
    推回 Running 或 exhaust。这里按真实契约串起两半：plan_next_round 排队 +
    _settle_plan 结算，不依赖 exploration 的决策启发式（那是另一层）。
    """

    def setUp(self):
        ensure_test_agent(make_master=False)

    def tearDown(self):
        call("DELETE", "/api/agents/master", None)

    def _project(self) -> dict:
        status, body = call("POST", "/api/projects", {
            "name": "拉取型闭环", "goal": "把目标测透", "autostart": False,
        })
        self.assertEqual(status, 200, body)
        return body["project"]

    def _register_remote_master(self) -> str:
        status, body = call("POST", "/api/agents", {
            "name": "拉取型主 Agent", "kind": "remote",
            "endpoint": "http://127.0.0.1:9/plan", "capabilities": ["planning"],
            "status": "online",
        })
        self.assertEqual(status, 200, body)
        aid = body["agent"]["id"]
        self.assertEqual(call("POST", f"/api/agents/{aid}/master", {})[0], 200)
        return aid

    def test_plan_next_round_queues_for_remote_master(self):
        """remote 型主 Agent：排队第 2 轮 planning 任务，项目回 Planning。"""
        self._register_remote_master()
        project = self._project()
        decision = {"round": 2, "untested": [{"kind": "host", "value": "资产A"}],
                    "coverage_done": 3}
        out = rabbit_master.plan_next_round(project, decision)
        self.assertTrue(out.get("queued"), f"remote 主 Agent 应被排队：{out}")
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id=?",
                              (project["id"],))["status"], "Planning")
        task = db.q1(
            "SELECT * FROM tasks WHERE project_id=? AND capability='planning'",
            (project["id"],))
        self.assertIsNotNone(task, "应当落一条 planning 任务")
        self.assertEqual(db.jloads(task["meta"], {}).get("round"), 2)
        self.assertEqual(db.q1("SELECT value FROM settings WHERE key=?",
                               (f"loop.round:{project['id']}",))["value"], "2")

    def test_plan_next_round_skips_synchronous_master(self):
        """http 型主 Agent 是同步的：自动续轮跳过并留痕（不阻塞收尾）。"""
        status, body = call("POST", "/api/agents", {
            "name": "同步主 Agent", "kind": "http",
            "endpoint": "http://127.0.0.1:9/plan", "capabilities": ["planning"],
        })
        self.assertEqual(status, 200, body)
        call("POST", f"/api/agents/{body['agent']['id']}/master", {})
        project = self._project()
        out = rabbit_master.plan_next_round(project, {"round": 2})
        self.assertFalse(out.get("queued"))
        self.assertEqual(out.get("reason"), "not-remote")

    def _settle(self, pid: str, plan_task_id: str, output: str) -> dict:
        """模拟主 Agent 回报：直接调 _settle_plan（引擎在真实 tick 里就这么调）。"""
        task = db.q1("SELECT * FROM tasks WHERE id=?", (plan_task_id,))
        execution = db.q1(
            "SELECT * FROM executions WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (plan_task_id,))
        if not execution:
            execution = {"id": "ex_fake", "latency_ms": 100}
        return engine.orchestrator._settle_plan(task, execution,
                                                {"ok": True, "output": output})

    def test_settle_round_done_exits_loop(self):
        """宣布收尾（round_done）：规划任务自毁、项目回 Running → 下一 tick 正常收尾。"""
        self._register_remote_master()
        project = self._project()
        rabbit_master.plan_next_round(project, {"round": 2})
        plan_task = db.q1(
            "SELECT id FROM tasks WHERE project_id=? AND capability='planning'",
            (project["id"],))
        out = self._settle(project["id"], plan_task["id"],
                          '{"summary": "测透了", "round_done": true, "steps": []}')
        self.assertTrue(out.get("round_done"), out)
        self.assertIsNone(db.q1("SELECT * FROM tasks WHERE id=?",
                                (plan_task["id"],)), "规划任务应自毁")
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id=?",
                              (project["id"],))["status"], "Running")
        types = [e["type"] for e in db.q(
            "SELECT type FROM events WHERE project_id=? ORDER BY id",
            (project["id"],))]
        self.assertIn("loop.done", types)

    def test_settle_continuation_plan_creates_round2_tasks(self):
        """回报续拆计划：子任务落库、项目回 Running（闭环另一半）。"""
        self._register_remote_master()
        project = self._project()
        rabbit_master.plan_next_round(project, {"round": 2})
        plan_task = db.q1(
            "SELECT id FROM tasks WHERE project_id=? AND capability='planning'",
            (project["id"],))
        out = self._settle(project["id"], plan_task["id"],
                           '{"summary": "再补一轮", "steps": '
                           '[{"key": "r2s1", "title": "第二轮的活", '
                           '"capability": "analysis"}]}')
        self.assertFalse(out.get("round_done"))
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id=?",
                               (project["id"],))["status"], "Running")
        new_tasks = db.q("SELECT title FROM tasks WHERE project_id=?",
                         (project["id"],))
        # 第 2 轮任务的标题带「[第2轮]」前缀（key/title 隔离防与上轮撞名）
        self.assertTrue(any(t["title"].endswith("第二轮的活") for t in new_tasks),
                        f"续拆计划应落库新任务，实际：{[t['title'] for t in new_tasks]}")


if __name__ == "__main__":
    unittest.main()
