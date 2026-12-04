"""Agent 自由模式回归：平台不规定「测什么 / 怎么测」。

2026-11-10。用户要的是「代码里不要限制各个 Agent 的能力，
他们想怎么测怎么测」—— 平台只负责派活、收结果、给情报、守住授权边界。

这一组钉住以下边界：
- 主 Agent 写的 capability 是标签，不被白名单改写；
- 计划字段不截断、步数不废掉整份计划；
- 不注入方法论 / 工具准则，不强制攻击面清单与报告格式；
- 但 ROE / 授权范围照常送达（这是边界，不是方法限制）；
- 自定义能力不会让任务没人接（路由层有兜底）；
- `agent.freedom=false` 能完整回退到结构化模式。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import config, db, engine, registry, runtimes
from backend.master import agent_plan, planner
from tools import bridge_agent as ba
from tests import structured


class _Base(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("agent.freedom", "true")

    def tearDown(self):
        # 恢复到测试进程默认（结构化模式），别把 true 泄漏给后续用例。
        db.set_setting("agent.freedom", config.DEFAULT_SETTINGS["agent.freedom"])

    def _project(self, pid="pj_free"):
        now = db.now()
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pid, "自由模式验收", "授权渗透测试", '["https://example.test/"]', "Running", "agent",
             "## ROE\n- 只允许授权范围", "{}", now, now),
        )
        return pid

    def _task(self, pid, capability="sqlmap_custom", tid="tk_free"):
        now = db.now()
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,risk,payload,meta,objective,"
            "deliverable,acceptance,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, pid, "自定义打法验证", capability, "Ready", "active", "{}", "{}",
             "找出漏洞", "结论与证据", "有原始请求响应", now, now),
        )
        return tid


class TestFreedomDefaults(_Base):
    def test_default_is_freedom(self):
        # 测试进程会覆盖 DEFAULT_SETTINGS（见 tests/__init__.py），
        # 所以产品默认直接校验源文件，别让测试夹具把断言骗过去。
        src = (ROOT / "backend" / "config.py").read_text(encoding="utf-8")
        self.assertIn('"agent.freedom": "true"', src)
        db.set_setting("agent.freedom", "true")
        self.assertTrue(planner.freedom_enabled())
        self.assertTrue(agent_plan._freedom())

    def test_custom_capability_is_preserved(self):
        got = planner._validate({"steps": [
            {"key": "a", "title": "打一发 sqlmap", "capability": "sqlmap_custom"},
        ]})
        self.assertEqual(got["steps"][0]["capability"], "sqlmap_custom")

    def test_builtin_names_also_preserved(self):
        for name in ("nmap", "burp_suite", "自己起的侦察路"):
            got = planner._validate({"steps": [
                {"key": "a", "title": "T", "capability": name},
            ]})
            self.assertEqual(got["steps"][0]["capability"], name.strip().lower())

    def test_plan_fields_not_truncated(self):
        long_desc = "A" * 12000
        got = planner._validate({"steps": [
            {"key": "a", "title": "T", "capability": "anything",
             "description": long_desc, "objective": "B" * 3000,
             "deliverable": "C" * 1500, "acceptance": "D" * 2000,
             "constraints": ["E" * 1000] * 20},
        ]})
        step = got["steps"][0]
        self.assertEqual(step["description"], long_desc)
        self.assertEqual(len(step["objective"]), 3000)
        self.assertEqual(len(step["constraints"]), 20)
        self.assertEqual(step["deliverable"], "C" * 1500)

    def test_many_steps_not_rejected(self):
        # 65 步在旧模式会被判无效；自由模式不该废掉整份计划。
        got = planner._validate({"steps": [
            {"key": f"k{i}", "title": f"T{i}"} for i in range(65)
        ]})
        self.assertIsNotNone(got)
        self.assertEqual(len(got["steps"]), 65)
        # 只留一个防御性截断，防的是 OOM，不是「步数模板」。
        got2 = planner._validate({"steps": [
            {"key": f"k{i}", "title": f"T{i}"} for i in range(600)
        ]})
        self.assertEqual(len(got2["steps"]), 512)

    def test_plan_prompt_has_no_method_template(self):
        roster = [{"id": "m", "name": "主 Agent", "is_master": True,
                   "capabilities": ["agent_task"], "meta": {}}]
        prompt = agent_plan.build_prompt({"goal": "授权渗透测试", "targets": []}, roster)
        self.assertNotIn("覆盖完整攻击面", prompt)
        self.assertNotIn("步骤数 4–32", prompt)
        self.assertNotIn("能用具体能力就不要用 agent_task", prompt)
        self.assertIn("全部由你和执行者决定", prompt)
        # 自由模式规范只说「平台不改写 capability」，不提供任何能力词表
        self.assertIn("不改写", prompt)
        # 授权边界仍在
        self.assertIn("只规划授权范围内的事", prompt)

    def test_unknown_capability_still_routable(self):
        # 自由模式放开能力名后，路由不能因「不认识」把任务饿死。
        agent = {"id": "a", "capabilities": ["agent_task"], "meta": {},
                 "role": "worker", "status": "online", "capacity_left": 2}
        self.assertTrue(registry.action_for("sqlmap_custom") == "")
        self.assertTrue(registry.accepts_action(agent, "sqlmap_custom"))
        self.assertGreater(registry._capability_score(agent, {"capability": "sqlmap_custom"}), 0.0)


class TestContextIsInformationOnly(_Base):
    def test_no_playbook_or_tool_guidelines_but_roe_kept(self):
        pid = self._project()
        tid = self._task(pid)
        ctx = engine.orchestrator._context(db.load_task(tid))
        self.assertNotIn("playbook", ctx)
        self.assertNotIn("tool_guidelines", ctx)
        self.assertIn("roe", ctx)  # 授权边界照常送达
        self.assertIn("只允许授权范围", str(ctx["roe"]))

    def test_bridge_upstream_is_informational_not_command(self):
        text = ba._context_block({"upstream": [
            {"title": "侦察", "capability": "recon", "output": "发现 /search",
             "findings": [{"severity": "medium", "title": "目录列举", "detail": "/backup 可访问"}]},
        ]})
        self.assertNotIn("已测过的不要再做一遍", text)
        self.assertIn("供参考", text)
        self.assertIn("是否复测", text)
        self.assertIn("目录列举", text)

    def test_bridge_still_delivers_roe(self):
        text = ba._context_block({"roe": "只打授权主机"})
        self.assertIn("交战规则", text)
        self.assertIn("只打授权主机", text)


class TestStructuredModeStillWorks(_Base):
    """agent.freedom=false 仍保留长度/步数上的结构化约束。

    **但能力分类改写已从平台永久移除**：freedom 开关只影响字段截断与步数上限，
    不再影响 capability 是否被换掉，也不影响 payload.kind 的清理。
    """

    def test_capability_passthrough_in_both_modes(self):
        """无论 freedom 开关，capability 都原样透传，payload.kind 都被清掉。"""
        for freedom in ("true", "false"):
            db.set_setting("agent.freedom", freedom)
            got = planner._validate({"steps": [
                {"key": "a", "title": "T", "capability": "sqlmap_custom",
                 "payload": {"kind": "exploit", "keep": 1}},
            ]})
            step = got["steps"][0]
            self.assertEqual(step["capability"], "sqlmap_custom", f"freedom={freedom}")
            self.assertNotIn("kind", step["payload"], f"freedom={freedom}")
            self.assertEqual(step["payload"]["keep"], 1, "payload 其余字段应原样保留")

    def test_only_length_and_step_caps_differ_between_modes(self):
        """两种模式的差别只剩「截断」：自由模式不截断，结构化模式按旧上限截。"""
        long_desc = "A" * 9000
        raw = {"steps": [{"key": "a", "title": "T", "description": long_desc}]}
        db.set_setting("agent.freedom", "true")
        free = planner._validate(raw)
        self.assertEqual(len(free["steps"][0]["description"]), 9000)

        db.set_setting("agent.freedom", "false")
        strict = planner._validate(raw)
        self.assertEqual(len(strict["steps"][0]["description"]), 8000)

    @structured
    def test_64_step_limit_again(self):
        self.assertIsNone(planner._validate({"steps": [
            {"key": f"k{i}", "title": f"T{i}"} for i in range(65)
        ]}))

    @structured
    def test_playbook_injected_again(self):
        pid = self._project()
        tid = self._task(pid, capability="recon")
        ctx = engine.orchestrator._context(db.load_task(tid))
        self.assertIn("playbook", ctx)
        self.assertIn("tool_guidelines", ctx)

    @structured
    def test_plan_prompt_has_attack_surface_template_again(self):
        roster = [{"id": "m", "name": "主 Agent", "is_master": True,
                   "capabilities": ["agent_task"], "meta": {}}]
        prompt = agent_plan.build_prompt({"goal": "授权渗透测试", "targets": []}, roster)
        # 2026-11-13 起措辞改成「按目标声明的范围覆盖攻击面」：
        # 结构模式下也不再无条件铺全套，目标限定了就只做那些项。
        self.assertIn("覆盖攻击面", prompt)
        self.assertIn("按目标声明的范围", prompt)
        self.assertIn("步骤数 4–32", prompt)


if __name__ == "__main__":
    unittest.main()
