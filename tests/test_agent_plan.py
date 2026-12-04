"""主 Agent 规划：拆解与分派都由它决定。

为什么单独一个文件
==================
这条路径和「平台启发式规划」是两套语义：
- 启发式：平台按关键词套模板，主 Agent 不参与；
- 主 Agent：平台把目标连同**属下列表**发给它，它回一份 JSON，
  说明拆几步、每步依赖谁、**每步给谁做**。

最容易做错的是最后一环：解析出来的 `assign_to` 只写进了 payload，
却没有在路由时被尊重 —— 那样主 Agent 的「分派」就是个装饰。
所以这里既测解析，也测路由是否真的听它的。

2026-11-12 重构后，平台不再给任务 / Agent 打分类标签：capability 只是主 Agent
自己写的语义描述（不校验、不改写、不据此选人）。计划里新增三段显式产物：
`analysis`（整体分析）、`agent_assessment`（逐个研判各 Agent 能力）、
每步 `match_reason`（为什么交给它，兼容旧 `why`）；`kind` 一律被清理。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import agent_intel, db, registry  # noqa: E402
from backend.master import agent_plan, planner  # noqa: E402
from tests import structured  # noqa: E402


def setUpModule():
    # 与 tests/__init__.py 的默认设置保持一致，单独跑本模块时行为确定。
    db.init_db()
    db.reset_all()


ROSTER = [
    {"id": "ag_exec", "name": "深算执行者", "capabilities": ["agent_task"], "meta": {}},
    {"id": "ag_review", "name": "独立复核员", "capabilities": ["agent_task"], "meta": {"affinity": "review"}},
]


def _plan_text(steps: list[dict], summary: str = "分两步走") -> str:
    return "```json\n" + json.dumps({"summary": summary, "steps": steps}, ensure_ascii=False) + "\n```"


class TestParsePlan(unittest.TestCase):
    def test_parses_fenced_json(self):
        text = _plan_text([
            {"key": "a", "title": "收集", "capability": "agent_task", "assign_to": "深算执行者"},
            {"key": "b", "title": "复核", "capability": "agent_task", "assign_to": "独立复核员",
             "depends_on": ["a"]},
        ])
        plan = agent_plan.parse(text, ROSTER)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan["steps"]), 2)
        self.assertEqual(plan["steps"][0]["payload"]["assigned_agent"], "ag_exec")
        self.assertEqual(plan["steps"][1]["payload"]["assigned_agent"], "ag_review")
        self.assertEqual(sorted(plan["assigned"]), sorted(["深算执行者", "独立复核员"]))

    def test_parses_bare_json_without_fence(self):
        """模型有时不写 ```json 围栏，直接给一段 JSON。"""
        raw = json.dumps({"summary": "直接给", "steps": [
            {"key": "only", "title": "一步", "capability": "agent_task"}]}, ensure_ascii=False)
        plan = agent_plan.parse(f"这是我的计划：\n{raw}\n完毕。", ROSTER)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan["steps"]), 1)

    def test_assignee_name_tolerates_whitespace_and_case(self):
        """模型常把名字改写（大小写/空格），不该因此丢掉它的分派决定。"""
        text = _plan_text([{"key": "a", "title": "t", "assign_to": "independent reviewer"}])
        roster = [{"id": "ag_x", "name": "Independent Reviewer", "capabilities": [], "meta": {}}]
        plan = agent_plan.parse(text, roster)
        self.assertEqual(plan["steps"][0]["payload"]["assigned_agent"], "ag_x")

    def test_unknown_assignee_is_recorded_not_fatal(self):
        """指派了不存在的 Agent：记下来，但计划仍然可用（按能力匹配兜底）。"""
        text = _plan_text([{"key": "a", "title": "t", "assign_to": "压根没有的人"}])
        plan = agent_plan.parse(text, ROSTER)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["unresolved_assignments"], ["压根没有的人"])
        self.assertNotIn("assigned_agent", plan["steps"][0]["payload"])

    def test_empty_assignee_means_let_platform_match(self):
        text = _plan_text([{"key": "a", "title": "t", "assign_to": ""}])
        plan = agent_plan.parse(text, ROSTER)
        self.assertNotIn("assigned_agent", plan["steps"][0]["payload"])
        self.assertEqual(plan["unresolved_assignments"], [])

    def test_rejects_garbage(self):
        for bad in ("我看了一下，这个目标太模糊了。", "", "```json\n{不是 json}\n```", '{"steps": []}'):
            self.assertIsNone(agent_plan.parse(bad, ROSTER), f"应拒绝：{bad!r}")

    def test_rejects_cyclic_dependency(self):
        """成环的计划落库会让整批任务永久 Blocked，必须在解析阶段就否掉。"""
        text = _plan_text([
            {"key": "a", "title": "A", "depends_on": ["b"]},
            {"key": "b", "title": "B", "depends_on": ["a"]},
        ])
        # _validate 只保留「前面已出现」的依赖，因此 a 的 b 依赖会被丢，
        # 剩下 b→a，不成环。这里断言解析结果里没有指向后面的非法依赖。
        plan = agent_plan.parse(text, ROSTER)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["steps"][0]["depends_on"], [])

    def test_parse_passes_through_analysis_and_assessment(self):
        """主 Agent 的整体分析与能力研判原样进 plan，平台不解析、不分类。"""
        text = "```json\n" + json.dumps({
            "summary": "s",
            "analysis": "整体分析：目标可并行，需要 exec 与 read 两种权限",
            "agent_assessment": [
                {"name": "深算执行者", "assessment": "有 exec 边界，适合打点"},
                {"name": "独立复核员", "assessment": "只读，适合复核"},
            ],
            "steps": [{"key": "a", "title": "收集", "capability": "agent_task",
                       "assign_to": "深算执行者"}],
        }, ensure_ascii=False) + "\n```"
        plan = agent_plan.parse(text, ROSTER)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["analysis"], "整体分析：目标可并行，需要 exec 与 read 两种权限")
        self.assertEqual(plan["agent_assessment"], [
            {"name": "深算执行者", "assessment": "有 exec 边界，适合打点", "sources": []},
            {"name": "独立复核员", "assessment": "只读，适合复核", "sources": []},
        ])

    def test_parse_step_carries_match_reason_and_no_kind(self):
        """每步 payload 有分配三件套 + match_reason / assign_reason，且不含 kind。"""
        text = "```json\n" + json.dumps({
            "summary": "s",
            "steps": [{"key": "a", "title": "扫描", "capability": "port_scan",
                       "assign_to": "深算执行者", "match_reason": "研判后分配它",
                       "payload": {"kind": "scan", "keep": 1}}],
        }, ensure_ascii=False) + "\n```"
        plan = agent_plan.parse(text, ROSTER)
        payload = plan["steps"][0]["payload"]
        self.assertEqual(payload["assigned_agent"], "ag_exec")
        self.assertEqual(payload["assigned_agent_name"], "深算执行者")
        self.assertEqual(payload["match_reason"], "研判后分配它")
        self.assertEqual(payload["assign_reason"], "研判后分配它")
        self.assertNotIn("kind", payload)
        self.assertEqual(payload.get("keep"), 1)

    def test_capability_is_not_rewritten(self):
        """capability 是任意语义字符串：不再有白名单改写 / 按关键词降级。"""
        text = "```json\n" + json.dumps({
            "summary": "s",
            "steps": [{"key": "a", "title": "自定义步骤",
                       "capability": "随便写的语义/Whatever"}],
        }, ensure_ascii=False) + "\n```"
        plan = agent_plan.parse(text, ROSTER)
        self.assertEqual(plan["steps"][0]["capability"], "随便写的语义/Whatever")
        self.assertNotIn("kind", plan["steps"][0]["payload"])


