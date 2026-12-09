"""2026-12-09 全量代码审查修复回归测试。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend import (
    api_config,
    artifacts,
    assets,
    db,
    events,
    exploration,
    ledger,
    mcp,
    policy,
    quota,
    registry,
    retry_policy,
    security,
    usage,
    verify,
    workers,
)
from backend.engine import Orchestrator
from backend.master import planner, replanner
from tools import bridge_agent as ba


class TestReviewFixes20261209(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        db.reset_all()
        policy.limiter.reset()
        retry_policy.reset()

    def tearDown(self) -> None:
        db.reset_all()
        policy.limiter.reset()
        retry_policy.reset()

    def test_mcp_stdio_blocks_bypass_flags_and_versioned_interpreters(self) -> None:
        for cmd, args in (
            ("python", ["-cimport os"]),
            ("python3.12", ["-ic", "print(1)"]),
            ("node", ["--eval=process.exit(1)"]),
            ("php", ["-r", "echo 1;"]),
            ("perl", ["-E", "say 1"]),
        ):
            with self.subTest(cmd=cmd, args=args):
                with self.assertRaises(mcp.McpError):
                    mcp.add_server(f"s-{cmd}", "", command=cmd, args=args, transport="stdio")

    def test_security_empty_project_targets_blocks_explicit_target_passive_task(self) -> None:
        db.set_setting("agent.freedom", "false")
        res = security.evaluate(
            {"capability": "http_probe", "risk": "passive", "payload": {"target": "http://example.com/"}},
            {"id": "pj_1", "targets": []},
        )
        self.assertFalse(res["allowed"])
        self.assertTrue(res["need_approval"])

    def test_policy_checks_all_targets_ports_and_skips_rate_on_violation(self) -> None:
        policy.save_policy({"targets": {"deny_ports": [22]}, "rate": {"active_per_minute": 1}})
        res = policy.check(
            {"capability": "http_probe", "risk": "active",
             "payload": {"targets": ["http://127.0.0.1:80", "http://127.0.0.1:22"]}},
            {"id": "pj_pol", "targets": ["127.0.0.1"]},
        )
        self.assertFalse(res["allowed"])
        self.assertTrue(res["need_approval"])
        self.assertEqual(policy.limiter.usage("pj_pol"), 0)

    def test_usage_does_not_bill_generic_data_total(self) -> None:
        got = usage.from_result({"ok": True, "output": "ok", "data": {"total": 42, "output": "123"}})
        self.assertIsNone(got)

    def test_quota_counts_total_when_prompt_and_completion_zero(self) -> None:
        """总额优先：缓存读写单列的口径下 prompt+completion 会严重低计。"""
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, completion_tokens, total_tokens, cost_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "pj_q", "tk_q", "exec", "claude", 10, 5, 100, 0.01),
        )
        # 老数据 / 不报总额的执行：total_tokens=0 时回退 prompt + completion
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, completion_tokens, total_tokens, cost_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "pj_q", "tk_q", "exec", "claude", 10, 5, 0, 0.01),
        )
        # 只有 total（例如全部命中缓存的调用）也要算进去
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, completion_tokens, total_tokens, cost_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "pj_q", "tk_q", "exec", "claude", 0, 0, 80, 0.01),
        )
        self.assertEqual(quota.task_tokens("tk_q"), 100 + 15 + 80)
        self.assertEqual(quota.project_tokens("pj_q"), 100 + 15 + 80)
        self.assertEqual(quota.task_tokens("tk_other"), 0)

    def test_plan_wait_expired_increments_attempts_no_infinite_loop(self) -> None:
        orch = Orchestrator()
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
             ("pj_p", "P", "G", "[]", "Planning", "agent", db.now(), db.now()))
        old_ts = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="milliseconds")
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,attempts,meta,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             ("tk_p", "pj_p", "Plan", "planning", "Ready", 0,
              db.jdumps({"plan_phase": True, "preassigned": True}), old_ts, old_ts))
        task = db.load_task("tk_p")
        self.assertTrue(orch._plan_wait_expired(task))
        orch._handle_plan_failure(task, "timeout")
        task2 = db.load_task("tk_p")
        self.assertEqual(task2["attempts"], 1)
        self.assertFalse(orch._plan_wait_expired(task2))

    def test_replanner_trips_circuit_breaker(self) -> None:
        db.set_setting("retry.circuit.threshold", "2")
        ep = "http://127.0.0.1:9999/exec"
        ag = registry.register_agent("ag1", kind="http", endpoint=ep)
        task = {"id": "t1", "project_id": "p1", "agent_id": ag["id"], "capability": "http_probe"}
        replanner.decide(task, "HTTP 503", attempt=1, tried_agents=[])
        self.assertFalse(retry_policy.circuit_open(ep))
        replanner.decide(task, "HTTP 503", attempt=1, tried_agents=[])
        self.assertTrue(retry_policy.circuit_open(ep))

    def test_workers_claim_respects_retry_after(self) -> None:
        db.x("INSERT INTO projects(id,name,goal,targets,status,mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
             ("pj_w", "W", "G", '["127.0.0.1"]', "Running", "agent", db.now(), db.now()))
        wk = workers.register("w1", max_concurrency=2, accept="read,write,exec")
        future = (datetime.now().astimezone() + timedelta(seconds=120)).isoformat(timespec="seconds")
        db.x("INSERT INTO tasks(id,project_id,title,capability,status,payload,meta,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             ("tk_w", "pj_w", "T", "http_probe", "Ready", '{"target":"127.0.0.1"}',
              db.jdumps({"retry_after": future}), db.now(), db.now()))
        self.assertIsNone(workers.claim(wk["id"]))

    def test_verify_reclaim_stale_iso_timestamp(self) -> None:
        old_ts = (datetime.now().astimezone() - timedelta(hours=30)).isoformat(timespec="milliseconds")
        db.x("INSERT INTO findings(id,project_id,task_id,dedup_key,title,severity,status,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             ("fd_1", "pj_v", "tk_v", "k1", "SQLi", "high", "verifying", old_ts, old_ts))
        self.assertEqual(verify.reclaim_stale("pj_v", hours=24), 1)
        row = db.q1("SELECT status FROM findings WHERE id='fd_1'")
        self.assertEqual(row["status"], "open")

    def test_planner_rejects_forward_depends_on_without_crash(self) -> None:
        plan = planner._validate(
            {
                "summary": "ok",
                "steps": [
                    {"key": "s2", "title": "Second", "depends_on": ["s1"]},
                    {"key": "s1", "title": "First"},
                ],
            }
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan["steps"][0]["depends_on"], [])

    def test_artifacts_ignores_urls(self) -> None:
        self.assertEqual(artifacts.candidate_paths("see https://example.com/reports/test.json"), [])

    def test_shim_entry_argv_skips_node_exe_and_keeps_js(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "node.exe").write_text("", encoding="utf-8")
            (root / "cli.js").write_text("", encoding="utf-8")
            shim = root / "tool.cmd"
            shim.write_text('"%~dp0\\node.exe" "%~dp0\\cli.js" %*\n', encoding="utf-8")
            got = ba.shim_entry_argv(str(shim))
            self.assertEqual(len(got), 2)
            self.assertTrue(got[1].endswith("cli.js"))


if __name__ == "__main__":
    unittest.main()
