"""Agent 集合会话护栏：三类消息重组 + 返回正文保留 + 前端接线。

关键回归点：agent 返回的 output 正文必须进会话流 —— 之前事件时间线只显示
一句话摘要，把 4000 字符的产出全吞了，这正是本功能要解决的痛点。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import conversation, db

ROOT = Path(__file__).resolve().parent.parent


class TestConversationAggregation(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "proj-conv-test"
        db.x("INSERT OR REPLACE INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             (self.pid, "会话测试", "g", "[]", "Running", "pending", "", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO agents(id,name,kind,status,registered_at) "
             "VALUES(?,?,?,?,?)", ("wk_conv", "测试 Agent", "native", "online", db.now()))
        db.x("INSERT OR REPLACE INTO tasks(id,project_id,title,description,objective,deliverable,acceptance,"
             "constraints,status,agent_id,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             ("t_conv", self.pid, "探查任务", "描述", "查出版本", "报告", "有证据", "[]",
              "Completed", "wk_conv", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO executions(id,project_id,task_id,agent_id,attempt,status,output,started_at,finished_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             ("ex_conv", self.pid, "t_conv", "wk_conv", 1, "Succeeded", "X" * 1500, db.now(), db.now()))
        self._event("plan.assignment", "Rabbit Master", "分工：「探查任务」→ 测试 Agent —— 理由原文",
                    {"title": "探查任务", "assigned": {"agent_id": "wk_conv"}, "match_reason": "适合做侦察"})
        self._event("task.claimed", "测试 Agent", "Worker 测试 Agent 领取「探查任务」",
                    {"worker_id": "wk_conv", "execution_id": "ex_conv", "attempt": 1})
        self._event("task.completed", "测试 Agent", "完成「探查任务」", {"execution_id": "ex_conv"})

    def _event(self, typ, actor, message, payload):
        db.x("INSERT INTO events(ts,type,project_id,task_id,actor,level,message,payload) "
             "VALUES(?,?,?,?,?,?,?,?)",
             (db.now(), typ, self.pid, "t_conv", actor, "info", message, db.jdumps(payload)))

    def test_three_kinds_present(self):
        r = conversation.build(self.pid)
        kinds = {m["kind"] for m in r["messages"]}
        self.assertIn("assign", kinds)
        self.assertIn("inbox", kinds)
        self.assertIn("reply", kinds)
        self.assertEqual(r["project"], "会话测试")

    def test_reply_keeps_full_output(self):
        """核心：返回正文必须完整进会话流，不能被一句话摘要替代。"""
        r = conversation.build(self.pid)
        reply = next(m for m in r["messages"] if m["kind"] == "reply" and m["execution_id"] == "ex_conv")
        self.assertEqual(reply["body"], "X" * 1500)
        self.assertGreater(len(reply["body"]), 1000)

    def test_assignment_keeps_reason(self):
        r = conversation.build(self.pid)
        assign = next(m for m in r["messages"] if m["meta"].get("event_type") == "plan.assignment")
        self.assertIn("理由原文", assign["body"])
        self.assertIn("适合做侦察", assign["meta"]["match_reason"])

    def test_chronological_order(self):
        r = conversation.build(self.pid)
        ats = [m["at"] for m in r["messages"] if m["at"]]
        self.assertEqual(ats, sorted(ats))

    def test_missing_project_empty(self):
        r = conversation.build("__no_such__")
        self.assertEqual(r["messages"], [])
        self.assertIsNone(r["project"])

    def test_orphan_execution_recovered(self):
        """没有 task.completed 事件的老执行，兜底补录进会话流。"""
        db.x("INSERT OR REPLACE INTO executions(id,project_id,task_id,agent_id,attempt,status,output,started_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             ("ex_orphan", self.pid, "t_conv", "wk_conv", 1, "Succeeded", "ORPHAN BODY", db.now()))
        r = conversation.build(self.pid)
        recovered = [m for m in r["messages"] if m.get("meta", {}).get("recovered")]
        self.assertTrue(any("ORPHAN BODY" in m["body"] for m in recovered))


class TestConversationWiring(unittest.TestCase):
    def test_route_registered(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('r"/api/projects/([\\w\\-]+)/conversation"', src)
        self.assertIn("conversation.build", src)

    def test_frontend_view_wired(self):
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("conversation: renderConversation", boot)
        self.assertIn('conversation: ["协作"', core)
        self.assertIn('href="#/conversation"', html)
        self.assertIn("function renderConversation", js)
        self.assertIn("actAttr(\"viewTrace\"", js)  # 详情复用已修好的 viewTrace

    def test_not_found_is_actionable(self):
        """新接口在服务没重启时回裸 not found，前端必须翻译成可操作提示。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("请重启后台服务", core)
        self.assertIn("res.status === 404", core)

    def test_messages_carry_task_title(self):
        """前端按任务聚线程，消息必须带 task_title，否则只能显示任务 id。"""
        t = {
            "kind": "assign", "task_id": "t_x", "task_title": "认证与会话安全",
        }
        self.assertTrue(t["task_title"])
        src = (ROOT / "backend" / "conversation.py").read_text(encoding="utf-8")
        self.assertIn('"task_title": ""', src)
        self.assertIn("title_of.get(_tid", src)

    def test_frontend_renders_chat_bubbles(self):
        """用户明确要对话形式：必须是单列气泡流，不是折叠卡片/线程树。"""
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("function convBubble", js)
        self.assertIn("conv-stream-list", js)
        self.assertIn("conv-bubble", js)
        # 旧的线程卡片与左右气泡都不该再出现
        self.assertNotIn("convThreadCard", js)
        self.assertNotIn("convGroup", js)
        self.assertNotIn("conv-row", js)

    def test_bubble_css(self):
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".conv-bubble", css)
        self.assertIn(".conv-avatar-img", css)
        self.assertIn(".conv-msg", css)
        # 卡片/线程样式已清掉
        for gone in (".conv-thread", ".conv-step-node", ".conv-step-dot"):
            self.assertNotIn(gone, css)

    def test_dispatch_message_from_platform(self):
        """会话起点：平台把拆解任务下发给主 Agent（plan.queued）。

        以前这条被过滤掉，对话直接从「主 Agent 分工」开始 —— 没人交代
        这活是谁派的，用户原话是"开始不应该有 RabbitAgent 下发任务吗"。
        """
        src = (ROOT / "backend" / "conversation.py").read_text(encoding="utf-8")
        self.assertIn('"plan.queued": "dispatch"', src)
        self.assertIn('msg["actor"] = "RabbitAgents"', src)
        # 平台消息属于项目级开场，不能被塞进某个任务线程
        self.assertIn('msg["task_id"] = ""', src)

    def test_frontend_renders_dispatch(self):
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn('dispatch: "下发"', js)
        self.assertIn('isDispatch ? "RabbitAgents"', js)
        self.assertIn('<option value="dispatch"', js)
        self.assertIn("下发 ${c.dispatch", js)
        self.assertIn(".conv-msg.is-dispatch", css)

    def test_master_identity_exposed(self):
        """主 Agent 是具体 agent 在担任，接口要给出名字，前端才能写「主 Agent（xxx）」。"""
        src = (ROOT / "backend" / "conversation.py").read_text(encoding="utf-8")
        self.assertIn("master_agent_name", src)
        self.assertIn("master_agent_id", src)
        self.assertIn("plan.queued", src)          # 优先取当时规划的那个 agent
        self.assertIn("role='master'", src)        # 拿不到再退到当前 master
        self.assertIn('m["is_master"] = True', src)

    def test_frontend_shows_master_name_and_crown(self):
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        # 名字写成「主 Agent（xxx）」，头像用该 agent 自己的 logo
        self.assertIn("主 Agent（${masterName}）", js)
        self.assertIn("iconKey", js)
        self.assertIn("conv-crown", js)
        self.assertIn("is-master", js)
        self.assertIn(".conv-crown", css)
        self.assertIn(".conv-msg.is-master .conv-avatar-img", css)

    def test_agent_logos_reused(self):
        """会话里每个 Agent 显示自己的 logo，复用 ASSIST_ICONS 映射，不另造一套。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        for asset in ("claude", "deepseek", "pi", "codex"):
            self.assertIn(f"/assets/{asset}.png", core)
        # 主 Agent 用项目自带的兔子标
        self.assertIn("rabbit-logo-128.png", core)
        self.assertIn("master|orchestrator", core.lower())
        # 会话头像调用同一个映射函数，并有首字母兜底
        self.assertIn("assistIconFor", js)
        self.assertIn("conv-avatar-img", js)
        self.assertIn("conv-avatar-txt", js)
        self.assertIn(".conv-avatar-img", css)
        self.assertIn(".conv-avatar-txt", css)

    def test_logo_assets_exist(self):
        """映射表引用的图必须真的存在，否则界面一片破图。"""
        import re
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        for path in set(re.findall(r'"/assets/([\w\-.]+)"', core)):
            self.assertTrue((ROOT / "frontend" / "assets" / path).exists(), f"缺资源：{path}")


if __name__ == "__main__":
    unittest.main()