class TestGenericExecutionCapability(unittest.TestCase):
    """能力标签已移除：所有 Agent 一视同仁「恒可服务」，能力评分恒为中性。

    保留这三个用例名，是为了钉住兼容垫片的行为不再回退成按 capabilities
    过滤或按 capability 精确匹配打分 —— 那正是 2026-11-12 删掉的分类逻辑。
    """

    def test_registry_scores_agent_task_as_generic(self):
        """can_serve 是恒 True 的兼容垫片，不再按能力标签判断能否接活。"""
        agent = {"id": "a", "name": "外部", "role": "worker",
                 "capabilities": ["agent_task"], "meta": {}}
        task = {"capability": "analysis", "title": "t", "payload": {}}
        self.assertTrue(registry.can_serve(agent, task))
        self.assertTrue(registry.can_serve({"capabilities": []}, task),
                        "没声明任何能力也恒可服务：归谁由主 Agent 分配决定")

    def test_claim_side_accepts_agent_task_for_fine_capability(self):
        """_serves / _serves_as 恒 True，capability 不再参与领取过滤。"""
        from backend import workers

        self.assertTrue(workers._serves(["agent_task"], "analysis"))
        self.assertTrue(workers._serves(["agent_task"], "report_writing"))
        self.assertTrue(workers._serves([], "随便什么能力"))
        self.assertTrue(workers._serves_as({"id": "w"}, "planning", True))

    def test_capability_score_is_neutral_and_score_parts_exclude_it(self):
        """精确匹配不再优先：_capability_score 恒 1.0，score() 分项不含 capability。"""
        generic = {"id": "g", "name": "通用", "role": "worker",
                   "capabilities": ["agent_task"], "meta": {}}
        exact = {"id": "e", "name": "精确", "role": "worker",
                 "capabilities": ["analysis"], "meta": {}}
        task = {"capability": "analysis", "title": "t", "payload": {}}
        self.assertEqual(registry._capability_score(exact, task), 1.0)
        self.assertEqual(registry._capability_score(generic, task), 1.0,
                         "精确声明不再得分更高：能力分类评分已整体移除")
        parts = registry.score({"id": "x", "metrics": {}, "max_concurrency": 1,
                                "running": 0}, task)["parts"]
        self.assertEqual(set(parts), {"history", "load", "success_rate", "speed"})
        self.assertNotIn("capability", parts)


