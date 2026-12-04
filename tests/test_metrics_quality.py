"""质量指标聚合、证据链关联、上下文截断可观测（P0 回归）。

全部跑在真实 SQLite 上（db.init_db + reset_all），不 mock：
指标口径写错一项，历史数据算出来的基线就是错的，mock 测不出来。
"""
from __future__ import annotations

import unittest

from backend import api, db, metrics, registry
from backend.master import reporter
from tools import bridge_agent


class MetricsTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        # reset_all 的表清单里没有 traffic_log（它是留痕表，重置业务数据时
        # 刻意保留）。测试之间必须自己清，否则证据覆盖会跨用例累积。
        db.x("DELETE FROM traffic_log")

    def _exec(self, eid, status, attempt=1, agent="ag_a", task="tk_1",
              meta=None, steps=None, project="pj_1"):
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,"
            "started_at,meta,steps) VALUES(?,?,?,?,?,?,?,?,?)",
            (eid, task, project, agent, attempt, status, db.now(),
             db.jdumps(meta or {}), db.jdumps(steps) if steps else None),
        )

    def _usage(self, task, cost, tokens=100, project="pj_1"):
        db.x(
            "INSERT INTO llm_usage(ts,project_id,task_id,purpose,model,"
            "prompt_tokens,completion_tokens,total_tokens,cost_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), project, task, "exec", "m", tokens, 0, tokens, cost),
        )

    def _traffic(self, tid, execution_id, task="tk_1", project="pj_1"):
        db.x(
            "INSERT INTO traffic_log(id,project_id,task_id,execution_id,tool,method,url,"
            "status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, project, task, execution_id, "http_probe", "GET",
             "http://127.0.0.1/x", 200, db.now()),
        )


class TestEmptyBaseline(MetricsTestBase):
    def test_empty_library_returns_zero_not_error(self):
        q = metrics.quality()
        self.assertEqual(q["scope"], "all")
        self.assertEqual(q["executions"]["total"], 0)
        self.assertEqual(q["executions"]["first_pass_rate"], 0.0)
        self.assertEqual(q["cost"]["usd"], 0.0)
        self.assertEqual(q["routing"], [])
        self.assertEqual(q["context"]["truncated_rate"], 0.0)

    def test_project_scope_is_isolated(self):
        self._exec("ex_1", "Succeeded", project="pj_1")
        self._exec("ex_2", "Failed", project="pj_2")
        self.assertEqual(metrics.quality("pj_1")["executions"]["total"], 1)
        self.assertEqual(metrics.quality("pj_2")["executions"]["succeeded"], 0)
        self.assertEqual(metrics.quality()["executions"]["total"], 2)


