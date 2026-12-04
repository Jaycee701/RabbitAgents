"""平台中立：不替 Agent 预判谁能接什么活。

用户明确的设计原则：主 Agent 负责分析与分派，其余 Agent 负责干活，
**主 Agent 也可以干活**。平台只做调度与记录，不替 Agent 判断
「这个能力该给谁」「主 Agent 该不该让路」。

之前加过的两处预判已撤销：
- candidates 里按「有没有在线拉模式 Worker」排除 native；
- claim 里主 Agent 看到「别人大概能接」就让路（还附带兜底事件）。

保留的是纯正确性修复：执行器没有实现的能力不能假成功、
失败分类与重试次数不能让任务「0 次就判死」。
"""
from __future__ import annotations

import pathlib
import unittest
from unittest.mock import patch

from backend import db, registry, retry_policy, workers


def _native(name: str, role: str = "worker") -> dict:
    return {
        "id": "ag_" + name, "name": name, "kind": "native", "role": role,
        "status": "online", "capabilities": ["agent_task"],
        "capacity_left": 4, "meta": {"accept": ["read", "exec"]},
    }


class TestNoPlatformPrejudge(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.saved = list(db.q("SELECT * FROM workers"))

    def tearDown(self):
        db.x("DELETE FROM workers")
        for w in self.saved:
            db.x(
                "INSERT OR IGNORE INTO workers(id,name,endpoint,kind,status,last_heartbeat,"
                "inflight,capabilities,meta,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                tuple(w[k] for k in ("id", "name", "endpoint", "kind", "status",
                                     "last_heartbeat", "inflight", "capabilities",
                                     "meta", "created_at")),
            )

    def test_online_worker_does_not_disable_native(self):
        """有在线桥也不该把 native 判成 0 分；桥是拉取型，本来就不参与 push。"""
        pull = {"id": "wk_neutral", "name": "在线桥", "kind": "remote", "role": "worker",
                "status": "online", "capacity_left": 0, "meta": {}}
        native = _native("本地执行器")
        task = {"capability": "recon", "payload": {}, "meta": {}}
        with patch.object(registry, "list_agents", return_value=[native, pull]), \
             patch.object(registry, "get_master", return_value=None):
            out = registry.candidates(task)
        scores = {c["agent"]["id"]: c["score"] for c in out}
        self.assertGreater(scores[native["id"]], 0, "native 不应被在线桥的存在排除")
        self.assertEqual(scores[pull["id"]], 0.0, "拉取型 Worker 只能自己 claim")
        rejected = next(c["rejected"] for c in out if c["agent"]["id"] == pull["id"])
        self.assertIn("拉取模式", rejected)
        # 推模式候选按客观指标降序，不含任何能力/标签分项
        ranked = [c["score"] for c in out]
        self.assertEqual(ranked, sorted(ranked, reverse=True))
        for item in out:
            if item.get("parts"):
                self.assertEqual(set(item["parts"]), {"history", "load", "success_rate", "speed"})

    def test_master_can_take_normal_task(self):
        """主 Agent 也是执行者：普通任务里它是正常推模式候选，不需要「兜底」标签。"""
        master = dict(_native("主控", role="master"), kind="http",
                      endpoint="http://127.0.0.1:9999/execute")
        worker = _native("下属")
        task = {"capability": "recon", "payload": {}, "meta": {}}
        with patch.object(registry, "list_agents", return_value=[master, worker]), \
             patch.object(registry, "get_master", return_value={"id": master["id"]}):
            out = registry.candidates(task)
        scores = {c["agent"]["id"]: c["score"] for c in out}
        self.assertGreater(scores[master["id"]], 0, "主 Agent 应能参与普通任务评分")

    def test_external_cli_task_waits_for_pull_worker(self):
        """`agent_task` 是执行通道标记：未分配时才不给推模式候选。

        一旦主 Agent 分配（payload.assigned_agent）或 lead 偏好
        （meta.prefer_executor），特例让路 —— 那是它们自己的判断，照常评分。
        """
        native = _native("本地执行器")
        other = _native("另一个执行器")

        def _rank(task):
            with patch.object(registry, "list_agents", return_value=[native, other]), \
                 patch.object(registry, "get_master", return_value=None):
                return {c["agent"]["id"]: c for c in registry.candidates(task)}

        # 未分配：全部 0 分，等拉取型 Worker 自己 claim
        idle = _rank({"capability": "agent_task", "payload": {}, "meta": {}})
        self.assertTrue(idle)
        for item in idle.values():
            self.assertEqual(item["score"], 0.0)
            self.assertIn("外部 CLI 任务", item["rejected"])

        # 主 Agent 分配：被分配者正常参与推模式评分
        named = _rank({"capability": "agent_task",
                       "payload": {"assigned_agent": native["id"]}, "meta": {}})
        self.assertGreater(named[native["id"]]["score"], 0)
        self.assertEqual(named[native["id"]]["agent"]["id"], native["id"])

        # lead 偏好：同样走正常评分，且偏好者加权
        preferred = _rank({"capability": "agent_task", "payload": {},
                           "meta": {"prefer_executor": other["id"]}})
        self.assertGreater(preferred[other["id"]]["score"], 0)
        self.assertGreater(preferred[other["id"]]["score"], preferred[native["id"]]["score"])

    def test_meta_task_still_only_master(self):
        """元任务仍只归主 Agent —— 这是汇总职责，不是对执行者的预判。"""
        master = dict(_native("主控2", role="master"), kind="http",
                      endpoint="http://127.0.0.1:9999/execute")
        worker = _native("下属2")
        task = {"capability": "report_writing", "payload": {}, "meta": {}}
        with patch.object(registry, "list_agents", return_value=[master, worker]), \
             patch.object(registry, "get_master", return_value={"id": master["id"]}):
            out = registry.candidates(task)
        scores = {c["agent"]["id"]: c["score"] for c in out}
        self.assertGreater(scores[master["id"]], 0)
        self.assertEqual(scores[worker["id"]], 0.0)