class TestPrompt(unittest.TestCase):
    @structured
    def test_prompt_lists_roster_and_allows_self_assignment(self):
        prompt = agent_plan.build_prompt(
            {"name": "验收", "goal": "说明协作机制", "targets": []}, ROSTER
        )
        self.assertIn("深算执行者", prompt)
        self.assertIn("独立复核员", prompt)
        self.assertIn("assign_to", prompt)
        # 主 Agent 也是执行者：分完任务不该空等，这一步必须写进提示词，
        # 否则它会把自己排除在分配之外，然后一直空闲到项目结束。
        self.assertIn("你也是执行者", prompt)
        self.assertIn("分完任务不要空等", prompt)
        self.assertNotIn("不要把「汇总」之外的活派给自己", prompt)

    def test_prompt_marks_master_as_self(self):
        """花名册里必须标出「（你自己）」，否则模型会把自己的名字当陌生终端。"""
        roster = [
            {"id": "m", "name": "主 Agent", "is_master": True, "capabilities": ["agent_task"],
             "meta": {}},
            {"id": "w", "name": "下属", "is_master": False, "capabilities": ["agent_task"], "meta": {}},
        ]
        prompt = agent_plan.build_prompt({"goal": "g", "targets": []}, roster)
        self.assertIn("主 Agent（你自己）", prompt)
        self.assertNotIn("下属（你自己）", prompt)

    def test_prompt_when_no_roster(self):
        prompt = agent_plan.build_prompt({"goal": "一个人做", "targets": []}, [])
        self.assertIn("目前没有任何在线的 Agent", prompt)

    def test_prompt_roster_uses_self_description_and_concurrency(self):
        """花名册条目给的是能力自述 / 边界 / 并发 / 战绩，不含分类标签。

        提示词里「平台不给 Agent 打任何能力标签」是说明文字；这里只盯
        以 "- " 开头的花名册条目行，确保字段本身不再叫能力/技能标签。
        """
        prompt = agent_plan.build_prompt({"goal": "g", "targets": []}, ROSTER)
        agent_lines = [ln for ln in prompt.splitlines()
                       if ln.startswith("- ") and "能力自述" in ln]
        self.assertEqual(len(agent_lines), 2)
        for ln in agent_lines:
            self.assertIn("能力自述", ln)
            self.assertIn("并发", ln)
            self.assertNotIn("能力标签", ln)
            self.assertNotIn("技能标签", ln)
            self.assertNotIn("能力标签参考", ln)
        self.assertNotIn("技能标签：", prompt)
        self.assertNotIn("能力标签参考", prompt)