class TestExecutionMetrics(MetricsTestBase):
    def test_success_rate_and_first_pass_rate(self):
        self._exec("ex_1", "Succeeded", attempt=1)
        self._exec("ex_2", "Failed", attempt=1)
        self._exec("ex_3", "Succeeded", attempt=2)  # 同一任务重试后才成
        e = metrics.quality()["executions"]
        self.assertEqual(e["total"], 3)
        self.assertEqual(e["succeeded"], 2)
        self.assertEqual(e["success_rate"], round(2 / 3, 4))
        self.assertEqual(e["first_pass_total"], 2)
        self.assertEqual(e["first_pass_rate"], 0.5)

    def test_cost_per_task_and_routing(self):
        self._exec("ex_1", "Succeeded", agent="ag_a")
        self._exec("ex_2", "Failed", agent="ag_a")
        self._exec("ex_3", "Succeeded", agent="ag_b")
        self._usage("tk_1", 0.1)
        self._usage("tk_2", 0.3)
        q = metrics.quality()
        self.assertEqual(q["cost"]["usd"], 0.4)
        self.assertEqual(q["cost"]["billed_tasks"], 2)
        self.assertEqual(q["cost"]["usd_per_task"], 0.2)
        by_agent = {r["agent_id"]: r for r in q["routing"]}
        self.assertEqual(by_agent["ag_a"]["executions"], 2)
        self.assertEqual(by_agent["ag_a"]["succeeded"], 1)
        self.assertEqual(by_agent["ag_b"]["executions"], 1)

    def test_replan_events_and_avg_attempts(self):
        # tasks.title / created_at / updated_at 是 NOT NULL 且没有 DEFAULT，
        # 只插 id+attempts 会直接撞 IntegrityError。
        db.x("INSERT INTO tasks(id,project_id,title,created_at,updated_at,attempts) "
             "VALUES(?,?,?,?,?,?)", ("tk_1", "pj_1", "任务一", db.now(), db.now(), 2))
        db.x("INSERT INTO tasks(id,project_id,title,created_at,updated_at,attempts) "
             "VALUES(?,?,?,?,?,?)", ("tk_2", "pj_1", "任务二", db.now(), db.now(), 1))
        db.x("INSERT INTO events(ts,type,project_id,actor) VALUES(?,?,?,?)",
             (db.now(), "task.replanning", "pj_1", "master"))
        db.x("INSERT INTO events(ts,type,project_id,actor) VALUES(?,?,?,?)",
             (db.now(), "task.replanning", "pj_1", "master"))
        p = metrics.quality()["planning"]
        self.assertEqual(p["tasks"], 2)
        self.assertEqual(p["avg_attempts"], 1.5)
        self.assertEqual(p["replan_events"], 2)

    def test_context_truncation_is_counted(self):
        self._exec("ex_1", "Succeeded", meta={
            "context_truncated": True, "context_chars_original": 30000,
            "context_chars_final": 24000,
        })
        self._exec("ex_2", "Succeeded", meta={
            "prompt_clipped": True, "prompt_chars_original": 40000,
            "prompt_chars_final": 29000,
        })
        self._exec("ex_3", "Succeeded", meta={})
        c = metrics.quality()["context"]
        self.assertEqual(c["sampled_executions"], 3)
        self.assertEqual(c["context_truncated"], 1)
        self.assertEqual(c["argv_truncated"], 1)
        self.assertEqual(c["truncated_rate"], round(2 / 3, 4))
        # 上下文块砍掉 6000 + 命令行压缩砍掉 11000
        self.assertEqual(c["dropped_chars"], 17000)

    def test_evidence_coverage(self):
        self._exec("ex_1", "Succeeded", steps=[{"i": 1, "t": "tool", "name": "Bash"}])
        self._exec("ex_2", "Succeeded")
        self._traffic("tr_1", "ex_1")
        ev = metrics.quality()["evidence"]
        self.assertEqual(ev["with_steps"], 1)
        self.assertEqual(ev["with_traffic"], 1)


class TestTrace(MetricsTestBase):
    def test_trace_merges_steps_and_traffic(self):
        steps = [{"i": 1, "t": "tool", "name": "Bash", "input": "whoami"},
                 {"i": 2, "t": "text", "text": "ok"}]
        self._exec("ex_1", "Succeeded", steps=steps,
                  meta={"context_truncated": True})
        self._traffic("tr_1", "ex_1")
        t = metrics.trace("ex_1")
        self.assertTrue(t["found"])
        self.assertEqual(len(t["steps"]), 2)
        self.assertEqual(len(t["traffic"]), 1)
        self.assertTrue(t["traffic"][0]["execution_match"])
        kinds = {r["type"] for r in t["evidence_refs"]}
        self.assertEqual(kinds, {"traffic", "step"})
        self.assertEqual(t["context"]["context_truncated"], True)

    def test_unknown_execution_is_safe(self):
        t = metrics.trace("nope")
        self.assertFalse(t["found"])
        self.assertEqual(t["evidence_refs"], [])

    def test_context_meta_only_picks_whitelisted_keys(self):
        data = {"context_truncated": True, "prompt_clipped": True,
                "argv_tail": "secret-ish", "stderr_tail": "noise"}
        out = metrics.context_meta(data)
        self.assertEqual(set(out), {"context_truncated", "prompt_clipped"})
        self.assertNotIn("argv_tail", out)


class TestReporterEvidenceRefs(MetricsTestBase):
    def test_traffic_refs_do_not_fake_raw_evidence(self):
        """平台引用不能让高危 finding 的「待核实」标记失效。"""
        self._traffic("tr_1", "ex_1")
        out = reporter._with_evidence(
            {"id": "tk_1", "title": "探测", "capability": "web_vuln"},
            {"title": "疑似注入", "severity": "critical", "evidence": []},
        )
        self.assertEqual(out["evidence_refs"][0]["type"], "traffic")
        self.assertTrue(out.get("unverified"),
                        "挂了 traffic 索引不等于有原始请求/响应证据")


class TestBridgeContextStats(unittest.TestCase):
    def test_long_context_reports_truncation(self):
        stats: dict = {}
        bridge_agent._context_block(
            {"roe": "A" * 3000, "playbook": "B" * 30000}, stats)
        self.assertTrue(stats["context_truncated"])
        self.assertGreater(stats["context_chars_original"], 24000)
        self.assertLess(stats["context_chars_final"], stats["context_chars_original"])

    def test_empty_context_reports_clean_stats(self):
        stats: dict = {}
        self.assertEqual(bridge_agent._context_block({}, stats), "")
        self.assertFalse(stats["context_truncated"])
        self.assertEqual(stats["context_chars_original"], 0)


