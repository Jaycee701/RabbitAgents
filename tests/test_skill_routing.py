"""按「主 Agent 分配」派任务的回归测试（分类标签机制已整体移除）。

2026-11-12 架构重构：平台不再给任务 / Agent 打任何分类标签，也不再按
skills / affinity / kind / capability 评分选人。任务归谁只取决于主 Agent
的 assigned_agent 分配与 lead 的 prefer_executor 偏好。

覆盖五条线，全部离线：
1. claim 选优：未分配任务同分先到先得；分配 +10 / 偏好 +5；
   skills / affinity / kind 一律不影响分数；严格轮只接分配、放宽轮兜底；
2. planner._validate：capability 原样透传、payload.kind 清理、
   analysis / agent_assessment 透传、每步 match_reason（兼容旧 why）；
3. workers.register / heartbeat：capabilities / affinity / skills 一律不入库，
   旧 meta 里残留的 skills / affinity 在心跳里清掉；
4. 花名册与提示词：只给客观事实（能力自述 / 边界 / 并发 / 战绩），无分类标签；
5. registry.score / candidates：评分分项不含 capability，拒绝原因不再是「不具备所需能力」。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import config, db, registry, workers  # noqa: E402
from backend.master import agent_plan, decomposer, planner  # noqa: E402


def setUpModule():
    # 固定到与 tests/__init__.py 一致的结构化模式（agent.freedom=false），
    # 保证单独跑本模块时 accept 边界、字段裁剪等设置项行为确定、不依赖其它模块。
    db.init_db()
    db.reset_all()


def _project(status: str = "Running") -> str:
    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "技能路由测试", "目标", json.dumps(["http://127.0.0.1"]), status, "heuristic", "",
         db.now(), db.now()),
    )
    return pid


def _task(project_id: str, title: str = "任务", capability: str = "agent_task",
          payload: dict | None = None, status: str = "Ready") -> str:
    tid = db.new_id("tk")
    db.insert(
        "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, risk, "
        "payload, meta, created_at, updated_at, parent_task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project_id, title, "desc", capability, status, 5, "",
         json.dumps(payload or {}), json.dumps({}), db.now(), db.now(), ""),
    )
    return tid


# ---------------- 1. claim 选优：只认分配 / 偏好 ----------------
class TestClaimSelection(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = _project()

    def test_skills_do_not_change_claim_order(self):
        """skills 声明已忽略：两个未分配任务同分，按创建顺序先到先得。"""
        w = workers.register("审计专长", ["agent_task"], "cli://test", 1, "",
                             accept="read,write", skills="audit")
        first = _task(self.pid, title="侦察任务", payload={"kind": "recon"})
        _task(self.pid, title="审计任务", payload={"kind": "audit"})
        job = workers.claim(w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], first,
                         "skills=audit 不再加分，先创建的 recon 先被领走")
        self.assertNotIn("skills", w["meta"], "skills 参数连档案都不再写")

    def test_affinity_is_ignored_in_claim(self):
        """affinity 不再入库、也不再给偏好分。"""
        w = workers.register("扫描终端", ["agent_task"], "cli://test", 1, affinity="scan",
                             accept="read,exec")
        self.assertNotIn("affinity", w["meta"])
        first = _task(self.pid, title="审计任务", payload={"kind": "audit"})
        _task(self.pid, title="扫描任务", payload={"kind": "scan"})
        job = workers.claim(w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], first)

    def test_no_match_keeps_fifo(self):
        """都未被分配 → _match_score 全 0.0，保持先到先得。"""
        w = workers.register("万金油", ["agent_task"], "cli://test", 1, "", accept="read")
        first = _task(self.pid, title="先创建", payload={"kind": "recon"})
        _task(self.pid, title="后创建", payload={"kind": "audit"})
        job = workers.claim(w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], first, "无人占优时保持先到先得")

    def test_named_assignment_still_wins(self):
        """分配 +10 是唯一的优先依据：skills 命中也压不过分配。"""
        w = workers.register("被分配的", ["agent_task"], "cli://test", 1, "",
                             accept="read,write", skills="audit")
        _task(self.pid, title="审计任务", payload={"kind": "audit"})
        named = _task(self.pid, title="分配任务", capability="agent_task",
                      payload={"kind": "recon", "assigned_agent": w["id"]})
        job = workers.claim(w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], named, "分配 +10 应压过 skills 命中")


# ---------------- 2. planner._validate：清洗与透传 ----------------
class TestValidatePlan(unittest.TestCase):
    """infer_kind / 分类词表已删除；_validate 只做字段清洗与显式产物透传。"""

    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_capability_is_preserved_verbatim(self):
        """capability 是主 Agent 的语义描述：不查表、不白名单改写、不降级。"""
        plan = planner._validate({
            "summary": "s",
            "steps": [
                {"key": "a", "title": "扫端口", "capability": "port_scan"},
                {"key": "b", "title": "审代码", "capability": "随便写的语义"},
                {"key": "c", "title": "查漏洞", "capability": "vuln_probe/自定义"},
            ],
        })
        self.assertIsNotNone(plan)
        self.assertEqual([s["capability"] for s in plan["steps"]],
                         ["port_scan", "随便写的语义", "vuln_probe/自定义"])
        for step in plan["steps"]:
            self.assertNotIn("kind", step["payload"])

    def test_residual_kind_is_stripped_from_payload(self):
        """旧计划/旧库残留的 payload.kind 一律清掉，其它字段原样保留。"""
        plan = planner._validate({
            "summary": "s",
            "steps": [{"key": "a", "title": "扫端口", "capability": "port_scan",
                       "payload": {"kind": "scan", "target": "http://x", "keep": 1}}],
        })
        payload = plan["steps"][0]["payload"]
        self.assertNotIn("kind", payload)
        self.assertEqual(payload.get("target"), "http://x")
        self.assertEqual(payload.get("keep"), 1)

    def test_analysis_is_passed_through(self):
        """顶层 analysis 原样透传（平台不解析、不从中推导分类）。"""
        text = "整体分析：目标分两步，先摸清资产再复核，需要 exec 权限。"
        plan = planner._validate({"summary": "s", "analysis": text,
                                  "steps": [{"key": "a", "title": "t"}]})
        self.assertEqual(plan["analysis"], text)

    def test_agent_assessment_is_normalized_and_capped(self):
        """agent_assessment 归一为 [{name, assessment, sources}]，最多 32 条。"""
        rows = [{"name": f"终端{i}", "assessment": f"研判{i}"} for i in range(40)]
        rows += ["不是对象", {"name": "", "assessment": "只有备注"}, {"name": "无备注"}]
        plan = planner._validate({"summary": "s", "agent_assessment": rows,
                                  "steps": [{"key": "a", "title": "t"}]})
        got = plan["agent_assessment"]
        self.assertEqual(len(got), 32, "最多 32 条")
        for row in got:
            self.assertEqual(set(row), {"name", "assessment", "sources"})
        self.assertEqual(got[0], {"name": "终端0", "assessment": "研判0", "sources": []})
        # 只有备注、没有名字的条目也保留；非对象行被跳过。
        plan2 = planner._validate({"summary": "s",
                                   "agent_assessment": ["不是对象",
                                                       {"name": "", "assessment": "只有备注"}],
                                   "steps": [{"key": "a", "title": "t"}]})
        self.assertEqual(plan2["agent_assessment"], [{"name": "", "assessment": "只有备注", "sources": []}])

    def test_match_reason_falls_back_to_why(self):
        """每步带 match_reason；老计划写 why 也能落进来。"""
        plan = planner._validate({"summary": "s", "steps": [
            {"key": "a", "title": "t1", "match_reason": "新理由"},
            {"key": "b", "title": "t2", "why": "旧理由"},
            {"key": "c", "title": "t3"},
        ]})
        self.assertEqual(plan["steps"][0]["match_reason"], "新理由")
        self.assertEqual(plan["steps"][1]["match_reason"], "旧理由")
        self.assertEqual(plan["steps"][2]["match_reason"], "")

    def test_decomposer_no_longer_injects_kind(self):
        """落库路径同样清 kind，并把 analysis / 研判 / match_reason 随任务送达。"""
        pid = _project()
        plan = {
            "summary": "s", "intent": "security",
            "analysis": "整体分析", "agent_assessment": [{"name": "A", "assessment": "适合"}],
            "steps": [{"key": "a", "title": "扫端口", "capability": "port_scan",
                       "risk": "active", "depends_on": [], "payload": {"kind": "legacy"},
                       "match_reason": "分配理由"}],
        }
        decomposer.apply_plan({"id": pid}, plan, "测试")
        row = db.q1("SELECT payload FROM tasks WHERE project_id=? AND capability='port_scan'", (pid,))
        payload = db.jloads(row["payload"], {})
        self.assertNotIn("kind", payload, "apply_plan 不再补 kind，反而清掉残留")
        self.assertEqual(payload.get("plan_analysis"), "整体分析")
        # decomposer 原样透传研判数组，不做字段归一（归一只发生在 planner._validate）
        self.assertEqual(payload.get("agent_assessment"), [{"name": "A", "assessment": "适合"}])
        self.assertEqual(payload.get("match_reason"), "分配理由")


# ---------------- 3. _match_score：只认 assigned_agent / prefer_executor ----------------
class TestMatchScore(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_unnamed_task_scores_zero(self):
        w = {"id": "wk_x", "meta": {"skills": ["audit"], "affinity": "audit",
                                    "strengths": "擅长 audit"}}
        task = {"payload": db.jdumps({"kind": "audit", "lane": 1}), "meta": {}}
        self.assertEqual(workers._match_score(w, task, {}), 0.0,
                         "skills / affinity / strengths / kind 全都不再计分")
        self.assertEqual(workers._match_score(w, task, {}, {"audit": 0.99}), 0.0,
                         "第 4 个 kind_hist 是忽略的兼容参数")

    def test_named_and_preferred_scores(self):
        w = {"id": "wk_x", "meta": {}}
        plain = {"payload": db.jdumps({}), "meta": {}}
        named = {"payload": db.jdumps({"assigned_agent": "wk_x"}), "meta": {}}
        self.assertEqual(workers._match_score(w, plain, {}), 0.0)
        self.assertEqual(workers._match_score(w, plain, {"prefer_executor": "wk_x"}), 5.0)
        self.assertEqual(workers._match_score(w, named, {}), 10.0)
        self.assertEqual(workers._match_score(w, named, {"prefer_executor": "wk_x"}), 15.0)
        self.assertEqual(workers._match_score({"id": "other", "meta": {}}, named, {}), 0.0,
                         "同样的任务，只有被分配者多 10 分")

    def test_skills_affinity_kind_never_change_score(self):
        w = {"id": "wk_x", "meta": {"skills": ["scan"], "affinity": "scan",
                                    "strengths": "扫描", "max_concurrency": 2}}
        task = {"payload": db.jdumps({"kind": "scan"}), "meta": {}}
        self.assertEqual(workers._match_score(w, task, {}), 0.0)
        task2 = {"payload": db.jdumps({"kind": "scan", "assigned_agent": "wk_x"}), "meta": {}}
        self.assertEqual(workers._match_score(w, task2, {}), 10.0,
                         "无论 skills/affinity/kind 多「对口」，都只有分配那 10 分")


# ---------------- 4. 登记档案：分类参数一律忽略 ----------------
class TestRegistrationProfile(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_register_ignores_capabilities_affinity_skills(self):
        """三个分类参数保留但一律忽略：两张 meta 都只留客观事实。"""
        w = workers.register("技能终端", ["audit", "scan"], "cli://test", 2,
                             affinity="audit", accept="read,write",
                             strengths="代码审计", skills="Scan, audit ,scan")
        self.assertEqual(w["capabilities"], [], "capabilities 不入库")
        agent_meta = (registry.get_agent(w["id"]) or {}).get("meta") or {}
        for store, label in ((w["meta"], "workers.meta"), (agent_meta, "agents.meta")):
            self.assertNotIn("skills", store, f"{label} 不该有 skills")
            self.assertNotIn("affinity", store, f"{label} 不该有 affinity")
            self.assertNotIn("capabilities", store, f"{label} 不该有 capabilities")
        self.assertEqual(set(w["meta"]), {"max_concurrency", "accept", "strengths"})
        self.assertEqual(w["meta"]["max_concurrency"], 2)
        self.assertEqual(w["meta"]["accept"], ["read", "write"])
        self.assertEqual(w["meta"]["strengths"], "代码审计")
        self.assertEqual(agent_meta.get("accept"), ["read", "write"])
        self.assertEqual(agent_meta.get("strengths"), "代码审计")

    def test_heartbeat_clears_legacy_skill_tags(self):
        """老库升级后 meta 里残留的 skills / affinity 会被心跳清掉。"""
        w = workers.register("换技能", ["agent_task"], "cli://test", 1, "", accept="read")
        for legacy in ({"skills": ["audit"]}, {"affinity": "scan"}):
            meta = {"max_concurrency": 1, "accept": ["read"], **legacy}
            db.x("UPDATE workers SET meta=? WHERE id=?", (db.jdumps(meta), w["id"]))
            registry.update_agent(w["id"], meta={"runtime": "pull-worker", **meta})
            workers.heartbeat(w["id"], skills="recon,scan")
            clean = (workers.get(w["id"]) or {}).get("meta") or {}
            agent_clean = (registry.get_agent(w["id"]) or {}).get("meta") or {}
            for key in legacy:
                self.assertNotIn(key, clean, f"workers.meta 不该残留 {key}")
                self.assertNotIn(key, agent_clean, f"agents.meta 不该残留 {key}")
            self.assertNotIn("skills", clean, "心跳的 skills 兼容参数也被忽略")

    def test_skills_param_never_lands_in_meta(self):
        """注册带不带 skills 都一样：meta 永远不出现该键（完全向后兼容）。"""
        w = workers.register("老终端", ["agent_task"], "cli://test", 1, "", accept="read",
                             skills="audit,recon")
        self.assertNotIn("skills", w["meta"])
        self.assertNotIn("affinity", w["meta"])
        self.assertNotIn("skills", (registry.get_agent(w["id"]) or {}).get("meta") or {})

    def test_orphan_remote_agent_deletable(self):
        """（保留回归）孤儿 remote 镜像（workers 行已不存在）必须能删。

        实测踩坑：remote 行的 workers 行被单独清掉后，两个删除口互相踢皮球 ——
        Worker 口 404、Agent 口「请走 Worker 移除接口」，卡片在池子里永远挂着。
        """
        aid = registry.register_agent(name="孤儿镜像", kind="remote",
                                      capabilities=["agent_task"], status="online")
        self.assertIsNone(workers.get(aid["id"]), "前置：workers 行不存在")
        ok, _ = registry.unregister_agent(aid["id"])
        self.assertTrue(ok, "孤儿镜像应可按普通 Agent 注销")
        self.assertIsNone(registry.get_agent(aid["id"]))


# ---------------- 5. 花名册 / 提示词：只给客观事实 ----------------
class TestRosterObjectiveOnly(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_roster_has_no_skill_tags_prompt_has_self_description(self):
        aid = registry.register_agent(name="技能工", kind="native", capabilities=["agent_task"],
                                      status="online",
                                      meta={"accept": ["read"], "strengths": "审计",
                                            "skills": ["audit", "recon"], "affinity": "scan"})
        roster = agent_plan.describe_roster(registry.list_agents(), master_id="someone-else")
        entry = next(r for r in roster if r["id"] == aid["id"])
        self.assertNotIn("skills", entry)
        self.assertNotIn("capabilities", entry)
        prompt = agent_plan.build_prompt({"name": "n", "goal": "g", "targets": []}, roster)
        self.assertIn("能力自述：审计", prompt)
        self.assertIn("并发：", prompt)
        self.assertNotIn("技能标签：", prompt)
        self.assertNotIn("能力标签参考", prompt)
        self.assertNotIn("能力标签：", prompt)
        # 花名册条目行不再用「能力标签 / 技能标签」做字段；提示词里
        # 「平台不给 Agent 打任何能力标签」是说明文字，不在条目行内。
        agent_lines = [ln for ln in prompt.splitlines()
                       if ln.startswith("- ") and "能力自述" in ln]
        self.assertTrue(agent_lines, "花名册条目应渲染能力自述")
        for ln in agent_lines:
            self.assertNotIn("能力标签", ln)
            self.assertNotIn("技能标签", ln)

    def test_roster_entry_has_only_objective_fields(self):
        aid = registry.register_agent(name="无技能工", kind="native", capabilities=["agent_task"],
                                      status="online", meta={"accept": ["read"]})
        roster = agent_plan.describe_roster(registry.list_agents(), master_id="x")
        entry = next(r for r in roster if r["id"] == aid["id"])
        self.assertEqual(set(entry), {"id", "name", "is_master", "meta", "max_concurrency",
                                      "accept", "strengths", "endpoint", "performance"})
        self.assertEqual(entry["strengths"], "")
        self.assertEqual(entry["accept"], ["read"])


# ---------------- 6. registry：评分与拒绝原因不再有分类 ----------------
class TestRegistryNoClassification(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_score_parts_exclude_capability(self):
        self.assertNotIn("capability", config.ROUTE_WEIGHTS)
        self.assertEqual(set(config.ROUTE_WEIGHTS), {"history", "load", "success_rate", "speed"})
        agent = {"id": "a", "metrics": {}, "max_concurrency": 2, "running": 0}
        scored = registry.score(agent, {"capability": "port_scan", "payload": {}})
        self.assertEqual(set(scored["parts"]), {"history", "load", "success_rate", "speed"})
        self.assertNotIn("capability", scored["parts"])

    def test_candidates_have_no_capability_rejection(self):
        registry.register_agent(name="只读", kind="native", capabilities=["agent_task"],
                                status="online", meta={"accept": ["read"]})
        registry.register_agent(name="离线的", kind="native", capabilities=[],
                                status="offline")
        out = registry.candidates({"capability": "analysis", "payload": {"needs": "exec"},
                                   "meta": {}})
        rejects = [str(item.get("rejected") or "") for item in out]
        self.assertTrue(rejects, "应当产生若干拒绝原因供检查")
        for text in rejects:
            self.assertNotIn("不具备所需能力", text)
            self.assertNotIn("能力标签", text)
        self.assertIn("超出终端能力边界（accept）", rejects,
                      "只读终端被拒的原因是显式的 accept 边界，不是能力分类")
        # 兼容垫片仍然恒为中性 / 开放
        self.assertEqual(registry.action_for("port_scan"), "")
        self.assertEqual(registry._capability_score({}, {}), 1.0)
        self.assertTrue(registry.can_serve({}, {}))

    def test_can_serve_and_serves_are_open_shims(self):
        self.assertTrue(workers._serves(["agent_task"], "analysis"))
        self.assertTrue(workers._serves([], "whatever"))
        self.assertTrue(workers._serves_as({"id": "w"}, "report_writing", True))


# ---------------- 7. 分发只认分配，不认分类声明 ----------------
class TestDispatchByNaming(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = _project()

    def test_named_task_only_goes_to_named_worker(self):
        w1 = workers.register("通用终端", ["agent_task"], "cli://a", 1, "",
                              accept="read,write,exec", skills="audit")
        w2 = workers.register("被分配终端", ["audit", "scan"], "cli://b", 1, "",
                              accept="read,write,exec")
        tid = _task(self.pid, title="分配任务", capability="随便写的语义",
                    payload={"assigned_agent": w2["id"]})
        self.assertIsNone(workers.claim(w1["id"]),
                          "声明了 skills=audit 也抢不走：指名者在线时两轮都让路")
        job = workers.claim(w2["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], tid)

    def test_unnamed_task_is_claimable_regardless_of_capabilities(self):
        w = workers.register("无标签终端", [], "cli://c", 1, "", accept="read")
        tid = _task(self.pid, title="未分配任务", capability="analysis")
        job = workers.claim(w["id"])
        self.assertIsNotNone(job, "未声明任何 capabilities 也能领未分配任务（放宽轮兜底）")
        self.assertEqual(job["task"]["id"], tid)


if __name__ == "__main__":
    unittest.main()
