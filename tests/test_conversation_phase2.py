"""二期护栏：桥回报 prompt → 落库 → 会话 inbox 显示原文（脱敏）。"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import conversation, db
from tools import bridge_agent

ROOT = Path(__file__).resolve().parent.parent


class TestPromptRedaction(unittest.TestCase):
    def test_redacts_secrets_keeps_content(self):
        raw = ("任务：审计\n"
               "Authorization: Bearer abcdef1234567890\n"
               "api_key: sk-abcdefghijklmnop\n"
               "password: hunter2\n"
               "token=ghp_xxxxxxxxxxxx\n"
               "正常内容")
        out = bridge_agent._redact_prompt_for_report(raw)
        self.assertIn("任务：审计", out)
        self.assertIn("正常内容", out)
        for leaked in ("abcdef1234567890", "sk-abcdefghijklmnop", "hunter2", "ghp_xxxxxxxxxxxx"):
            self.assertNotIn(leaked, out)
        self.assertEqual(out.count("[REDACTED]"), 4)

    def test_truncates_long_prompt(self):
        out = bridge_agent._redact_prompt_for_report("x" * 20000, limit=100)
        self.assertLessEqual(len(out), 200)
        self.assertIn("已截断", out)

    def test_bridge_reports_prompt_in_meta(self):
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn('meta["prompt_sent"] = _redact_prompt_for_report(prompt)', src)


class TestPromptPersistence(unittest.TestCase):
    def test_column_exists(self):
        db.init_db()
        cols = [r["name"] for r in db.q("PRAGMA table_info(executions)")]
        self.assertIn("prompt", cols)

    def test_settle_writes_prompt(self):
        """成功与失败两条结算 SQL 都必须写 prompt 列。"""
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("steps=?, prompt=? WHERE id=?", src)
        # 两处：Succeeded 与 Failed
        self.assertGreaterEqual(src.count("steps=?, prompt=? WHERE id=?"), 2)
        self.assertIn('(result.get("data") or {}).get("prompt_sent")', src)


class TestConversationPhase2(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "proj-conv-phase2"
        db.x("INSERT OR REPLACE INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             (self.pid, "二期测试", "g", "[]", "Running", "pending", "", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO agents(id,name,kind,status,registered_at) "
             "VALUES(?,?,?,?,?)", ("wk_p2", "二期 Agent", "native", "online", db.now()))
        db.x("INSERT OR REPLACE INTO tasks(id,project_id,title,description,status,agent_id,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("t_p2", self.pid, "二期任务", "desc", "Completed", "wk_p2", db.now(), db.now()))
        self.prompt = "你是二期 Agent\n目标：审计\ntoken: [REDACTED]"
        db.x("DELETE FROM events WHERE project_id=?", (self.pid,))  # 测试间隔离
        db.x("INSERT OR REPLACE INTO executions(id,project_id,task_id,agent_id,attempt,status,output,prompt,started_at,finished_at) "
             "VALUES(?,?,?,?,?,?,?,?,?,?)",
             ("ex_p2", self.pid, "t_p2", "wk_p2", 1, "Succeeded", "回话正文", self.prompt, db.now(), db.now()))

    def _claim_event(self):
        db.x("INSERT INTO events(ts,type,project_id,task_id,actor,level,message,payload) "
             "VALUES(?,?,?,?,?,?,?,?)",
             (db.now(), "task.claimed", self.pid, "t_p2", "二期 Agent", "info",
              "Worker 领取「二期任务」", db.jdumps({"worker_id": "wk_p2", "execution_id": "ex_p2", "attempt": 1})))

    def test_inbox_uses_full_prompt(self):
        self._claim_event()
        r = conversation.build(self.pid)
        inbox = next(m for m in r["messages"] if m["kind"] == "inbox")
        self.assertEqual(inbox["body"], self.prompt)
        self.assertEqual(inbox["meta"]["prompt_source"], "bridge_prompt_sent")
        self.assertIn("完整 prompt", inbox["title"])

    def test_fallback_when_no_prompt(self):
        """老执行没有 prompt 时回退到领取事件，界面改标『结构化契约』。"""
        db.x("UPDATE executions SET prompt=NULL WHERE id='ex_p2'")
        self._claim_event()
        r = conversation.build(self.pid)
        inbox = next(m for m in r["messages"] if m["kind"] == "inbox")
        self.assertEqual(inbox["meta"]["prompt_source"], "claim_event")
        self.assertIn("领取任务", inbox["title"])

    def test_recovered_inbox_for_orphan_execution(self):
        """没有 claimed 事件但有 prompt 的执行，兜底补一条 inbox 让对话成对。"""
        r = conversation.build(self.pid)
        inbox = [m for m in r["messages"] if m["kind"] == "inbox"]
        self.assertTrue(inbox)
        self.assertTrue(inbox[0]["meta"].get("recovered"))
        self.assertEqual(inbox[0]["body"], self.prompt)

    def test_frontend_marks_prompt_source(self):
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("prompt_source", js)
        self.assertIn("完整 prompt", js)
        self.assertIn("结构化契约", js)


if __name__ == "__main__":
    unittest.main()