class TestPlanSpec(unittest.TestCase):
    def test_plan_spec_orders_analysis_assessment_steps(self):
        """两份规范都要求先写 analysis、再 agent_assessment、最后 steps。"""
        for spec in (agent_plan.PLAN_SPEC, agent_plan.PLAN_SPEC_FREEDOM):
            self.assertIn('"analysis"', spec)
            self.assertIn('"agent_assessment"', spec)
            self.assertIn('"steps"', spec)
            self.assertLess(spec.index('"analysis"'), spec.index('"agent_assessment"'),
                            "整体分析必须写在能力研判之前")
            self.assertLess(spec.index('"agent_assessment"'), spec.index('"steps"'),
                            "能力研判必须写在分工步骤之前")
        self.assertIn("顺序不能反", agent_plan.PLAN_SPEC)
        self.assertIn("先分析再分工", agent_plan.PLAN_SPEC_FREEDOM)


class TestRoster(unittest.TestCase):
    def test_includes_master_and_excludes_offline(self):
        agents = [
            {"id": "m", "name": "主", "status": "online", "capabilities": [], "meta": {}},
            {"id": "w1", "name": "在线下属", "status": "online", "capabilities": ["agent_task"], "meta": {}},
            {"id": "w2", "name": "离线下属", "status": "offline", "capabilities": [], "meta": {}},
        ]
        roster = agent_plan.describe_roster(agents, "m")
        names = [a["name"] for a in roster]
        self.assertEqual(names, ["主", "在线下属"],
                         "主 Agent 自己也在可指派名单里（能给自己派活），离线的不能")
        master_entry = next(a for a in roster if a["id"] == "m")
        self.assertTrue(master_entry["is_master"], "主 Agent 那条必须带 is_master 标记")

    def test_master_can_resolve_assign_to_self(self):
        """主 Agent 把 assign_to 写成自己的名字，必须能解析成自己。"""
        agents = [
            {"id": "m", "name": "主 Agent", "status": "online", "capabilities": ["agent_task"], "meta": {}},
            {"id": "w", "name": "下属", "status": "online", "capabilities": ["agent_task"], "meta": {}},
        ]
        roster = agent_plan.describe_roster(agents, "m")
        self.assertEqual((agent_plan.resolve_assignee("主 Agent", roster) or {}).get("id"), "m")

    def test_busy_agents_are_assignable(self):
        agents = [{"id": "w", "name": "忙但能干", "status": "busy", "capabilities": [], "meta": {}}]
        self.assertEqual(len(agent_plan.describe_roster(agents, "m")), 1)

    def test_describe_roster_has_no_capabilities_or_skills(self):
        """花名册只给客观事实，不再输出 capabilities / skills 字段。"""
        agents = [{"id": "w", "name": "老终端", "status": "online",
                   "capabilities": ["agent_task"],
                   "meta": {"accept": ["read"], "skills": ["audit"], "affinity": "scan"}}]
        entry = agent_plan.describe_roster(agents, "m")[0]
        self.assertEqual(set(entry), {"id", "name", "is_master", "meta",
                                      "max_concurrency", "accept", "strengths",
                                      "endpoint", "performance"})
        self.assertNotIn("capabilities", entry)
        self.assertNotIn("skills", entry)
        self.assertEqual(entry["accept"], ["read"])