class TestRoutes(unittest.TestCase):
    def test_new_routes_registered(self):
        get_paths = [p.pattern for m, p, _ in api.ROUTES if m == "GET"]
        self.assertTrue(any("/api/metrics/quality" in s for s in get_paths))
        self.assertTrue(any("/trace" in s and "/api/executions/" in s for s in get_paths))


class TestMetricsRebuildOnDelete(MetricsTestBase):
    """删任务/项目会 DELETE executions，累加器必须同步重算。

    回归背景：界面曾显示 Claude Review 成功率 38%（24/9/15），明细却只有
    3 条全成功 —— 删掉的执行的计数没回滚。而路由拿成功率排序，假数字会
    把健康终端排到后面。这个 bug 光看代码看不出来，必须有测试守着。
    """
    def _agent(self, aid="wk_a"):
        db.x(
            "INSERT INTO agents(id,name,kind,status,endpoint,capabilities,tools,max_concurrency,"
            "registered_at,meta,role,parent_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, "Agent A", "remote", "online", "cli://a", "[]", "[]", 2,
             db.now(), "{}", "", ""),
        )

    def _project(self, pid, name):
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pid, name, "", "[]", "Running", "auto", "", "", db.now(), db.now()),
        )

    def test_rebuild_reconciles_after_execution_deleted(self):
        self._agent()
        self._exec("ex_1", "Succeeded", agent="wk_a")
        self._exec("ex_2", "Failed", agent="wk_a")
        # 模拟只增累加器记下的旧值（含一条后来被删的执行）
        db.x("INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,avg_latency_ms,updated_at) "
             "VALUES(?,?,?,?,?,?,?)", ("wk_a", 3, 2, 1, 0, 0, db.now()))
        changed = registry.rebuild_metrics()
        self.assertEqual(changed.get("wk_a"), 2)
        m = db.q1("SELECT total,success,failed FROM agent_metrics WHERE agent_id='wk_a'")
        self.assertEqual((m["total"], m["success"], m["failed"]), (2, 1, 1))

    def test_delete_task_triggers_rebuild(self):
        from backend import engine as engine_mod

        orch = engine_mod.Orchestrator() if hasattr(engine_mod, "Orchestrator") else engine_mod.orchestrator
        self._agent()
        self._project("pj_t", "测试")
        db.x("INSERT INTO tasks(id,project_id,title,description,task_type,capability,status,payload,"
             "output,output_data,error,attempts,meta,objective,constraints,deliverable,acceptance,"
             "current_execution_id,parent_task,blocked_reason,tokens_prompt,tokens_completion,"
             "tokens_cache,tokens_total,tokens_reported,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             ("tk_del", "pj_t", "待删任务", "", "normal", "agent_task", "Completed", "{}",
              "", "{}", "", 1, "{}", "", "[]", "", "", "", "", "", 0, 0, 0, 0, 0,
              db.now(), db.now()))
        self._exec("ex_1", "Succeeded", agent="wk_a", task="tk_del", project="pj_t")
        db.x("INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,avg_latency_ms,updated_at) "
             "VALUES(?,?,?,?,?,?,?)", ("wk_a", 5, 5, 0, 0, 0, db.now()))
        orch.delete_task("tk_del", actor="test")
        m = db.q1("SELECT total FROM agent_metrics WHERE agent_id='wk_a'")
        # 明细随任务删光 → 计数必须归零，不能留着 5 这条假账
        self.assertEqual(m["total"], 0)
        self.assertEqual(db.q("SELECT COUNT(*) n FROM executions")[0]["n"], 0)

    def test_purge_project_triggers_rebuild(self):
        self._agent()
        self._project("pj_del", "待删项目")
        self._exec("ex_1", "Succeeded", agent="wk_a", project="pj_del")
        db.x("INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,avg_latency_ms,updated_at) "
             "VALUES(?,?,?,?,?,?,?)", ("wk_a", 9, 9, 0, 0, 0, db.now()))
        api._purge_project("pj_del")
        m = db.q1("SELECT total FROM agent_metrics WHERE agent_id='wk_a'")
        self.assertEqual(m["total"], 0)


if __name__ == "__main__":
    unittest.main()
