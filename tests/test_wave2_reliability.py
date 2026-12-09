"""Wave 2（P1 可靠性）回归测试。

钉住六类真问题：
1. 拉取型任务租约 1 小时 → Worker 心跳断了任务还挂一小时；
2. claim 绕过熔断 / 黑名单 / 容量并发校验，且被前 30 条卡死；
3. 复核对熔断端点仍「原样重试」，退避时间从来没被用过；
4. 计划落库分三段自动提交，并发认领能抢跑半成品计划；
5. 桥把 404/5xx 当「队列空了」，心跳把 inflight 刷成 0，输出无上限；
6. 停桥只看看护 PID，看护死了子桥就成孤儿；`.env` 写入不幂等。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from backend import db, registry, retry_policy, workers
from backend.master import decomposer, replanner, supervisor
from tools import bridge_agent as ba
from tools import start_bridges as sb
from tools import stop_all as sa
from tools import workbuddy_token as wt


def _now_plus(seconds: int) -> str:
    return (datetime.now().astimezone() + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class _DbBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        retry_policy.reset()


class TestLeaseReclaim(_DbBase):
    def _seed(self, worker_status: str) -> str:
        db.x("INSERT INTO projects(id,name,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
             ("pj_l", "Lease", "g", "Running", db.now(), db.now()))
        db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("w1", "W1", "remote", "online", "worker", 2, db.now(), db.jdumps({})))
        db.x("INSERT INTO workers(id,name,endpoint,kind,status,last_heartbeat,inflight,"
             "capabilities,meta,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
             ("w1", "W1", "", "pull", worker_status, db.now(), 0, "[]", "{}", db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,"
             "current_execution_id,meta,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             ("tk_l", "pj_l", "T", "agent_task", "Running", "w1", 1, "ex_l", "{}",
              db.now(), db.now()))
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta,worker_id,lease_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
             ("ex_l", "tk_l", "pj_l", "w1", 1, "Running", db.now(), 0, "", "", "{}",
              "w1", _now_plus(3600)))
        return "ex_l"

    def test_offline_worker_lease_is_reclaimed_immediately(self):
        eid = self._seed("offline")
        stale = supervisor.check_timeouts()
        self.assertEqual([t["id"] for t in stale], ["tk_l"])
        row = db.q1("SELECT status, error FROM executions WHERE id=?", (eid,))
        self.assertEqual(row["status"], "Timeout")
        self.assertIn("心跳", row["error"])

    def test_online_worker_keeps_its_lease(self):
        self._seed("online")
        self.assertEqual(supervisor.check_timeouts(), [])


class TestClaimGuards(_DbBase):
    def _worker(self, wid: str, endpoint: str = "", cap: int = 3):
        db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
             "VALUES(?,?,?,?,?,?,?,?)",
             (wid, wid, "remote", "online", "worker", cap, db.now(), db.jdumps({})))
        db.x("INSERT INTO workers(id,name,endpoint,kind,status,last_heartbeat,inflight,"
             "capabilities,meta,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
             (wid, wid, endpoint, "pull", "online", db.now(), 0, "[]", "{}", db.now()))

    def _task(self, tid: str, meta: dict | None = None, payload: dict | None = None):
        db.x("INSERT OR IGNORE INTO projects(id,name,goal,status,targets,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)",
             ("pj_c", "C", "g", "Running", '["127.0.0.1"]', db.now(), db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,priority,payload,meta,"
             "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
             (tid, "pj_c", tid, "agent_task", "Ready", 5,
              db.jdumps(payload or {}), db.jdumps(meta or {}), db.now(), db.now()))

    def test_tripped_endpoint_cannot_claim(self):
        self._worker("w1", endpoint="http://127.0.0.1:9/exec")
        self._task("tk_1")
        retry_policy._ENDPOINT_COOLDOWN["http://127.0.0.1:9/exec"] = 9_999_999_999.0
        self.assertIsNone(workers.claim("w1"))

    def test_excluded_worker_cannot_reclaim(self):
        self._worker("w1")
        self._task("tk_1", meta={"excluded_agents": ["w1"]})
        self.assertIsNone(workers.claim("w1"))

    def test_claims_past_thirty_blocked_rows(self):
        self._worker("w1")
        # 前 40 条都在退避窗口里（对任何 Worker 都不可领）；第 41 条才是自由任务。
        future = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        for i in range(40):
            self._task(f"tk_b{i}", meta={"retry_after": future})
        self._task("tk_live")
        job = workers.claim("w1")
        self.assertIsNotNone(job, "扫描窗口仍是 30 条，第 41 个任务被饿死")
        self.assertEqual(job["task"]["id"], "tk_live")


class TestReplannerCircuit(_DbBase):
    def test_circuit_open_prefers_reassign(self):
        a1 = registry.register_agent("a1", kind="http", endpoint="http://127.0.0.1:9/exec")
        a2 = registry.register_agent("a2", kind="http", endpoint="http://127.0.0.1:10/exec")
        retry_policy._ENDPOINT_COOLDOWN["http://127.0.0.1:9/exec"] = 9_999_999_999.0
        task = {"id": "t1", "project_id": "p1", "capability": "http_probe",
                "agent_id": a1["id"], "payload": {}}
        out = replanner.decide(task, "HTTP 503 upstream", attempt=1, tried_agents=[a1["id"]])
        self.assertEqual(out["action"], "reassign")
        self.assertEqual(out["agent_id"], a2["id"])

    def test_retry_carries_backoff_delay(self):
        task = {"id": "t2", "project_id": "p1", "capability": "http_probe",
                "agent_id": "", "payload": {}}
        out = replanner.decide(task, "普通超时", attempt=1, tried_agents=[])
        if out["action"] == "retry":
            self.assertIn("retry_after", out)
            self.assertGreater(out["retry_after"], 0)


class TestAtomicPlan(_DbBase):
    def test_pause_for_confirm_is_in_same_transaction(self):
        db.x("INSERT INTO projects(id,name,goal,status,targets,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)",
             ("pj_p", "P", "g", "Planning", '["127.0.0.1:8000"]', db.now(), db.now()))
        plan = {"summary": "s", "steps": [
            {"key": "s1", "title": "第一步", "capability": "http_probe"},
            {"key": "s2", "title": "第二步", "capability": "http_probe", "depends_on": ["s1"]},
        ]}
        project = dict(db.q1("SELECT * FROM projects WHERE id='pj_p'"))
        project["targets"] = ["127.0.0.1:8000"]
        result = decomposer.apply_plan(project, plan, pause_for_confirm=True)
        self.assertEqual(len(result["task_ids"]), 2)
        self.assertEqual(db.q1("SELECT status FROM projects WHERE id='pj_p'")["status"], "Paused")
        edges = db.q("SELECT e.* FROM task_edges e JOIN tasks t ON t.id = e.task_id "
                       "WHERE t.project_id='pj_p'")
        self.assertEqual(len(edges), 1, "依赖边必须和任务一起落库")

    def test_child_creation_keeps_all_children(self):
        from backend.engine import Orchestrator

        db.x("INSERT INTO projects(id,name,goal,status,targets,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)",
             ("pj_k", "K", "g", "Running", '["127.0.0.1"]', db.now(), db.now()))
        db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("lead", "Lead", "native", "online", "worker", 2, db.now(), db.jdumps({"accept": ["exec"]})))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,meta,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("tk_lead", "pj_k", "Lead", "orchestrate", "Running", "{}", db.now(), db.now()))
        orch = Orchestrator()
        for i in range(3):
            orch.create_child_task("tk_lead", f"分支 {i}", actor="lead")
        meta = db.jloads(db.q1("SELECT meta FROM tasks WHERE id='tk_lead'")["meta"], {})
        self.assertEqual(len(meta["children"]), 3, "并发派生丢了子任务引用")


class TestBridgeRobustness(unittest.TestCase):
    def test_http_error_carries_status(self):
        import urllib.error

        err = urllib.error.HTTPError("http://x/api", 404, "Not Found", {}, None)  # type: ignore[arg-type]
        err.read = lambda: b'{"error":"Worker \\u672a\\u6ce8\\u518c"}'  # type: ignore[assignment]
        with mock.patch.object(ba._OPENER, "open", side_effect=err):
            out = ba.api("http://x", "/claim", {})
        self.assertEqual(out.get("_status"), 404)
        self.assertIn("error", out)

    def test_heartbeat_reports_all_inflight(self):
        sent: list[dict] = []
        hb1 = ba._Heartbeat("http://base", "w1", 0.05, 3, execution_id="ex1")
        hb2 = ba._Heartbeat("http://base", "w1", 0.05, 3, execution_id="ex2")
        # every 有下限 5s，测试里手动压小，避免真的等 5 秒
        hb1.every = hb2.every = 0.05
        with mock.patch.object(ba, "api", side_effect=lambda *a, **k: sent.append(a[2]) or {}):
            hb1.start()
            hb2.start()
            for _ in range(40):
                if sent:
                    break
                import time as _t
                _t.sleep(0.05)
            hb1.stop()
            hb2.stop()
            hb1.join(2)
            hb2.join(2)
        self.assertTrue(sent, "心跳一次都没发出去")
        last = sent[-1]
        self.assertEqual(last.get("inflight"), 2)
        self.assertEqual(sorted(last.get("inflight_ids") or []), ["ex1", "ex2"])

    def test_spawn_collect_caps_huge_output(self):
        code = "import sys\nfor _ in range(20000): sys.stdout.write('x' * 2000 + '\\n')"
        out, _err, code_rc, kind = ba._spawn_collect(
            [__import__("sys").executable, "-c", code], None, ba.clean_env(),
            None, hard_timeout=120, idle_timeout=0)
        self.assertEqual(code_rc, 0)
        self.assertEqual(kind, "")
        self.assertLessEqual(len(out), 30 * 1024 * 1024, "输出没有上限，进程会被 OOM")
        self.assertGreater(len(out), 0)


class TestStartBridgesAndStop(unittest.TestCase):
    def test_build_command_passes_platform_and_new_fields(self):
        cmd = sb.build_command({"id": "t", "provider": "dsh", "dsh_exe": r"D:\dsh\x.exe",
                                "max_turns": 5}, "py", 60, platform="http://127.0.0.1:8123")
        self.assertIn("--base", cmd)
        self.assertEqual(cmd[cmd.index("--base") + 1], "http://127.0.0.1:8123")
        self.assertIn("--dsh-exe", cmd)
        self.assertIn("--max-turns", cmd)

    def test_orphan_bridge_is_reaped_when_supervisor_dead(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            pid_file = Path(tmp) / "bridges.pid"
            pid_file.write_text(json.dumps({"supervisor": 999999, "bridges": {"t": 888888}}),
                                encoding="utf-8")
            killed: list[int] = []
            with mock.patch.object(sa, "PID_FILE", pid_file), \
                    mock.patch.object(sa, "_pid_alive", side_effect=lambda p: p == 888888), \
                    mock.patch.object(sa, "_image_contains_python", return_value=True), \
                    mock.patch.object(sa, "_kill_tree", side_effect=lambda p: killed.append(p) or True):
                self.assertTrue(sa.stop_bridges())
            self.assertEqual(killed, [888888], "看护死了但子桥没被清掉，会成为孤儿")
            self.assertFalse(pid_file.exists())


class TestEnvWrite(unittest.TestCase):
    def test_write_env_is_idempotent_and_creates_file(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            with mock.patch.object(wt, "ROOT", root):
                wt.write_env({"CODEBUDDY_AUTH_TOKEN": "a", "ACC_PRODUCT_CONFIG_V3": "b"})
                wt.write_env({"CODEBUDDY_AUTH_TOKEN": "a2", "ACC_PRODUCT_CONFIG_V3": "b2"})
            text = (root / ".env").read_text(encoding="utf-8")
        self.assertEqual(text.count("ACC_PRODUCT_CONFIG_V3="), 1, "重复写入堆叠了多行")
        self.assertIn("CODEBUDDY_AUTH_TOKEN=a2", text)
        self.assertIn("ACC_PRODUCT_CONFIG_V3=b2", text)


if __name__ == "__main__":
    unittest.main()