class TestAssigneeSelfMarker(unittest.TestCase):
    """2026-11-13 真实跑出来的坑：花名册把主 Agent 标成「pi Agent（你自己）」，
    模型整串照抄进 assign_to，旧解析器不认括号，两步指派被丢掉 ——
    主 Agent 想自己做的基线侦察被别的终端领走，汇总报告无人认领。
    """

    def roster(self):
        return [
            {"id": "wk_pi", "name": "pi Agent", "is_master": True,
             "capabilities": [], "meta": {"accept": ["read"]}},
            {"id": "wk_dsh", "name": "DeepSeek Harness", "is_master": False,
             "capabilities": [], "meta": {"accept": ["read", "write", "exec"]}},
        ]

    def test_name_with_self_marker_resolves_to_master(self):
        for raw in ("pi Agent（你自己）", "pi Agent(你自己)", "pi  Agent （你自己）"):
            got = agent_plan.resolve_assignee(raw, self.roster())
            self.assertEqual(got["id"], "wk_pi", raw)

    def test_bare_self_reference_resolves_to_master(self):
        for raw in ("（你自己）", "(你自己)", "我自己", "主 Agent", "master"):
            got = agent_plan.resolve_assignee(raw, self.roster())
            self.assertEqual(got["id"], "wk_pi", raw)

    def test_plain_name_id_and_unknown_still_behave(self):
        self.assertEqual(agent_plan.resolve_assignee("DeepSeek Harness", self.roster())["id"], "wk_dsh")
        self.assertEqual(agent_plan.resolve_assignee("wk_dsh", self.roster())["id"], "wk_dsh")
        self.assertIsNone(agent_plan.resolve_assignee("不存在的终端", self.roster()))

    def test_parse_keeps_master_assignment_with_self_marker(self):
        text = _plan_text([
            {"key": "s1", "title": "基线侦察", "capability": "analysis",
             "assign_to": "pi Agent（你自己）", "match_reason": "我自己做基线最快"},
        ])
        plan = agent_plan.parse(text, self.roster())
        self.assertEqual(plan["unresolved_assignments"], [])
        self.assertEqual(plan["steps"][0]["payload"]["assigned_agent"], "wk_pi")
        self.assertEqual(plan["steps"][0]["payload"]["assigned_agent_name"], "pi Agent")

    def test_prompt_and_specs_tell_model_to_strip_marker(self):
        self.assertIn("assign_to 请只写名字本身", agent_plan.build_prompt(
            {"id": "p", "name": "p", "goal": "g", "targets": []}, self.roster()))
        for spec in (agent_plan.PLAN_SPEC, agent_plan.PLAN_SPEC_FREEDOM):
            self.assertIn("（你自己）", spec)
            self.assertIn("不要带", spec)


