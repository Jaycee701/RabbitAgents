"""Wave 3（P1/P2 安全、性能、数据正确性、MCP 生命周期）回归测试。

钉住这一轮修的十五类真问题：
1. 授权范围忽略端口：声明 8000 却能打 6379；
2. 多目标项目「任务未分配目标」直接放行，绕过破坏性审批与逐项审批开关；
3. MCP stdio 的 env 可注入 PYTHONSTARTUP / NODE_OPTIONS 这类启动即执行脚本的键；
4. MCP 直调只跑策略层、不跑范围/风险层；
5. 绑定 0.0.0.0 后任何同网段客户端都能读密钥、起 stdio MCP、探测本地 CLI；
6. 上游 output_data 把 steps/findings/raw 整份塞进每个下游任务的上下文；
7. 主 Agent 的分析产物逐任务落库，8KB/32KB 副本 × N 份任务；
8. quota 只加 prompt+completion，缓存读写单独计的口径低计 5–20 倍；
9. /api/pricing 用 parse_qs 的结果直接 str()，永远拿到 "['pj_1']"；
10. is_peak 把 UTC 时间戳当北京时间（字符串换标签不换时刻）；
11. metrics 查 agent_metrics.success_rate —— 这一列根本不存在；
12. findings.has_evidence 把平台元数据当原始证据，复核队列永远空；
13. reviewgate.get_verdict 对纯文本 input_text 做 jloads 再重查一遍；
14. 续轮判断排在报告与终态之后：每轮都留一份阶段报告、状态来回抖；
15. 移除 Worker / 读主 Agent 不清在飞任务、指标与心跳状态。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest import mock

from backend import (
    api, db, engine, findings, mcp, metrics, policy, pricing, quota, registry,
    reviewgate, security, traces, workers,
)
from backend.master import decomposer


def _task(capability: str = "port_scan", risk: str = "active", target: str = "http://127.0.0.1:8000"):
    return {
        "id": "tk_w3",
        "project_id": "pj_w3",
        "capability": capability,
        "risk": risk,
        "payload": {"target": target},
    }


def _project(targets=None):
    return {"id": "pj_w3", "targets": targets if targets is not None else ["127.0.0.1"]}


class _DbBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        db.set_setting("security.allow_active_scan_in_scope", "true")
        db.set_setting("security.require_approval_out_of_scope", "true")
        db.set_setting("agent.freedom", "false")
        policy.limiter.reset()

    def tearDown(self):
        db.set_setting("security.policy", "")
        db.set_setting("agent.freedom", "true")
        policy.limiter.reset()


# ---------------- 1. 授权范围与端口 ----------------
class TestScopePort(unittest.TestCase):
    def test_explicit_port_is_enforced(self):
        self.assertTrue(security.in_scope("127.0.0.1:8000", ["http://127.0.0.1:8000"]))
        self.assertFalse(security.in_scope("127.0.0.1:6379", ["http://127.0.0.1:8000"]))

    def test_host_only_entry_allows_any_port(self):
        self.assertTrue(security.in_scope("127.0.0.1:6379", ["127.0.0.1"]))
        self.assertTrue(security.in_scope("api.example.com:8443", ["example.com"]))

    def test_wildcard_entry_still_matches(self):
        self.assertTrue(security.in_scope("x.example.com:443", ["*.example.com"]))


# ---------------- 2. 未分配目标的风险闸门 ----------------
class TestUnassignedTargetGates(_DbBase):
    def test_destructive_always_applies_to_unassigned_task(self):
        policy.save_policy({"approval": {"destructive_always": True}})
        verdict = security.evaluate(
            _task("vuln_probe", "destructive", target=""),
            _project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertFalse(verdict["allowed"], verdict["reason"])
        self.assertTrue(verdict["need_approval"])

    def test_per_item_approval_applies_to_unassigned_task(self):
        db.set_setting("security.allow_active_scan_in_scope", "false")
        verdict = security.evaluate(
            _task("port_scan", "active", target=""),
            _project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertFalse(verdict["allowed"], verdict["reason"])
        self.assertTrue(verdict["need_approval"])

    def test_unassigned_task_allowed_when_policy_permits(self):
        verdict = security.evaluate(
            _task("port_scan", "active", target=""),
            _project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertTrue(verdict["allowed"], verdict["reason"])
        self.assertIn("未分配具体目标", verdict["reason"])


# ---------------- 3/4. MCP：危险 env 与安全层联动 ----------------
class TestMcpHardening(_DbBase):
    def test_dangerous_env_keys_rejected(self):
        for key in ("PYTHONSTARTUP", "NODE_OPTIONS", "ld_preload", "LD_PRELOAD"):
            with self.assertRaises(mcp.McpError) as ctx:
                mcp.add_server(f"srv-{key.lower()}", "", command="python",
                               transport="stdio", env={key: "x"})
            self.assertIn("危险环境变量", str(ctx.exception))

    def test_stdio_env_drops_dangerous_keys(self):
        env = mcp._stdio_env({"PYTHONPATH": "x", "SAFE_KEY": "1"})
        self.assertNotIn("PYTHONPATH", env)
        self.assertEqual(env.get("SAFE_KEY"), "1")

    def test_call_runs_security_scope_check(self):
        db.insert(
            "INSERT INTO mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,"
            "transport,command,args,env) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ms_w3", "w3srv", "", "{}", 1,
             db.jdumps([{"name": "probe", "description": "", "schema": {}}]),
             "未探测", db.now(), "http", "", "[]", "{}"),
        )
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("pj_w3", "P", "G", db.jdumps(["127.0.0.1:8000"]), "Running", "agent",
             db.now(), db.now()),
        )
        with mock.patch.object(mcp.traffic, "current_context",
                               return_value={"project_id": "pj_w3", "task_id": ""}):
            with self.assertRaises(mcp.McpError) as ctx:
                mcp.call("mcp:w3srv:probe", {"url": "http://evil.example.net:80/"})
        self.assertIn("安全策略拒绝", str(ctx.exception))


# ---------------- 5. 非回环对端不许做高危本地操作 ----------------
class _FakeHandler:
    def __init__(self, peer):
        self.client_address = (peer, 51234)


class _FakeCtx:
    def __init__(self, peer):
        self.body = {}
        self.query = {}
        self.handler = _FakeHandler(peer)
        self.errors = []

    def error(self, message, status=400):
        self.errors.append((status, message))
        return {"error": message}


class TestLoopbackAdminGuard(unittest.TestCase):
    def test_loopback_peer_allowed(self):
        self.assertTrue(api._allow_remote_admin(_FakeCtx("127.0.0.1")))

    def test_remote_peer_blocked(self):
        self.assertFalse(api._allow_remote_admin(_FakeCtx("10.1.2.3")))

    def test_env_override_allows_remote_peer(self):
        with mock.patch.dict("os.environ", {"RABBIT_ALLOW_REMOTE_ADMIN": "1"}):
            self.assertTrue(api._allow_remote_admin(_FakeCtx("10.1.2.3")))

    def test_reveal_secret_denied_for_remote_peer(self):
        ctx = _FakeCtx("10.1.2.3")
        ctx.body = {"key": "master.llm.api_key"}
        api.api_reveal_secret(ctx)
        self.assertEqual(ctx.errors[0][0], 403)
        self.assertIn("回环", ctx.errors[0][1])

    def test_stdio_mcp_add_denied_for_remote_peer(self):
        ctx = _FakeCtx("10.1.2.3")
        ctx.body = {"name": "x", "command": "python", "transport": "stdio"}
        api.api_mcp_add(ctx)
        self.assertEqual(ctx.errors[0][0], 403)


# ---------------- 6/7. Token 膨胀 ----------------
class TestTokenBloat(unittest.TestCase):
    def test_upstream_data_drops_heavy_keys(self):
        data = {
            "summary": "指纹是 nginx",
            "steps": [{"t": "tool", "v": "x" * 5000}],
            "prompt_sent": "p" * 8000,
            "findings": [{"title": "a" * 900}],
            "raw": "r" * 4000,
            "usage": {"total": 123},
        }
        out = engine._trim_upstream_data(data)
        for key in ("steps", "prompt_sent", "findings", "raw", "usage"):
            self.assertNotIn(key, out)
        self.assertEqual(out["summary"], "指纹是 nginx")

    def test_upstream_data_respects_byte_budget(self):
        data = {f"k{i}": "v" * 400 for i in range(20)}
        out = engine._trim_upstream_data(data, max_bytes=1024)
        self.assertLessEqual(len(db.jdumps(out).encode("utf-8")), 1024 + 64)
        self.assertTrue(out.get("_trimmed"))

    def test_short_assessment_kept_verbatim(self):
        items = [{"name": "A", "assessment": "适合", "sources": ["https://a"]}]
        self.assertEqual(decomposer._compact_assessment(items), items)

    def test_long_assessment_compacted(self):
        items = [{"name": f"agent{i}", "assessment": "细" * 900,
                  "sources": ["https://x", "https://y", "https://z"]} for i in range(20)]
        out = decomposer._compact_assessment(items)
        self.assertLessEqual(len(out), 16)
        self.assertLessEqual(len(out[0]["assessment"]), 240)
        self.assertEqual(len(out[0]["sources"]), 2)


# ---------------- 8. quota 口径 ----------------
class TestQuotaTotals(_DbBase):
    def _insert(self, prompt, completion, total, task_id="tk_q", project_id="pj_q"):
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, "
            "completion_tokens, total_tokens, cost_usd) VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), project_id, task_id, "exec", "claude", prompt, completion, total, 0.0),
        )

    def test_total_tokens_preferred(self):
        self._insert(10, 5, 100)
        self.assertEqual(quota.task_tokens("tk_q"), 100)
        self.assertEqual(quota.project_tokens("pj_q"), 100)

    def test_falls_back_to_prompt_plus_completion(self):
        self._insert(10, 5, 0)
        self.assertEqual(quota.task_tokens("tk_q"), 15)

    def test_total_only_row_counted(self):
        self._insert(0, 0, 80)
        self.assertEqual(quota.project_tokens("pj_q"), 80)


# ---------------- 9/10. 计价与峰谷 ----------------
class TestPricing(_DbBase):
    def test_api_pricing_parses_query_list(self):
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, "
            "completion_tokens, total_tokens, cost_usd) VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "pj_pricing", "tk_1", "exec", "deepseek-flash", 1000, 100, 1100, 0.0),
        )
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, "
            "completion_tokens, total_tokens, cost_usd) VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "pj_other", "tk_2", "exec", "deepseek-flash", 5000, 500, 5500, 0.0),
        )
        ctx = _FakeCtx("127.0.0.1")
        ctx.query = {"project_id": ["pj_pricing"]}
        body = api.api_pricing(ctx)
        # 只计价了本项目那一行：说明 query 的 list 被正确取首项，而不是 str(list)
        self.assertEqual(body["rows"], 1)

    def test_is_peak_converts_utc(self):
        # UTC 01:00 == 北京 09:00（工作日峰段起点）
        self.assertTrue(pricing.is_peak("2026-04-15T01:00:00Z"))
        # UTC 16:00 == 北京次日 00:00（空闲）
        self.assertFalse(pricing.is_peak("2026-04-15T16:00:00Z"))
        # 北京时间 10:00 显式偏移同样是峰段
        self.assertTrue(pricing.is_peak("2026-04-15T10:00:00+08:00"))
        # 周末全天空闲
        self.assertFalse(pricing.is_peak("2026-04-18T10:00:00+08:00"))


# ---------------- 11. metrics 历史成功率 ----------------
class TestMetricsHistory(_DbBase):
    def test_quality_reports_historic_success_rate(self):
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("pj_m", "M", "g", "[]", "Completed", "agent", db.now(), db.now()))
        db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("ag_m", "A", "remote", "online", "worker", 2, db.now(), "{}"))
        db.x("INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,"
             "avg_latency_ms,updated_at) VALUES(?,?,?,?,?,?,?)",
             ("ag_m", 10, 7, 3, 1000, 100, db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,"
             "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
             ("tk_m", "pj_m", "T", "recon", "Completed", "ag_m", 1, db.now(), db.now()))
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             ("ex_m", "tk_m", "pj_m", "ag_m", 1, "Succeeded", db.now(), 10, "", "", "{}"))
        data = metrics.quality("pj_m")
        row = next(r for r in data["routing"] if r["agent_id"] == "ag_m")
        self.assertAlmostEqual(row["historic_success_rate"], 0.7, places=4)


# ---------------- 12/13. 证据与复核门 ----------------
class TestEvidenceAndVerdict(_DbBase):
    def test_metadata_only_evidence_is_not_evidence(self):
        item = {"title": "x", "evidence": {"source_task_ids": ["tk_1"],
                                           "agent_ids": ["ag_1"], "title": "x"}}
        self.assertFalse(findings.has_evidence(item))

    def test_real_evidence_counts(self):
        self.assertTrue(findings.has_evidence(
            {"evidence": {"request": "GET / HTTP/1.1", "response": "HTTP/1.1 200"}}))
        self.assertTrue(findings.has_evidence({"evidence_detail": "raw dump"}))
        self.assertTrue(findings.has_evidence({"repro": "1) curl ...", "location": "/admin"}))

    def test_get_verdict_returns_plain_text_input(self):
        db.x("INSERT INTO verdict_log(id,project_id,task_id,action,agent_id,agent_name,"
             "decision,comment,input_sha256,input_text,created_at) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             ("vd_1", "pj_w3", "tk_w3", "exec", "ag_1", "A", "allow", "",
              "sha", "纯文本输入，不是 JSON", db.now()))
        row = reviewgate.get_verdict("vd_1")
        self.assertEqual(row["input_text"], "纯文本输入，不是 JSON")
        self.assertIsNone(reviewgate.get_verdict("vd_missing"))


# ---------------- 14. DB v4 索引 ----------------
class TestSchemaV4(_DbBase):
    def test_version_and_indexes(self):
        self.assertEqual(db.SCHEMA_VERSION, 4)
        names = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
        for index in ("idx_exec_status", "idx_exec_project", "idx_tasks_agent_status",
                      "idx_approvals_proj_task", "idx_memories_status_created",
                      "idx_edges_depends"):
            self.assertIn(index, names)
        ver = int(db.conn().execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(ver, 4)

    def test_close_thread_conn_reconnects(self):
        db.conn()
        db.close_thread_conn()
        self.assertIsNotNone(db.conn())


# ---------------- traces：agent_id 过滤与 N+1 ----------------
class TestTracesSearch(_DbBase):
    def _seed(self):
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("pj_t", "T", "g", "[]", "Running", "agent", db.now(), db.now()))
        for aid, name in (("ag_a", "Alice"), ("ag_b", "Bob")):
            db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
                 "VALUES(?,?,?,?,?,?,?,?)",
                 (aid, name, "remote", "online", "worker", 2, db.now(), "{}"))
            db.x("INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,"
                 "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 (f"tk_{aid}", "pj_t", f"T {aid}", "recon", "Completed", aid, 1,
                  db.now(), db.now()))
            db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,"
                 "started_at,latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (f"ex_{aid}", f"tk_{aid}", "pj_t", aid, 1, "Succeeded", db.now(), 5,
                  "发现 SQL 注入报错", "", "{}"))

    def test_agent_filter_and_name_join(self):
        self._seed()
        hits = traces.search("pj_t", "SQL 注入")
        self.assertEqual({h["agent_id"] for h in hits}, {"ag_a", "ag_b"})
        self.assertEqual({h["agent_name"] for h in hits}, {"Alice", "Bob"})
        only_a = traces.search("pj_t", "SQL 注入", agent_id="ag_a")
        self.assertEqual([h["agent_id"] for h in only_a], ["ag_a"])

    def test_for_context_caps_scan(self):
        self._seed()
        out = traces.for_context("pj_t", "tk_ag_a", "SQL 注入", limit=3)
        self.assertTrue(all("snippet" in h for h in out))


# ---------------- 续轮判断先于报告 ----------------
class TestFinishProjectOrder(_DbBase):
    def test_next_round_runs_before_report(self):
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("pj_f", "F", "g", "[]", "Running", "agent", db.now(), db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,"
             "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
             ("tk_f", "pj_f", "T", "recon", "Completed", "", 1, db.now(), db.now()))
        project = {"id": "pj_f", "targets": []}
        tasks = [{"id": "tk_f", "status": "Completed"}]
        with mock.patch("backend.exploration.next_round_decision",
                        return_value={"round": 2}) as decide, \
             mock.patch.object(engine.master, "plan_next_round",
                               return_value={"queued": True}) as plan, \
             mock.patch.object(engine.master, "report") as report:
            engine.orchestrator._finish_project(project, tasks)
        decide.assert_called_once()
        plan.assert_called_once()
        report.assert_not_called()
        row = db.q1("SELECT status FROM projects WHERE id=?", ("pj_f",))
        self.assertEqual(row["status"], "Reviewing")


# ---------------- 15. Worker 移除与主 Agent 心跳 ----------------
class TestWorkerRemoveAndMaster(_DbBase):
    def _seed_worker(self, last_heartbeat: str | None = None):
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("pj_w", "W", "g", "[]", "Running", "agent", db.now(), db.now()))
        db.x("INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("w1", "W1", "remote", "online", "master", 2, db.now(), "{}"))
        db.x("INSERT INTO workers(id,name,endpoint,kind,status,last_heartbeat,inflight,"
             "capabilities,meta,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
             ("w1", "W1", "", "pull", "online", last_heartbeat or db.now(), 1,
              "[]", "{}", db.now()))
        db.x("INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,"
             "avg_latency_ms,updated_at) VALUES(?,?,?,?,?,?,?)",
             ("w1", 3, 2, 1, 300, 100, db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,"
             "current_execution_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
             ("tk_w", "pj_w", "T", "agent_task", "Running", "w1", 1, "ex_w",
              db.now(), db.now()))
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta,worker_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             ("ex_w", "tk_w", "pj_w", "w1", 1, "Running", db.now(), 0, "", "", "{}", "w1"))

    def test_remove_cleans_inflight_and_metrics(self):
        self._seed_worker()
        self.assertTrue(workers.remove("w1"))
        task = db.q1("SELECT status, agent_id, current_execution_id FROM tasks WHERE id='tk_w'")
        self.assertEqual(task["status"], "Ready")
        self.assertIsNone(task["agent_id"])
        self.assertEqual(task["current_execution_id"], "")
        exec_row = db.q1("SELECT status FROM executions WHERE id='ex_w'")
        self.assertEqual(exec_row["status"], "Interrupted")
        self.assertIsNone(db.q1("SELECT 1 AS x FROM agent_metrics WHERE agent_id='w1'"))
        self.assertIsNone(db.q1("SELECT 1 AS x FROM workers WHERE id='w1'"))
        self.assertIsNone(db.q1("SELECT 1 AS x FROM agents WHERE id='w1'"))

    def test_get_master_reports_stale_pull_master_offline(self):
        old = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="milliseconds")
        self._seed_worker(last_heartbeat=old)
        master = registry.get_master()
        self.assertIsNotNone(master)
        self.assertEqual(master["status"], "offline")

    def test_get_master_keeps_fresh_pull_master_online(self):
        self._seed_worker(last_heartbeat=db.now())
        master = registry.get_master()
        self.assertEqual(master["status"], "online")


if __name__ == "__main__":
    unittest.main()