class TestRetryDefaults(unittest.TestCase):
    """保留：纯正确性修复（与角色策略无关）。"""

    def test_provider_and_circuit_have_nonzero_attempts(self):
        self.assertGreaterEqual(retry_policy.attempts_for("provider"), 1)
        self.assertGreaterEqual(retry_policy.attempts_for("circuit"), 1)

    def test_not_implemented_is_reassignable(self):
        err = ("[目标指纹识别] 平台内置执行器没有「agent_task」的工具实现，"
               "不能算完成。请改派具备该能力的外部 Agent")
        self.assertEqual(retry_policy.classify(err), retry_policy.CONNECT)
        self.assertGreaterEqual(retry_policy.attempts_for(retry_policy.classify(err)), 1)

    def test_other_categories_unchanged(self):
        self.assertEqual(retry_policy.classify("HTTP 503"), retry_policy.PROVIDER)
        self.assertEqual(retry_policy.classify("请求超时"), retry_policy.CONNECT)
        self.assertEqual(retry_policy.classify("主 Agent 给的计划无法使用"), retry_policy.INTENT)


class TestProjectWorkspace(unittest.TestCase):
    """执行者的工作目录必须是项目专属目录，不能是代码仓库根（2026-11-13 实测污染）。"""

    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_claim_carries_per_project_workspace(self):
        pid = "pj_ws_test"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "p", "g", "[]", "Running", "pending", "", db.now(), db.now()))
        w = workers.register(name="W", endpoint="cli://x", max_concurrency=2)
        db.insert(
            "INSERT INTO tasks(id,project_id,title,description,capability,status,created_at,"
            "updated_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            ("tk_ws", pid, "t", "d", "analysis", "Ready", db.now(), db.now(),
             db.jdumps({"assigned_agent": w["id"]})))

        got = workers.claim(w["id"], limit=5)
        self.assertIsNotNone(got)
        ws = got["project"]["workspace"]
        self.assertIn(pid, ws, "工作目录应按 project_id 隔离")
        self.assertTrue(pathlib.Path(ws).is_dir(), "目录应被自动创建")
        self.assertNotEqual(pathlib.Path(ws).resolve(), pathlib.Path(".").resolve())

    def test_claim_carries_project_mcp_servers(self):
        """派活时必须把项目勾选的 MCP Server 带给桥。

        2026-11-19 用户原话「勾选 burp 后 agent 会连接 burp 改包发包」，
        但链路上有两处静默断裂，这是第二处：job["project"] 里没有 mcp_servers，
        桥读到的永远是空 → 执行提示词里没有 Burp 段 → 勾了等于没勾。
        """
        pid = "pj_mcp_carry"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at,mcp_servers) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pid, "p", "g", "[]", "Running", "pending", "", db.now(), db.now(),
             db.jdumps(["burp"])))
        w = workers.register(name="WM", endpoint="cli://x", max_concurrency=2)
        db.insert(
            "INSERT INTO tasks(id,project_id,title,description,capability,status,created_at,"
            "updated_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            ("tk_mcp_carry", pid, "t", "d", "analysis", "Ready", db.now(), db.now(),
             db.jdumps({"assigned_agent": w["id"]})))

        got = workers.claim(w["id"], limit=5)
        self.assertIsNotNone(got)
        self.assertEqual(got["project"].get("mcp_servers"), ["burp"],
                         "桥靠这个字段决定要不要往提示词里写 Burp 用法")


