"""主 Agent 编排会话（steer）：项目内引导、会话树、端到端 claim/report。

主 Agent 编排会话；此前只有
`POST /api/tasks/{id}/message`（写 meta.notes 且无人消费），等于留言进黑洞。
"""
from __future__ import annotations

import json
import unittest

from backend import db, engine, registry, steer, workers
from tools import bridge_agent


class SteerTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = db.new_id("pj")
        db.x(
            "INSERT INTO projects(id, name, goal, targets, status, mode, roe, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (self.pid, "测试项目", "测 acme.com 登录接口", json.dumps(["http://127.0.0.1"]),
             "Running", "heuristic", "", db.now(), db.now()),
        )

    def _master(self, kind="remote"):
        w = workers.register("主终端", ["agent_task"], "cli://dsh", 2, "execute",
                             accept="read,write,exec")
        registry.set_master(w["id"])
        registry.update_agent(w["id"], status="online")
        if kind != "remote":
            db.x("UPDATE agents SET kind=? WHERE id=?", (kind, w["id"]))
        return w


class TestPost(SteerTestBase):
    def test_no_master_is_rejected(self):
        with self.assertRaises(RuntimeError):
            steer.post(self.pid, "先测登录接口")

    def test_draft_project_is_rejected(self):
        """草稿态还不能对话：连目标都可能没填，追问没有意义。"""
        self._master()
        db.x("UPDATE projects SET status='Draft' WHERE id=?", (self.pid,))
        with self.assertRaises(ValueError):
            steer.post(self.pid, "复盘一下")

    def test_ask_mode_does_not_reopen_completed_project(self):
        """纯问答（默认）：不改项目状态、不触发收尾、不生成新报告。

        任务带 chat_only 标记，claim 单独放行非活跃项目里的这类任务。
        """
        w = self._master()
        db.x("UPDATE projects SET status='Completed' WHERE id=?", (self.pid,))
        out = steer.post(self.pid, "上次那个 IDOR 到底是什么原理？")
        self.assertFalse(out.get("revived"), "纯问答不该重新激活项目")
        self.assertEqual(out.get("chat_mode"), "ask")
        proj = db.q1("SELECT status FROM projects WHERE id=?", (self.pid,))
        self.assertEqual(proj["status"], "Completed", "项目状态必须保持原样")
        task = db.q1("SELECT * FROM tasks WHERE id=?", (out["task_id"],))
        meta = db.jloads(task["meta"], {}) or {}
        self.assertTrue(meta.get("chat_only"), "问答任务要打标记供 claim 放行")
        payload = db.jloads(task["payload"], {}) or {}
        self.assertTrue(payload.get("chat_only"))
        self.assertIn("纯问答", payload.get("mode_hint") or "")
        self.assertEqual(task["agent_id"], w["id"])

    def test_task_mode_reopens_completed_project(self):
        """派任务模式：已收尾项目拉回 Running，走正常调度 + 重新收尾。"""
        w = self._master()
        db.x("UPDATE projects SET status='Completed' WHERE id=?", (self.pid,))
        out = steer.post(self.pid, "再补测一下上周那个越权接口", mode="task")
        self.assertTrue(out.get("revived"))
        self.assertEqual(out.get("revived_from"), "Completed")
        self.assertEqual(out.get("chat_mode"), "task")
        proj = db.q1("SELECT status FROM projects WHERE id=?", (self.pid,))
        self.assertEqual(proj["status"], "Running", "派任务必须拉回运行态，否则任务饿死")
        task = db.q1("SELECT * FROM tasks WHERE id=?", (out["task_id"],))
        self.assertEqual(task["status"], "Ready")
        meta = db.jloads(task["meta"], {}) or {}
        self.assertFalse(meta.get("chat_only"), "派任务不该带 chat_only")
        self.assertEqual(task["agent_id"], w["id"])

    def test_invalid_mode_rejected(self):
        self._master()
        with self.assertRaises(ValueError):
            steer.post(self.pid, "随便问一句", mode="destroy")

    def test_empty_text_is_rejected(self):
        self._master()
        with self.assertRaises(ValueError):
            steer.post(self.pid, "   ")

    def test_post_creates_preassigned_task(self):
        w = self._master()
        out = steer.post(self.pid, "先集中测登录接口，暂停端口扫描")
        self.assertEqual(out["mode"], "pull")
        self.assertEqual(out["master"]["id"], w["id"])
        row = db.q1("SELECT * FROM tasks WHERE id=?", (out["task_id"],))
        self.assertEqual(row["project_id"], self.pid)
        self.assertEqual(row["status"], "Ready")
        self.assertEqual(row["agent_id"], w["id"])
        self.assertEqual(row["description"], "先集中测登录接口，暂停端口扫描")
        meta = db.jloads(row["meta"], {})
        payload = db.jloads(row["payload"], {})
        self.assertTrue(meta["preassigned"])
        self.assertTrue(meta["steer"])
        self.assertTrue(meta["steer_skip_push"],
                        "拉取型主 Agent 的引导任务必须跳过 engine 推模式")
        self.assertTrue(payload["steer"])
        self.assertEqual(payload["assigned_agent"], w["id"])
        self.assertIn("children", payload["orch_api"])

    def test_http_master_keeps_push_mode(self):
        self._master(kind="http")
        out = steer.post(self.pid, "调整方向")
        self.assertEqual(out["mode"], "push")
        meta = db.jloads(db.q1("SELECT meta FROM tasks WHERE id=?", (out["task_id"],))["meta"], {})
        self.assertNotIn("steer_skip_push", meta)

    def test_history_is_carried_into_next_message(self):
        self._master()
        first = steer.post(self.pid, "第一条引导")["task_id"]
        db.x("UPDATE tasks SET output=?, status='Completed', updated_at=? WHERE id=?",
             ("收到，我先收敛到登录接口", db.now(), first))
        second = steer.post(self.pid, "第二条引导")["task_id"]
        payload = db.jloads(db.q1("SELECT payload FROM tasks WHERE id=?", (second,))["payload"], {})
        self.assertIn("第一条引导", payload["chat_history"])
        self.assertIn("收到，我先收敛到登录接口", payload["chat_history"])


