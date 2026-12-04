"""Token 用量：归一口径 + 记账 + 任务级展示字段。

设计底线（见 backend/usage.py）：
1. **只做归一，不做估算** —— 执行器没报用量就返回 None，界面显示「未上报」，
   绝不写 0（写 0 等于编数字，用户会以为这个任务几乎没花钱）。
2. **缓存口径因家而异** —— Anthropic 的 input_tokens 不含缓存（要另加），
   OpenAI/DeepSeek 的 prompt_tokens 含缓存（再算一遍就重复计数）。判据是
   有没有出现 cache_read_input_tokens 这类 Anthropic 专有字段。
3. **任务上累加、账上分桶** —— 一个任务可能被重试多次，每次都是真实开销；
   llm_usage 按 task_id 记，才能回答「这个任务花了多少、重试几次共花多少」。
"""
from __future__ import annotations

import unittest

from backend import api, db, quota
from backend.engine import orchestrator
from backend import usage


class TestNormalize(unittest.TestCase):
    def test_claude_keeps_cache_separate(self):
        # Anthropic：input_tokens 不含缓存读，total 必须加回 cache。
        got = usage.normalize({
            "input_tokens": 1000, "output_tokens": 200,
            "cache_read_input_tokens": 300, "cache_creation_input_tokens": 50,
        })
        self.assertEqual(got["prompt"], 1000)
        self.assertEqual(got["completion"], 200)
        self.assertEqual(got["cache"], 350)
        self.assertEqual(got["total"], 1000 + 200 + 350)

    def test_openai_cache_is_subset(self):
        # OpenAI/DeepSeek：prompt_tokens 已含缓存，再算一遍会重复。
        got = usage.normalize({
            "prompt_tokens": 1000, "completion_tokens": 200,
            "prompt_cache_hit_tokens": 300,
        })
        self.assertEqual(got["cache"], 300)
        self.assertEqual(got["total"], 1000 + 200)  # 缓存不另加

    def test_codex_cached_input(self):
        got = usage.normalize({
            "input_tokens": 900, "output_tokens": 100, "cached_input_tokens": 400,
        })
        self.assertEqual(got["total"], 1000)

    def test_gemini_stats(self):
        got = usage.normalize({
            "promptTokenCount": 120, "candidatesTokenCount": 30, "totalTokenCount": 150,
        })
        self.assertEqual(got["prompt"], 120)
        self.assertEqual(got["completion"], 30)
        self.assertEqual(got["total"], 150)

    def test_generic_total_trusted(self):
        # 执行器给了 total 就信它（它最清楚自己的计费口径）。
        got = usage.normalize({"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 35})
        self.assertEqual(got["total"], 35)

    def test_total_smaller_than_parts_falls_back(self):
        # 给了 total 却小于分项之和：宁可改回分项之和，不显示「总数<输入」的怪数。
        got = usage.normalize({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 10})
        self.assertEqual(got["total"], 150)

    def test_no_token_fields_returns_none(self):
        # 没有半个 token 字段 → 不是用量，返回 None（界面走「未上报」分支）。
        self.assertIsNone(usage.normalize({"model": "claude", "something": "x"}))
        self.assertIsNone(usage.normalize({}))
        self.assertIsNone(usage.normalize(None))

    def test_string_numbers_accepted(self):
        got = usage.normalize({"prompt_tokens": "1,000", "completion_tokens": "200"})
        self.assertEqual(got["prompt"], 1000)
        self.assertEqual(got["completion"], 200)

    def test_cost_carried(self):
        got = usage.normalize({"prompt_tokens": 10, "completion_tokens": 20, "cost_usd": "0.0123"})
        self.assertAlmostEqual(got["cost_usd"], 0.0123)


class TestFromResult(unittest.TestCase):
    def test_via_steps_done(self):
        # 现有 4 个桥都把收尾用量放进 steps 的 t=="done" 步骤（claude 用 usage，gemini 用 stats）。
        result = {
            "ok": True,
            "data": {
                "steps": [
                    {"t": "init", "model": "claude-3-5"},
                    {"t": "tool", "name": "bash"},
                    {"t": "done", "usage": {"input_tokens": 500, "output_tokens": 80}},
                ],
            },
        }
        got = usage.from_result(result)
        self.assertIsNotNone(got)
        self.assertEqual(got["prompt"], 500)
        self.assertEqual(got["total"], 580)

    def test_last_done_wins(self):
        # 多次报用量（压缩上下文 / 续传）取最后一次累计值，而非第一次。
        result = {
            "ok": True,
            "data": {
                "steps": [
                    {"t": "done", "usage": {"input_tokens": 100, "output_tokens": 10}},
                    {"t": "done", "usage": {"input_tokens": 700, "output_tokens": 90}},
                ],
            },
        }
        got = usage.from_result(result)
        self.assertEqual(got["prompt"], 700)

    def test_top_level_usage_first(self):
        result = {"ok": True, "usage": {"prompt_tokens": 11, "completion_tokens": 22}}
        got = usage.from_result(result)
        self.assertEqual(got["prompt"], 11)

    def test_no_usage_returns_none(self):
        self.assertIsNone(usage.from_result({"ok": True, "data": {}}))
        self.assertIsNone(usage.from_result({"ok": False}))

    def test_failed_run_still_counted(self):
        # 失败也可能已经烧了 token（超时杀掉、审查没过），账不能因失败就不记。
        result = {"ok": False, "data": {"steps": [{"t": "done", "usage": {"input_tokens": 40, "output_tokens": 5}}]}}
        self.assertIsNotNone(usage.from_result(result))


class TestCostModel(unittest.TestCase):
    def test_model_of_prefers_data(self):
        self.assertEqual(usage.model_of({"data": {"model": "claude-sonnet-4"}}), "claude-sonnet-4")
        self.assertEqual(usage.model_of({"model": "gpt-4o"}), "gpt-4o")

    def test_cost_of_only_price(self):
        self.assertAlmostEqual(usage.cost_of({"data": {"cost_usd": 0.5}}), 0.5)
        self.assertIsNone(usage.cost_of({"data": {}}))


class TestQuota(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "pj_usage_q"
        self.tid = "tk_usage_q"
        for tid in (self.tid,):
            db.x("DELETE FROM llm_usage WHERE task_id=?", (tid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.x("INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
             (self.pid, "T", "g", "[]", "Draft", db.now(), db.now()))

    def tearDown(self):
        db.x("DELETE FROM llm_usage WHERE task_id=?", (self.tid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def test_record_links_task_and_sums(self):
        quota.record(self.pid, "recon", "claude-sonnet", 1000, 200, task_id=self.tid, cost_usd=0.0123, total_tokens=1500)
        quota.record(self.pid, "recon", "claude-sonnet", 500, 100, task_id=self.tid, total_tokens=600)
        # 任务级累计（跨两次尝试）
        self.assertEqual(quota.task_tokens(self.tid), 1000 + 200 + 500 + 100)
        # 项目级累计（账上，prompt+completion）
        self.assertEqual(quota.project_tokens(self.pid), 1800)
        # 全局头条总数（归一 total，含缓存）：1500 + 600
        self.assertEqual(quota.summary()["total_tokens"], 2100)
        # llm_usage 确实带了 task_id 与 total_tokens，能按任务查
        rows = db.q("SELECT task_id, prompt_tokens, completion_tokens, total_tokens, cost_usd FROM llm_usage WHERE task_id=?", (self.tid,))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["total_tokens"], 1500)
        self.assertAlmostEqual(float(rows[0]["cost_usd"]), 0.0123)

    def test_real_price_wins_over_estimate(self):
        # 给了实价就不按单价算
        c = quota.record(self.pid, "recon", "claude-sonnet", 1000, 200, task_id=self.tid, cost_usd=1.5)
        self.assertAlmostEqual(c, 1.5)


class TestApiHelpers(unittest.TestCase):
    def _row(self, **over):
        base = {
            "id": "tk_x", "project_id": "pj_x", "parent_id": None, "title": "T",
            "description": "", "task_type": "generic", "capability": "recon",
            "status": "Completed", "agent_id": "a1", "priority": 5, "risk": "passive",
            "payload": "{}", "output": "o", "output_data": "{}", "error": "",
            "attempts": 2, "meta": "{}", "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "tokens_prompt": 100, "tokens_completion": 20, "tokens_cache": 5,
            "tokens_total": 125, "tokens_reported": 2,
        }
        base.update(over)
        return base

    def test_clean_task_adds_token_fields(self):
        item = api._clean_task(self._row())
        self.assertEqual(item["tokens_total"], 125)
        self.assertEqual(item["tokens_prompt"], 100)
        self.assertTrue(item["tokens_known"])  # reported > 0

    def test_clean_task_unknown_when_unreported(self):
        item = api._clean_task(self._row(tokens_total=0, tokens_reported=0))
        self.assertFalse(item["tokens_known"])

    def test_project_tokens_summary(self):
        tasks = [self._row(tokens_total=125, tokens_reported=2),
                 self._row(id="tk_y", tokens_total=0, tokens_reported=0, attempts=1)]
        db.init_db()
        db.x("DELETE FROM llm_usage WHERE project_id=?", ("pj_x",))
        db.x("INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
             ("pj_x", "T", "g", "[]", "Draft", db.now(), db.now()))
        try:
            summ = api._project_tokens(tasks, "pj_x")
            self.assertEqual(summ["tasks_total"], 125)      # 只加任务上能看到的
            self.assertEqual(summ["reported_tasks"], 1)
            self.assertEqual(summ["ran_tasks"], 2)
            self.assertEqual(summ["unreported"], 1)         # 跑过却没报
        finally:
            db.x("DELETE FROM projects WHERE id=?", ("pj_x",))


class TestRecordUsageIntegration(unittest.TestCase):
    """engine._record_usage：把一次执行的用量落到 executions / tasks / llm_usage。"""

    def setUp(self):
        db.init_db()
        self.pid = "pj_rec_int"
        self.tid = "tk_rec_int"
        self.eid = "ex_rec_int"
        for t in (self.tid,):
            db.x("DELETE FROM executions WHERE task_id=?", (t,))
            db.x("DELETE FROM llm_usage WHERE task_id=?", (t,))
            db.x("DELETE FROM tasks WHERE id=?", (t,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.x("INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
             (self.pid, "T", "g", "[]", "Draft", db.now(), db.now()))
        db.x(
            "INSERT INTO tasks(id,project_id,title,status,agent_id,attempts,meta,created_at,updated_at,"
            "tokens_prompt,tokens_completion,tokens_cache,tokens_total,tokens_reported) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0)",
            (self.tid, self.pid, "侦察", "Completed", "a1", 1, "{}", db.now(), db.now()),
        )
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,meta) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (self.eid, self.tid, self.pid, "a1", 1, "Succeeded", db.now(), "{}"),
        )

    def tearDown(self):
        db.x("DELETE FROM executions WHERE task_id=?", (self.tid,))
        db.x("DELETE FROM llm_usage WHERE task_id=?", (self.tid,))
        db.x("DELETE FROM tasks WHERE id=?", (self.tid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def _task(self):
        return db.q1("SELECT * FROM tasks WHERE id=?", (self.tid,))

    def _exec(self):
        return db.q1("SELECT * FROM executions WHERE id=?", (self.eid,))

    def test_writes_to_exec_and_task_and_ledger(self):
        result = {"ok": True, "data": {"steps": [
            {"t": "done", "usage": {"input_tokens": 1000, "output_tokens": 200,
                                    "cache_read_input_tokens": 300}},
        ]}}
        orchestrator._record_usage(self._task(), self.eid, result)
        ex = self._exec()
        self.assertEqual(ex["tokens_prompt"], 1000)
        self.assertEqual(ex["tokens_completion"], 200)
        self.assertEqual(ex["tokens_total"], 1500)  # 缓存另计
        # 任务上累加（首次 reported）
        tk = self._task()
        self.assertEqual(tk["tokens_total"], 1500)
        self.assertEqual(tk["tokens_reported"], 1)
        # 账上有带 task_id 的一行，total_tokens 与任务头条数同源（含缓存）
        self.assertEqual(len(db.q("SELECT id FROM llm_usage WHERE task_id=?", (self.tid,))), 1)
        self.assertEqual(db.q1("SELECT total_tokens FROM llm_usage WHERE task_id=?", (self.tid,))["total_tokens"], 1500)
        # 幂等标记已置
        self.assertTrue(db.jloads(ex["meta"], {}).get("usage_logged"))

    def test_idempotent_on_replay(self):
        result = {"ok": True, "data": {"steps": [
            {"t": "done", "usage": {"input_tokens": 1000, "output_tokens": 200}},
        ]}}
        orchestrator._record_usage(self._task(), self.eid, result)
        before = self._task()["tokens_total"]
        # 同一份执行被重复回报（迟到 / 超时旧执行回灌）：不应翻倍。
        orchestrator._record_usage(self._task(), self.eid, result)
        after = self._task()["tokens_total"]
        self.assertEqual(before, after)
        self.assertEqual(len(db.q("SELECT id FROM llm_usage WHERE task_id=?", (self.tid,))), 1)

    def test_no_usage_leaves_task_untouched(self):
        result = {"ok": True, "data": {}}
        orchestrator._record_usage(self._task(), self.eid, result)
        self.assertEqual(self._task()["tokens_reported"], 0)
        self.assertEqual(self._task()["tokens_total"], 0)


if __name__ == "__main__":
    unittest.main()