class TestLaneDoesNotBlockNamedAssignee(unittest.TestCase):
    """lane 是分路分组，不是锁：被点名的人不该被同 lane 的别人挡住。

    2026-11-13 真实故障：主 Agent 把「公开面情报」「基线采集」「静态审读」三个
    不同任务都标成 lane=1，dsh 占住 lane 1 后，pi 的 Ready 任务卡了几分钟没人能领。
    """

    def setUp(self):
        db.init_db()
        db.reset_all()

    def _setup(self):
        pid = "pj_lane"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "p", "g", "[]", "Running", "pending", "", db.now(), db.now()))
        busy = workers.register(name="占位终端", endpoint="cli://a", max_concurrency=2)
        free = workers.register(name="空闲终端", endpoint="cli://b", max_concurrency=2)
        # 同 lane=1：一个已被占位终端领走，一个 Ready 且明确指派给空闲终端
        for tid, aid, status in (("tk_busy", busy["id"], "Assigned"), ("tk_free", free["id"], "Ready")):
            db.insert(
                "INSERT INTO tasks(id,project_id,title,description,capability,status,agent_id,"
                "created_at,updated_at,payload) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (tid, pid, tid, "d", "analysis", status, aid, db.now(), db.now(),
                 db.jdumps({"assigned_agent": aid, "lane": 1})))
        return free

    def test_named_worker_can_claim_even_if_lane_taken(self):
        free = self._setup()
        got = workers.claim(free["id"], limit=5)
        self.assertIsNotNone(got, "被点名的空闲终端应该能领到 lane 1 上属于它的任务")
        self.assertEqual(got["task"]["id"], "tk_free")


class TestFallbackNoise(unittest.TestCase):
    """在线拉取型被点名者不该被误报「不可用」（2026-11-13 真实跑出来的刷屏噪音）。

    candidates() 对 remote Worker 恒给 0 分（它没有可推地址，由自己 claim），
    所以「全 0 分」不等于「被点名者不可用」。旧逻辑每次 tick 都播一条
    task.reassign_fallback，实际下一秒那个 Worker 就把活领走了。
    """

    def setUp(self):
        db.init_db()
        db.reset_all()

    def _task(self, wid: str) -> dict:
        pid, tid = "pj_fallback", "tk_fallback"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "p", "g", "[]", "Running", "pending", "", db.now(), db.now()))
        db.insert(
            "INSERT INTO tasks(id,project_id,title,description,capability,status,created_at,updated_at,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, pid, "探测", "d", "analysis", "Ready", db.now(), db.now(),
             db.jdumps({"assigned_agent": wid})))
        return db.parse_task(db.q1("SELECT * FROM tasks WHERE id=?", (tid,)))

    def _fallback_count(self) -> int:
        return int(db.q1(
            "SELECT COUNT(*) AS n FROM events WHERE type='task.reassign_fallback'")["n"])

    def test_online_pull_assignee_does_not_trigger_false_alarm(self):
        w = workers.register(name="Pull Worker", endpoint="cli://x", max_concurrency=1)
        out = registry.candidates(self._task(w["id"]))
        self.assertEqual([i for i in out if i.get("score")], [])
        self.assertEqual(self._fallback_count(), 0,
                         "在线拉取型被点名者会自己 claim，全 0 分是正常路径")

    def test_offline_assignee_reports_once(self):
        w = workers.register(name="Pull Worker", endpoint="cli://x", max_concurrency=1)
        registry.update_agent(w["id"], status="offline")
        task = self._task(w["id"])
        registry.candidates(task)
        registry.candidates(task)  # 重复 tick 不该再刷一条
        self.assertEqual(self._fallback_count(), 1, "离线才播，且同一任务只播一次")


if __name__ == "__main__":
    unittest.main()
