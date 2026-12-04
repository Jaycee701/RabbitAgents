"""拉模式（Worker claim）必须拿到与推模式相同的作业上下文。

四个 LLM CLI 桥都是 remote 拉取型，走 `workers.claim()`。
早先这个方法返回的 job 只有 project / task，没有 context ——
ROE、上游结论、工具准则、jiejieskill 方法论全都只注入在 engine._context
（推模式）。结果就是「Agent 干活」时只拿到一句任务描述，
既没有交战规则也没有 PTES 方法论。
"""
from __future__ import annotations

import unittest

from backend import db, registry, skills, workers
from tests import structured


class TestPullContext(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        now = db.now()
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("pj_pull", "拉模式验证", "验证", '["http://127.0.0.1:8000"]',
             "Running", "agent", "## ROE\n- 仅授权本地", "{}", now, now),
        )
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,risk,payload,meta,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("tk_pull", "pj_pull", "渗透探测", "agent_task", "Ready", "active",
             "{}", "{}", now, now),
        )
        self.w = workers.register("拉模式桥", ["agent_task"], "cli://probe", 2, "",
                                  accept="read,write,exec")
        registry.set_master(self.w["id"])

    def test_claim_returns_context(self):
        job = workers.claim(self.w["id"])
        self.assertIsNotNone(job)
        self.assertIn("context", job)

    @structured
    def test_context_has_playbook_with_jiejieskill(self):
        ctx = workers.claim(self.w["id"])["context"]
        self.assertIn("PTES", str(ctx.get("playbook", "")))
        self.assertIn("外部 Agent 执行守则", str(ctx.get("playbook", "")))

    def test_context_has_roe_and_contract(self):
        ctx = workers.claim(self.w["id"])["context"]
        self.assertIn("仅授权本地", str(ctx.get("roe", "")))
        self.assertIn("contract", ctx)
        self.assertEqual(ctx["project_id"], "pj_pull")

    def test_context_matches_push_mode(self):
        """推拉两条路径的 playbook 必须一致，不能一个有一个没有。"""
        from backend.engine import orchestrator

        task = db.load_task("tk_pull")
        push_ctx = orchestrator._context(task)
        pull_ctx = workers.claim(self.w["id"])["context"]
        self.assertEqual(pull_ctx.get("playbook"), push_ctx.get("playbook"))
        self.assertEqual(pull_ctx.get("roe"), push_ctx.get("roe"))


if __name__ == "__main__":
    unittest.main()