class TestThread(SteerTestBase):
    def test_thread_shape_and_can_send(self):
        self._master()
        steer.post(self.pid, "引导一")
        t = steer.thread(self.pid)
        self.assertEqual(t["project"]["status"], "Running")
        self.assertTrue(t["can_send"])
        self.assertEqual(len(t["messages"]), 1)
        self.assertEqual(t["messages"][0]["text"], "引导一")
        self.assertEqual(t["messages"][0]["reply"], "")
        kinds = {s["kind"] for s in t["sessions"]}
        self.assertIn("master", kinds)
        self.assertIn("planner", kinds)

    def test_worker_sessions_are_listed(self):
        self._master()
        db.x("INSERT INTO tasks(id,project_id,title,description,capability,status,"
             "priority,risk,payload,meta,created_at,updated_at,parent_task) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (db.new_id("tk"), self.pid, "子域枚举", "desc", "recon", "Succeeded", 5, "passive",
              "{}", "{}", db.now(), db.now(), ""))
        t = steer.thread(self.pid)
        self.assertTrue(any(s["title"] == "子域枚举" for s in t["sessions"]))

    def test_messages_are_oldest_first(self):
        """会话流从旧到新；取「最近 N 条」用的是 DESC，展示前必须反转。

        否则前端是「新的在上、旧的下」，而且自动滚到最旧的底部 ——
        用户看到的时间顺序是反的（2026-12-03 实测：17:14 排在 16:06 上面）。
        """
        self._master()
        first = steer.post(self.pid, "第一条引导")["task_id"]
        second = steer.post(self.pid, "第二条引导")["task_id"]
        db.x("UPDATE tasks SET created_at=? WHERE id=?",
             ("2026-01-01T10:00:00+08:00", first))
        db.x("UPDATE tasks SET created_at=? WHERE id=?",
             ("2026-01-01T11:00:00+08:00", second))
        got = [m["text"] for m in steer.thread(self.pid)["messages"]]
        self.assertEqual(got, ["第一条引导", "第二条引导"])

    def test_limit_keeps_the_newest_messages_in_order(self):
        """limit 截的是最近 N 条，截完仍要从旧到新，别把最新一条截掉。"""
        self._master()
        ids = []
        for i in range(3):
            tid = steer.post(self.pid, f"引导{i}")["task_id"]
            db.x("UPDATE tasks SET created_at=? WHERE id=?",
                 (f"2026-01-01T1{i}:00:00+08:00", tid))
            ids.append(tid)
        got = [m["text"] for m in steer.thread(self.pid, limit=2)["messages"]]
        self.assertEqual(got, ["引导1", "引导2"])

    def test_unknown_project(self):
        with self.assertRaises(ValueError):
            steer.thread("pj_nope")