class TestCoverageLedger(unittest.TestCase):
    """主 Agent 必须先自己列攻击面覆盖表：不测的必须写原因，静默跳过算缺陷。

    这是「不缩水」的落点 —— 平台不给 66 项模板（那样又变成平台规定方法论），
    而是要求它自己枚举、逐条交代，用户能一眼看到漏了什么。
    """

    def test_validate_keeps_coverage_with_reasons(self):
        plan = planner._validate({
            "steps": [{"key": "s1", "title": "t"}],
            "coverage": [
                {"surface": "认证与会话", "decision": "测", "step_key": "s1"},
                {"surface": "业务逻辑（注册/找回）", "decision": "不测", "reason": "无注册入口，授权未覆盖"},
                {"surface": "", "decision": "测"},
                "不是对象",
            ],
        })
        cov = plan["coverage"]
        self.assertEqual(len(cov), 2, "空 surface 与非对象行被丢弃")
        self.assertEqual(cov[0]["decision"], "测")
        self.assertEqual(cov[0]["step_key"], "s1")
        self.assertEqual(cov[1]["decision"], "不测")
        self.assertEqual(cov[1]["reason"], "无注册入口，授权未覆盖")

    def test_goal_analysis_passes_through(self):
        """目标解析要单独成字段：先证明「它怎么理解委托」，再谈方案。"""
        raw = {"goal_analysis": "委托：指纹+响应头+端口+敏感路径+报告", "analysis": "技术分析",
               "steps": [{"key": "a", "title": "t"}]}
        plan = agent_plan.parse(
            "```json\n" + json.dumps(raw, ensure_ascii=False) + "\n```", ROSTER)
        self.assertEqual(plan["goal_analysis"], "委托：指纹+响应头+端口+敏感路径+报告")
        validated = planner._validate(raw)
        self.assertEqual(validated["goal_analysis"], "委托：指纹+响应头+端口+敏感路径+报告")

    def test_parse_returns_coverage(self):
        raw = {
            "summary": "s",
            "coverage": [{"surface": "版本指纹 → CVE", "decision": "测", "step_key": "a"}],
            "steps": [{"key": "a", "title": "指纹与 CVE"}],
        }
        plan = agent_plan.parse(
            "```json\n" + json.dumps(raw, ensure_ascii=False) + "\n```", ROSTER)
        self.assertEqual(plan["coverage"][0]["surface"], "版本指纹 → CVE")
        self.assertEqual(plan["coverage"][0]["step_key"], "a")

    def test_archive_keeps_coverage_and_reasons_after_delete(self):
        """删会话前落快照：覆盖表与分工理由只存在事件流里，删完就没界面入口了。"""
        from backend import archive

        db.reset_all()
        pid = "pj_archive_test"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "归档测试", "授权渗透", "[]", "Cancelled", "pending", "", db.now(), db.now()))
        payload = {"analysis": "整体分析：单入口。", "coverage": [
            {"surface": "认证与会话", "decision": "测", "step_key": "step2"},
            {"surface": "弱口令", "decision": "不测", "reason": "授权不含账号接管"},
        ], "agent_assessment": [{"name": "dsh", "assessment": "适合发包", "sources": ["https://x"]}]}
        db.insert(
            "INSERT INTO events(ts,type,project_id,task_id,actor,level,message,payload,idem) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "plan.analysis", pid, "", "pi", "info", "分析", db.jdumps(payload), None))
        db.insert(
            "INSERT INTO events(ts,type,project_id,task_id,actor,level,message,payload,idem) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (db.now(), "plan.assignment", pid, "", "pi", "info", "分工：认证 → dsh", "{}", None))

        path = archive.dump(pid)
        self.assertIsNotNone(path, "有项目行和事件时应生成归档")
        text = path.read_text(encoding="utf-8")
        self.assertIn("攻击面覆盖", text)
        self.assertIn("弱口令", text)
        self.assertIn("授权不含账号接管", text)
        self.assertIn("分工：认证 → dsh", text)
        self.assertIn("整体分析：单入口", text)
        path.unlink(missing_ok=True)

    def test_checklist_view_is_a_map_not_a_tick_sheet(self):
        """技能包漏洞目录被抽成「参考视图」：给类别与条目，但不许当打勾表。"""
        from backend import checklist

        cats = checklist.load()
        self.assertGreaterEqual(len(cats), 7, "7 大类")
        self.assertGreaterEqual(sum(len(c["items"]) for c in cats), 60, "至少 60 项条目")
        self.assertTrue(all(c["items"] for c in cats), "每类都要有解析出的条目")

        view = checklist.block()
        self.assertIn("攻击面参考视图", view)
        self.assertIn("不是打勾表", view)
        self.assertIn("清单外", view)

    def test_prompt_carries_checklist_view(self):
        roster = [{"name": "主 Agent", "is_master": True, "meta": {}, "max_concurrency": 1,
                   "accept": [], "performance": {}}]
        prompt = agent_plan.build_prompt(
            {"id": "p", "name": "p", "goal": "授权渗透", "targets": []}, roster)
        self.assertIn("攻击面参考视图", prompt)
        self.assertIn("不是打勾表", prompt)
        self.assertIn("清单外", prompt)

    def test_freedom_spec_demands_full_coverage(self):
        spec = agent_plan.PLAN_SPEC_FREEDOM
        for key in ("coverage", "≥ 10 个任务", "优先并行", "CVE", "你自己也是执行者",
                    "写不出「为什么不做」"):
            self.assertIn(key, spec, f"规划规范缺少约束：{key}")

    def test_spec_separates_planning_from_execution_detail(self):
        """主 Agent 只定目标与边界，payload/命令/用例归执行者自己判断。"""
        freedom = agent_plan.PLAN_SPEC_FREEDOM
        for key in ("执行细节归执行者", "不要写具体 payload", "照本宣科的机器人"):
            self.assertIn(key, freedom, f"缺少职责分离约束：{key}")

    def test_spec_requires_goal_alignment(self):
        """方案必须由目标推导：目标限定范围时不许擅自扩成完整渗透。"""
        for spec in (agent_plan.PLAN_SPEC, agent_plan.PLAN_SPEC_FREEDOM):
            self.assertIn("目标", spec)
        freedom = agent_plan.PLAN_SPEC_FREEDOM
        # 三层：目标点名=必做、没提=自主判断（要写依据）、明确不适用才不测
        for key in ("方案由目标推导", "目标点名的项 = 必做项", "目标没提的，由你自主判断",
                    "不要因为「目标没提」就跳过", "analysis 第一段先对齐目标"):
            self.assertIn(key, freedom, f"缺少目标对齐约束：{key}")
        # 负载均衡：不能因为「不适合高频扫描」就把所有验证类活堆给同一个终端
        for key in ("别把同类活全压给一个终端", "不宜超过总数的 60%",
                    "「不适合高频扫描」不等于「不能发包」"):
            self.assertIn(key, freedom, f"缺少负载均衡约束：{key}")
        self.assertIn("按目标声明的范围覆盖攻击面", agent_plan.PLAN_SPEC)


class TestExternalAgentIntel(unittest.TestCase):
    """能力研判不能只看本机自述：外部情报要按 provider 注入、带来源、可追溯。"""

    def test_provider_mapping_and_unknown_terminal(self):
        self.assertEqual(agent_intel.provider_for("DeepSeek Harness"), "dsh")
        self.assertEqual(agent_intel.provider_for("Claude Review"), "claude")
        self.assertEqual(agent_intel.provider_for("pi Agent"), "pi")
        self.assertEqual(agent_intel.provider_for("CodeBuddy CLI"), "codebuddy")
        self.assertEqual(agent_intel.provider_for("某自研 CLI"), "")

    def test_intel_block_uses_vendor_facts_not_local_claims(self):
        block = agent_intel.intel_block([{"name": "DeepSeek Harness"}, {"name": "Claude Code"}])
        self.assertIn("外部能力情报", block)
        self.assertIn("不是本机自述", block)
        self.assertIn("未经安全审计", block)
        # 2026-11-13 压缩：来源行不再进提示词（详细档案留在 agent_profiles.json）
        self.assertNotIn("https://www.anthropic.com/product/claude-code", block)
        # 本机 bridges.json 里的自述不能被当成厂商能力写进情报
        self.assertNotIn("渗透执行主力", block)

    def test_same_provider_terminals_are_grouped(self):
        block = agent_intel.intel_block([{"name": "Claude Review"}, {"name": "Claude Code"}])
        # 压缩后不再写 "provider: xxx"，改为在同一条里列全本机终端名
        self.assertEqual(block.count("▸ Claude Code"), 1)
        self.assertIn("Claude Review、Claude Code", block)

    def test_unknown_terminal_is_explicitly_flagged(self):
        block = agent_intel.intel_block([{"name": "某自研 CLI"}])
        self.assertIn("无公开情报", block)
        self.assertIn("缺少公开资料", block)

    def test_sources_are_traceable(self):
        srcs = agent_intel.sources_for([{"name": "pi Agent"}, {"name": "Claude Code"}])
        self.assertTrue(any("pi.dev" in s for s in srcs))
        self.assertTrue(any("anthropic.com" in s for s in srcs))
        self.assertFalse(any("github.com/deepseek" in s for s in srcs))

    def test_build_prompt_injects_intel(self):
        roster = [{"name": "DeepSeek Harness", "is_master": False, "meta": {},
                   "max_concurrency": 1, "accept": [], "performance": {}}]
        prompt = agent_plan.build_prompt(
            {"id": "p", "name": "p", "goal": "g", "targets": []}, roster)
        self.assertIn("外部能力情报", prompt)
        self.assertIn("阶段：", prompt)
        self.assertIn("运行时不联网", prompt)

    def test_specs_require_sources(self):
        for spec in (agent_plan.PLAN_SPEC, agent_plan.PLAN_SPEC_FREEDOM):
            self.assertIn("外部能力情报", spec)
            self.assertIn("sources", spec)

    def test_validate_keeps_sources(self):
        plan = planner._validate({
            "steps": [{"key": "s1", "title": "侦察"}],
            "analysis": "整体分析",
            "agent_assessment": [{"name": "pi", "assessment": "适合归纳",
                                  "sources": ["https://pi.dev"]}],
        })
        self.assertEqual(plan["agent_assessment"][0]["sources"], ["https://pi.dev"])
        self.assertIn("sources", plan["agent_assessment"][0])

    def test_refresh_endpoint_is_registered(self):
        api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('r"/api/agent-intel/refresh"', api_src)
        self.assertIn('r"/api/agent-intel"', api_src)


class TestExperienceHygiene(unittest.TestCase):
    """历史经验不能把工具报错原文喂给主 Agent（2026-11-17 实测坑）。"""

    def test_junk_error_logs_filtered_out(self):
        from unittest.mock import patch

        fake = [
            {"title": "好经验", "content": "识别到旧版框架要先确认版本再匹配 CVE"},
            {"title": "脏数据", "content": "Command exited with code 1\nHCS_E_SERVICE_NOT_AVAILABLE"},
        ]
        with patch("backend.memory.retrieve", return_value=fake):
            out = agent_plan._experience_hints("pj_x", "目标")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "好经验")

    def test_spec_json_skeleton_is_compact(self):
        """JSON 示例只给骨架，不复述硬性要求里的长篇解释。"""
        spec = agent_plan.PLAN_SPEC_FREEDOM
        self.assertLess(len(spec), 4000, "规划规范又膨胀回去了")
        self.assertIn('"goal_analysis"', spec)
        self.assertIn('"coverage"', spec)


class TestExtractJson(unittest.TestCase):
    """JSON 抽取的边界：代码块优先；散文里的花括号不再毁掉整份 JSON（2026-12-02 优化）。"""

    def test_fenced_block_wins(self):
        text = '说明文字\n```json\n{"summary": "s", "steps": [{"key": "a"}]}\n```\n后面还有 {杂} 括号'
        obj = agent_plan._extract_json(text)
        self.assertEqual(obj["summary"], "s")

    def test_bare_json_with_trailing_prose_braces(self):
        """JSON 后跟含花括号的说明：朴素 find/rfind 会整份作废，平衡扫描能救回。"""
        text = '计划如下：\n{"summary": "s", "steps": [{"key": "a", "title": "t"}]}\n注意：输出时别用 {这种} 杂括号'
        obj = agent_plan._extract_json(text)
        self.assertIsNotNone(obj, "含尾部花括号的散文不应毁掉计划 JSON")
        self.assertEqual(obj["steps"][0]["key"], "a")

    def test_braces_inside_strings_do_not_confuse_depth(self):
        text = '{"summary": "含 {花括号} 的字符串", "steps": [{"key": "a"}]} 尾部 {杂}'
        obj = agent_plan._extract_json(text)
        self.assertIsNotNone(obj)
        self.assertEqual(obj["summary"], "含 {花括号} 的字符串")

    def test_no_json_returns_none(self):
        self.assertIsNone(agent_plan._extract_json("纯文字，没有 JSON"))
        self.assertIsNone(agent_plan._extract_json(""))

    def test_steps_not_list_rejected(self):
        """steps 不是 list 的对象不放行（假计划不进落库路径）。"""
        self.assertIsNone(agent_plan._extract_json('{"summary": "s", "steps": "nope"}'))


if __name__ == "__main__":
    unittest.main()