class TestEndToEnd(SteerTestBase):
    def test_claim_report_shows_reply(self):
        """真跑一遍拉取链路：post → claim → report → thread 里能看到回复。"""
        w = self._master()
        out = steer.post(self.pid, "先测登录接口")
        job = workers.claim(w["id"])
        self.assertIsNotNone(job, "主 Agent 的桥必须能领到引导任务")
        self.assertEqual(job["task"]["id"], out["task_id"])
        workers.report(w["id"], out["task_id"], job["execution_id"], {
            "ok": True, "output": "收到，我先暂停端口扫描，登录接口派生两条复核任务。",
            "data": {}, "findings": [], "latency_ms": 1200,
        })
        t = steer.thread(self.pid)
        self.assertEqual(t["messages"][0]["status"], "Completed")
        self.assertIn("登录接口", t["messages"][0]["reply"])

    def test_ask_task_in_completed_project_can_be_claimed(self):
        """纯问答不改项目状态，但 bridge 仍得领到 —— claim 对 chat_only 单独放行。"""
        w = self._master()
        db.x("UPDATE projects SET status='Completed' WHERE id=?", (self.pid,))
        out = steer.post(self.pid, "报告里那个高危是怎么确认的？")  # 默认 ask
        job = workers.claim(w["id"])
        self.assertIsNotNone(job, "终态项目的问答任务必须能被领取，否则消息永久饿死")
        self.assertEqual(job["task"]["id"], out["task_id"])
        workers.report(w["id"], out["task_id"], job["execution_id"], {
            "ok": True, "output": "通过匿名访问 /ann/show.php 直接读到正文，附了原始响应。",
            "data": {}, "findings": [], "latency_ms": 900,
        })
        # 项目状态没被问答改动
        proj = db.q1("SELECT status FROM projects WHERE id=?", (self.pid,))
        self.assertEqual(proj["status"], "Completed")

    def test_other_worker_cannot_steal_steer(self):
        w = self._master()
        other = workers.register("别的终端", ["agent_task"], "cli://pi", 1, "",
                                 accept="read,write,exec")
        registry.update_agent(other["id"], status="online")
        steer.post(self.pid, "只给主 Agent 的引导")
        self.assertIsNone(workers.claim(other["id"]),
                          "预指派 + assigned_agent 在线时，别的 Worker 不能抢引导任务")


class TestBridgePrompt(unittest.TestCase):
    def test_steer_prompt_is_not_task_template(self):
        job = {
            "project": {"id": "pj_1", "name": "Acme", "goal": "测登录", "targets": ["http://a"]},
            "task": {"id": "tk_1", "title": "主 Agent 引导", "description": "先测登录接口",
                     "capability": "agent_task", "payload": {}},
        }
        job["task"]["payload"] = {
            "steer": True, "chat": True, "chat_history": "操作员：上一条\n主 Agent：收到",
            "orch_api": "POST /api/tasks/{task_id}/children",
            "project_goal": "测登录", "project_targets": '["http://a"]',
        }
        out = bridge_agent.build_prompt(job)
        self.assertTrue(out["steer"])
        self.assertFalse(out["plan"], "steer 不能被当成规划任务（会触发计划解析）")
        self.assertIn("先测登录接口", out["text"])
        self.assertIn("操作员：上一条", out["text"])
        self.assertIn("children", out["text"])
        # 这句话是「禁止输出契约」的指令，不是契约本身；真正要断言的是
        # 没有把 FINDINGS_CONTRACT 模板或平台任务模板拼进来。
        self.assertNotIn("```json", out["text"])
        self.assertNotIn("【平台上下文】", out["text"])


class TestEngineSkip(unittest.TestCase):
    def test_push_mode_skips_pull_steer_tasks(self):
        """engine 推模式必须对 steer_skip_push 任务放手，留给主 Agent 的桥。"""
        with open(engine.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('meta.get("steer") and meta.get("steer_skip_push")', src)
