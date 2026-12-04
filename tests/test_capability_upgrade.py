"""能力升级回归：把「为什么渗透能力上不去」的每个漏点钉住。

这一组测试对应 2026-11-09 的诊断结论，每条都曾经是真实断点：

1. 平台攒好的上下文（方法论/ROE/上游/编排 API/记忆）必须真的送到桥的提示词里；
2. 外部 Agent 的 findings 必须结构化回收（否则报告/看板永远是 0 条）；
3. 规划产物里的 capability / lane 只是主 Agent 的语义描述：原样保留、补并行 lane，
   平台不校验、不改写、不按标签派活；
4. 记忆要读得到（以前只写不读，每轮都从零开始）；
5. 主 Agent 分配的执行者暂时离线时，分工不能被丢掉；
6. 审查门要拦住「只回了落盘路径」和「高危无证据」；
7. 安全层要逐条校验多目标，而不是拿第一个目标自己跟自己比。
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from backend import assets, db, findings, memory, policy, registry, runtimes, security, workers
from backend.engine import orchestrator
from backend.master import agent_plan, reporter, reviewer
from tests import structured
from tools import bridge_agent as ba


# ---------------------------------------------------------------- 工具


def _project(targets=None, pid="pj_cap") -> str:
    now = db.now()
    db.x(
        "INSERT INTO projects(id,name,goal,targets,status,mode,roe,credentials,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pid, "能力验证", "授权渗透测试", json.dumps(targets if targets is not None else ["http://127.0.0.1:8000"]),
         "Running", "agent", "## ROE\n- 只允许授权范围", "{}", now, now),
    )
    return pid


def _task(pid: str, capability="agent_task", status="Ready", payload=None, title="任务") -> str:
    now = db.now()
    tid = db.new_id("tk")
    db.x(
        "INSERT INTO tasks(id,project_id,title,capability,status,risk,payload,meta,objective,"
        "deliverable,acceptance,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, pid, title, capability, status, "active", json.dumps(payload or {}), "{}",
         "目标", "结论", "有证据", now, now),
    )
    return tid


class _Base(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        db.set_setting("security.allow_active_scan_in_scope", "true")
        policy.limiter.reset()

    def tearDown(self):
        db.set_setting("security.policy", "")
        policy.limiter.reset()


# ---------------------------------------------------------------- 桥：上下文送达


class TestBridgeContextDelivery(_Base):
    def _job(self, **task_payload):
        task = {
            "id": "tk_1", "title": "注入验证", "description": "验证 /search 的反射型 XSS",
            "capability": "vuln_probe", "risk": "active",
            "objective": "确认 XSS 是否存在", "deliverable": "结论与证据",
            "acceptance": "有请求响应", "payload": task_payload,
        }
        context = {
            "roe": "只允许 10.0.0.0/24",
            "playbook": "PTES 七阶段方法论",
            "tool_guidelines": "限速 0.25s",
            "upstream": [{
                "title": "侦察", "capability": "recon", "output": "发现 /search 接口",
                "findings": [{"severity": "medium", "title": "目录列举", "detail": "/backup 可访问"}],
            }],
            "orchestration": {"role": "branch", "brief": "只做本任务", "api": {}},
            "memories": [{"title": "经验", "content": "先指纹再注入"}],
        }
        return {"execution_id": "ex_1", "project": {"id": "p", "name": "n", "goal": "g",
                                                    "targets": ["http://127.0.0.1:8000"]},
                "task": task, "context": context}

    def test_prompt_carries_platform_context(self):
        text = ba.build_prompt(self._job())["text"]
        self.assertIn("PTES 七阶段方法论", text)
        self.assertIn("只允许 10.0.0.0/24", text)
        self.assertIn("限速 0.25s", text)
        self.assertIn("发现 /search 接口", text)
        self.assertIn("目录列举", text)
        self.assertIn("先指纹再注入", text)

    def test_prompt_carries_findings_contract(self):
        text = ba.build_prompt(self._job())["text"]
        self.assertIn('"findings"', text)
        self.assertIn("confirmed|suspected", text)

    def test_planning_prompt_has_no_findings_contract(self):
        job = self._job()
        job["task"]["capability"] = "planning"
        job["task"]["payload"] = {"plan_prompt": "拆解目标"}
        info = ba.build_prompt(job)
        self.assertTrue(info["plan"])
        self.assertNotIn("交付格式（硬性）", info["text"])

    def test_missing_context_does_not_break_prompt(self):
        job = self._job()
        job.pop("context")
        text = ba.build_prompt(job)["text"]
        self.assertIn("要做的事：", text)
        self.assertNotIn("【平台上下文】", text)


class TestBridgeFindingsExtraction(unittest.TestCase):
    def test_extracts_findings_from_json_block(self):
        text = ("结论：/search 存在反射型 XSS。\n\n"
                "```json\n" + json.dumps({"findings": [{
                    "title": "反射型 XSS", "severity": "high", "confidence": "confirmed",
                    "location": "参数 q", "evidence": {"request": "GET /search?q=<x>",
                                                        "response": "<x>"}}]}) + "\n```")
        out = ba.extract_findings(text)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["severity"], "high")
        self.assertEqual(out[0]["confidence"], "confirmed")
        self.assertIn("request", out[0]["evidence"])

    def test_no_block_returns_empty(self):
        self.assertEqual(ba.extract_findings("只有结论，没有 JSON"), [])
        self.assertEqual(ba.extract_findings("```json\n{\"foo\": 1}\n```"), [])

    def test_tolerates_bare_list(self):
        text = "```json\n" + json.dumps([{"title": "信息泄露", "severity": "低危"}]) + "\n```"
        out = ba.extract_findings(text)
        self.assertEqual(out[0]["severity"], "low")

    def test_contract_template_is_not_a_finding(self):
        """Agent 把提示词里的示例块原样抄回来时，不能当成真实发现入库。"""
        template = ('```json\n{"findings": [\n'
                    '  {"title": "简短标题", "severity": "critical|high|medium|low|info",\n'
                    '   "confidence": "confirmed|suspected"}\n]}\n```')
        self.assertEqual(ba.extract_findings(template), [])
        self.assertEqual(findings.from_text(template), [])


# ---------------------------------------------------------------- findings 归一化


class TestFindingsModel(unittest.TestCase):
    def test_normalize_accepts_dict_and_list(self):
        got = findings.normalize({"sql_injection": {"severity": "严重", "detail": "登录框"}})
        self.assertEqual(got[0]["severity"], "critical")
        self.assertIn("sql_injection", got[0]["title"])
        self.assertEqual(findings.normalize([{"title": "x", "severity": "高危"}])[0]["severity"],
                         "high")

    def test_has_evidence_variants(self):
        self.assertTrue(findings.has_evidence({"evidence": {"request": "GET /", "response": "200"}}))
        self.assertTrue(findings.has_evidence({"evidence": ["raw text"]}))
        self.assertFalse(findings.has_evidence({"evidence": [{"task_id": "tk_1"}]}))
        self.assertTrue(findings.has_evidence({"repro": "复现步骤", "location": "/a?b=1"}))

    def test_from_text_picks_last_block(self):
        text = ('```json\n{"findings": [{"title": "旧", "severity": "low"}]}\n```\n'
                '```json\n{"findings": [{"title": "新", "severity": "high"}]}\n```')
        self.assertEqual(findings.from_text(text)[0]["title"], "新")

    def test_dedupe_merges_evidence(self):
        items = findings.normalize([
            {"title": "XSS", "location": "/a", "severity": "high"},
            {"title": "XSS", "location": "/a", "severity": "high",
             "confidence": "confirmed", "evidence": {"request": "GET /a?q=<x>"}},
        ])
        merged = findings.dedupe(items)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["confidence"], "confirmed")


# ---------------------------------------------------------------- 引擎上下文与记忆


class TestContextMemory(_Base):
    @structured
    def test_playbook_and_memory_reach_context(self):
        pid = _project()
        db.x("INSERT INTO memories(id,project_id,kind,title,content,source,conditions,status,hits,"
             "created_at,reviewed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             ("mm_1", pid, "experience", "SQL 注入打法", "先测单引号再看报错", "test",
              json.dumps({"capability": "vuln_probe"}), "approved", 0, db.now(), db.now()))
        tid = _task(pid, capability="vuln_probe", payload={"target": "http://127.0.0.1:8000"})
        ctx = orchestrator._context(db.load_task(tid))
        self.assertIn("注入", ctx.get("playbook") or "")
        self.assertTrue(ctx.get("memories"), ctx.keys())
        self.assertIn("SQL 注入打法", ctx["memories"][0]["title"])

    def test_playbook_is_capped(self):
        pid = _project()
        tid = _task(pid, capability="agent_task", payload={"target": "http://127.0.0.1:8000"})
        ctx = orchestrator._context(db.load_task(tid))
        playbook = ctx.get("playbook") or ""
        # 上限 32000：jiejieskill 的 SKILL.md（约 2.1 万）+ 通用守则要完整放得下，
        # 但不能无限长（references 全量展开是 25 万字符）。
        self.assertLessEqual(len(playbook), 33000)
        self.assertNotIn("未显示", playbook, "正常技能的 playbook 不该被截断")

    @structured
    def test_index_mode_cuts_prompt_cost(self):
        """skills.inject.mode=index 只注入摘要+索引：省 ~70% 输入，能力不降。"""
        from backend import skills as skills_mod

        full = skills_mod.for_capability("agent_task")
        index = skills_mod.for_capability("agent_task", mode="index")
        self.assertLess(len(index), 6000)
        self.assertLess(len(index), len(full) // 3)
        self.assertIn("skills/jiejieskill/SKILL.md", index)
        self.assertIn("references/checklist.md", index)

        pid = _project()
        tid = _task(pid, capability="agent_task", payload={"target": "http://127.0.0.1:8000"})
        db.set_setting("skills.inject.mode", "index")
        try:
            ctx = orchestrator._context(db.load_task(tid))
        finally:
            db.set_setting("skills.inject.mode", "full")
        self.assertLess(len(ctx.get("playbook") or ""), 6000)
        self.assertIn("references/checklist.md", ctx["playbook"])


# ---------------------------------------------------------------- 规划：能力、lane、指派


class TestPlanUpgrade(_Base):
    def _roster(self):
        # 用注册通道建一个真实 Agent，再把它置为离线（模拟「主 Agent 分配了一个
        # 暂时没起来的终端」——真实发生过的场景）。
        from backend import workers as workers_mod

        row = workers_mod.register("离线终端", ["agent_task"], "cli://x", 1, "",
                                   accept="read,write,exec")
        db.x("UPDATE agents SET status='offline' WHERE id=?", (row["id"],))
        db.x("UPDATE workers SET status='offline' WHERE id=?", (row["id"],))
        return row["id"]

    def test_parse_fills_lanes_and_keeps_specific_capability(self):
        plan = agent_plan.parse(json.dumps({"steps": [
            {"key": "a", "title": "指纹", "capability": "recon", "description": "探指纹"},
            {"key": "b", "title": "注入", "capability": "vuln_probe", "description": "测注入"},
            {"key": "c", "title": "报告", "capability": "report_writing", "depends_on": ["a", "b"]},
        ]}), [])
        self.assertIsNotNone(plan)
        self.assertEqual([s["payload"]["lane"] for s in plan["steps"]], [1, 2, 3])
        # capability 只是主 Agent 写的语义描述：原样保留，不再降级/改写
        self.assertEqual(plan["steps"][1]["capability"], "vuln_probe")
        # lane_key 按步骤序号补，不再从任务类型标签推导
        self.assertEqual(plan["steps"][1]["payload"]["lane_key"], "lane2")

    def test_offline_named_agent_keeps_assignment(self):
        wid = self._roster()
        agents = registry.list_agents()
        plan = agent_plan.parse(json.dumps({"steps": [
            {"key": "a", "title": "指纹", "capability": "recon", "assign_to": "离线终端"},
            {"key": "b", "title": "注入", "capability": "vuln_probe",
             "assign_to": "离线终端", "depends_on": ["a"]},
        ]}), [], agents)
        self.assertIsNotNone(plan)
        named = [s["payload"].get("assigned_agent") for s in plan["steps"]]
        self.assertTrue(all(x == wid for x in named), named)
        self.assertTrue(any("不在线" in w for w in plan["assignment_warnings"]))

    def test_unknown_capability_is_preserved(self):
        """平台不认识的能力名不再降级成 agent_task —— 分类词表已从平台移除。"""
        plan = agent_plan.parse(json.dumps({"steps": [
            {"key": "a", "title": "跑 nmap", "capability": "nmap"},
        ]}), [])
        self.assertEqual(plan["steps"][0]["capability"], "nmap")

    def test_plan_prompt_requires_analysis_and_assessment(self):
        """规划规范先要求整体分析与逐个能力研判，且不含任何能力清单/分类词表。"""
        for spec in (agent_plan.PLAN_SPEC, agent_plan.PLAN_SPEC_FREEDOM):
            for token in ("analysis", "agent_assessment", "assign_to", "match_reason"):
                self.assertIn(token, spec)
            # 旧能力清单片段不该再出现（平台不再提供能力目录）
            for stale in ("vuln_probe", "port_scan", "CAPABILITY_POOL", "能力标签参考"):
                self.assertNotIn(stale, spec)
        prompt = agent_plan.build_prompt({"goal": "对目标做授权渗透", "targets": ["https://x"]},
                                         [{"id": "w1", "name": "终端", "is_master": False,
                                           "meta": {}}])
        self.assertIn("agent_assessment", prompt)
        self.assertNotIn("vuln_probe", prompt)


# ---------------------------------------------------------------- 审查门


class TestReviewGate(_Base):
    """审查只拦「真的什么都没交付」，形态问题一律降级为提示。"""

    def test_artifact_path_only_is_warning_not_blocker(self):
        got = reviewer.review(
            {"capability": "agent_task"},
            {"ok": True,
             "output": "Successfully wrote to reports/recon-headers-blocked-wk_007c6b27f8.md",
             "data": {}},
        )
        self.assertTrue(got["passed"], got["verdict"])
        self.assertTrue(any("落盘路径" in w for w in got["warnings"]))

    def test_vuln_probe_without_findings_is_warning(self):
        got = reviewer.review(
            {"capability": "vuln_probe"},
            {"ok": True, "output": "跑了一轮扫描，看起来还行，具体结论待补充。", "data": {}},
        )
        self.assertTrue(got["passed"], got["verdict"])
        self.assertTrue(got["warnings"])

    def test_vuln_probe_negative_conclusion_passes(self):
        got = reviewer.review(
            {"capability": "vuln_probe"},
            {"ok": True,
             "output": "对 6 个参数各发 4 个最小请求，全部返回 200 且无 SQL 报错特征，未发现注入。",
             "data": {}},
        )
        self.assertTrue(got["passed"], got["verdict"])
        self.assertEqual(got["warnings"], [])

    def test_high_finding_without_evidence_warns_but_passes(self):
        payload = {"findings": [{"title": "SQLi", "severity": "high", "detail": "登录框"}]}
        got = reviewer.review(
            {"capability": "vuln_probe"},
            {"ok": True, "output": "确认存在 SQL 注入，见下。\n\n```json\n"
                                   + json.dumps(payload) + "\n```", "data": {}},
        )
        self.assertTrue(got["passed"], got["verdict"])
        self.assertTrue(any("证据" in w for w in got["warnings"]))

    def test_high_finding_with_evidence_passes_clean(self):
        payload = {"findings": [{"title": "SQLi", "severity": "high", "detail": "登录框",
                                 "location": "user", "evidence": {
                                     "request": "POST /login user='",
                                     "response": "You have an error in your SQL syntax"}}]}
        got = reviewer.review(
            {"capability": "vuln_probe"},
            {"ok": True, "output": "确认存在 SQL 注入。\n\n```json\n"
                                   + json.dumps(payload) + "\n```", "data": {}},
        )
        self.assertTrue(got["passed"], got["verdict"])
        self.assertEqual(got["warnings"], [])

    def test_missing_native_fields_only_matter_for_native_results(self):
        """外部 Agent 不该被要求返回 data.addresses 这种原生字段。"""
        task = {"capability": "recon", "objective": "被动资产收集"}
        external = reviewer.review(
            task, {"ok": True, "output": "查出 3 个子域：a/x、b/y、c/z，来源是证书透明日志。",
                   "data": {"runtime": "pull"}})
        self.assertTrue(external["passed"], external["verdict"])
        native = reviewer.review(
            task, {"ok": True, "output": "解析完成：目标解析到 1 个地址，见 data.addresses。",
                   "data": {"tool": "recon"}})
        self.assertTrue(native["passed"])
        self.assertTrue(any("addresses" in w for w in native["warnings"]))

    def test_empty_output_still_blocked(self):
        got = reviewer.review({"capability": "agent_task"}, {"ok": True, "output": "   ", "data": {}})
        self.assertFalse(got["passed"])


# ---------------------------------------------------------------- 安全层多目标


class TestSecurityMultiTarget(_Base):
    def test_second_target_out_of_scope_is_caught(self):
        project = {"id": "pj_cap", "targets": ["https://a.example.com"]}
        verdict = security.evaluate(
            {"capability": "vuln_probe", "risk": "active",
             "payload": {"targets": ["https://a.example.com", "https://evil.example.net"]}},
            project,
        )
        self.assertFalse(verdict["allowed"])
        self.assertIn("evil.example.net", verdict["reason"])

    def test_multi_target_project_without_named_target_is_allowed(self):
        project = {"id": "pj_cap", "targets": ["https://a.example.com", "https://b.example.com"]}
        ok = security.evaluate({"capability": "vuln_probe", "risk": "active", "payload": {}}, project)
        self.assertTrue(ok["allowed"], ok["reason"])
        # 但没声明范围就必须拒绝
        bad = security.evaluate({"capability": "vuln_probe", "risk": "active", "payload": {}},
                                {"id": "pj_cap", "targets": []})
        self.assertFalse(bad["allowed"])

    def test_single_target_project_defaults_to_it(self):
        self.assertEqual(
            [t for t in security.targets_of({}, ["https://a.example.com"])],
            ["a.example.com"],
        )


# ---------------------------------------------------------------- 策略摩擦


class TestPolicyFriction(_Base):
    def test_exploit_not_hard_denied(self):
        verdict = policy.check({"capability": "exploit", "risk": "destructive",
                                "payload": {"target": "http://127.0.0.1:8000"}},
                               {"id": "pj_cap", "targets": ["http://127.0.0.1:8000"]})
        self.assertNotIn("黑名单", verdict["reason"])

    def test_port_scan_of_management_ports_allowed(self):
        db.set_setting("security.policy", "")
        verdict = policy.check({"capability": "port_scan", "risk": "active",
                                "payload": {"target": "http://127.0.0.1:8000",
                                            "ports": [22, 23, 3389]}},
                               {"id": "pj_cap", "targets": ["http://127.0.0.1:8000"]})
        self.assertTrue(verdict["allowed"], verdict["reason"])

    def test_direct_management_port_still_gated(self):
        verdict = policy.check({"capability": "http_probe", "risk": "passive",
                                "payload": {"target": "http://127.0.0.1:22"}},
                               {"id": "pj_cap", "targets": ["http://127.0.0.1:22"]})
        self.assertTrue(verdict["need_approval"])


# ---------------------------------------------------------------- 资产抽取


class TestAssetsFromFindings(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_endpoint_extracted_from_finding(self):
        pid = _project(["https://a.example.com"])
        ids = assets.extract_from_result(pid, "vuln_probe", {
            "findings": [{"title": "未授权访问", "severity": "high",
                          "target": "https://a.example.com", "location": "/admin"}],
        })
        self.assertTrue(ids)
        kinds = {a["kind"] for a in assets.list_assets(pid)}
        self.assertIn("endpoint", kinds)


# ---------------------------------------------------------------- 记忆读回


class TestMemoryLoop(_Base):
    def test_capture_experience_auto_approved_and_retrievable(self):
        from backend.master import master

        pid = _project()
        tid = _task(pid, capability="vuln_probe", payload={"target": "http://127.0.0.1:8000"},
                    title="注入验证")
        result = {"ok": True, "output": "确认 /search 存在反射型 XSS，附请求响应。",
                  "data": {"steps": []},
                  "findings": [{"title": "反射型 XSS", "severity": "high", "location": "q",
                                "evidence": {"request": "GET /search?q=<x>"}}]}
        master.capture_experience(pid, {**db.load_task(tid), "agent_id": "a"}, result)
        hits = memory.retrieve("注入验证", project_id=pid, limit=5)
        self.assertTrue(hits, "经验必须能立刻被检索到（否则等于没沉淀）")
        self.assertIn("反射型 XSS", hits[0]["content"])


# ---------------------------------------------------------------- 自动复核任务


class TestAutoVerify(_Base):
    def test_high_suspected_finding_creates_verification_task(self):
        pid = _project()
        tid = _task(pid, capability="agent_task", payload={"target": "http://127.0.0.1:8000"},
                    title="注入验证")
        created = orchestrator._auto_verify_findings(db.load_task(tid), [
            {"title": "疑似 SQLi", "severity": "high", "confidence": "suspected",
             "location": "/login", "detail": "布尔差异", "evidence": []},
        ])
        self.assertEqual(created, 1)
        rows = db.q("SELECT capability, status, meta FROM tasks WHERE project_id=? AND id<>?",
                    (pid, tid))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["capability"], "vuln_probe")
        self.assertEqual(json.loads(rows[0]["meta"])["auto_verify"], 1)

    def test_confirmed_finding_creates_nothing(self):
        pid = _project()
        tid = _task(pid, capability="agent_task", payload={"target": "http://127.0.0.1:8000"})
        created = orchestrator._auto_verify_findings(db.load_task(tid), [
            {"title": "SQLi", "severity": "high", "confidence": "confirmed",
             "evidence": {"request": "GET /?id=1", "response": "error"}},
        ])
        self.assertEqual(created, 0)

    def test_scan_capability_does_not_spawn_verification(self):
        pid = _project()
        tid = _task(pid, capability="path_discover", payload={"target": "http://127.0.0.1:8000"})
        created = orchestrator._auto_verify_findings(db.load_task(tid), [
            {"title": "/admin 可访问", "severity": "high", "confidence": "suspected"},
        ])
        self.assertEqual(created, 0)


# ---------------------------------------------------------------- 原生主动验证工具


class _EchoServer(BaseHTTPRequestHandler):
    """反射型 XSS 的最小靶场：/search?q= 原样回显。"""

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        from urllib.parse import parse_qs, urlparse

        q = parse_qs(urlparse(self.path).query).get("q", [""])[0]
        body = f"<html><body>结果：{q}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: A003 - 静音
        return


class TestNativeVulnProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _EchoServer)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        db.init_db()
        db.reset_all()
        # 测试里不需要限速，否则几十条请求会拖慢整套用例
        db.set_setting("runtime.vuln_probe.interval", "0")
        db.set_setting("runtime.vuln_probe.max_requests", "40")
        runtimes.set_trace_context(project_id="pj_probe", task_id="tk_probe", execution_id="ex_1",
                                   tool="vuln_probe")

    def tearDown(self):
        runtimes.clear_trace_context()

    def test_reflected_xss_detected_with_evidence(self):
        target = f"http://127.0.0.1:{self.port}/search?q=1"
        result = runtimes.tool_vuln_probe({"target": target, "params": ["q"]})
        titles = [f["title"] for f in result["findings"]]
        self.assertTrue(any("XSS" in t for t in titles), titles)
        xss = next(f for f in result["findings"] if "XSS" in f["title"])
        self.assertEqual(xss["severity"], "high")
        self.assertTrue(xss["evidence"])
        blob = json.dumps(xss["evidence"], ensure_ascii=False)
        self.assertIn("request", blob)
        self.assertIn("response", blob)
        self.assertLessEqual(result["data"]["requests"], 40)

    def test_missing_target_raises_tool_error(self):
        with self.assertRaises(runtimes.ToolError):
            runtimes.tool_vuln_probe({})

    def test_native_runtime_wraps_tool_error_as_failure(self):
        rt = runtimes.NativeRuntime()
        got = rt.execute({"capability": "vuln_probe", "title": "x", "payload": {}, "id": "t"},
                         {"id": "a", "name": "n"}, {"upstream": []})
        self.assertFalse(got["ok"])
        self.assertIn("目标", got["output"])


class TestRuntimeOrchestration(_Base):
    """运行时编排必须真的可达：普通执行者要能看到 create_child，lead 要真的等回传。"""

    def test_plain_executor_sees_orchestration_api(self):
        pid = _project()
        me = workers.register("主执行", ["agent_task"], "cli://a", 2, "", accept="read,write,exec")
        workers.register("同伴", ["agent_task"], "cli://b", 2, "", accept="read,write,exec")
        tid = _task(pid, capability="agent_task", payload={"target": "http://127.0.0.1:8000"})
        db.x("UPDATE tasks SET agent_id=? WHERE id=?", (me["id"], tid))
        ctx = orchestrator._context(db.load_task(tid))
        orch = ctx.get("orchestration") or {}
        self.assertEqual(orch.get("role"), "executor")
        self.assertIn("create_child", orch.get("api") or {})
        self.assertTrue(orch.get("roster"))

    def test_lead_waits_when_children_created_during_run(self):
        pid = _project()
        ag = workers.register("执行", ["agent_task"], "cli://a", 2, "", accept="read,write,exec")
        lead = _task(pid, capability="agent_task", status="Running",
                     payload={"target": "http://127.0.0.1:8000"}, title="lead")
        db.x("UPDATE tasks SET agent_id=? WHERE id=?", (ag["id"], lead))
        ex = db.new_id("ex")
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (ex, lead, pid, ag["id"], 1, "Running", db.now(), 0, "", "", "{}"))
        db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", (ex, lead))
        # 执行期间派生的分支（此刻还没跑完）
        child = _task(pid, capability="agent_task", status="Ready", title="分支")
        db.x("UPDATE tasks SET parent_task=?, meta=? WHERE id=?",
             (lead, json.dumps({"parent_task": lead}), child))
        db.x("UPDATE tasks SET meta=? WHERE id=?",
             (json.dumps({"children": [child], "is_lead": True}), lead))

        got = orchestrator._settle(
            db.load_task(lead), {"id": ag["id"], "name": "执行"}, ex,
            {"ok": True, "output": "第一轮取证完成，等分支回来再汇总。", "data": {}, "findings": []},
        )
        self.assertEqual(got.get("status"), "Blocked", got)
        row = db.q1("SELECT status FROM tasks WHERE id=?", (lead,))
        self.assertEqual(row["status"], "Blocked")


class TestSettleFindings(_Base):
    """落定路径的闭环：回报里的 findings 必须进 output_data，且报告能读到。"""

    def _running_task(self, pid, capability="agent_task", payload=None):
        tid = _task(pid, capability=capability, status="Running", payload=payload or
                    {"target": "http://127.0.0.1:8000"}, title="注入验证")
        ex = db.new_id("ex")
        db.x("INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
             "latency_ms,output,error,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (ex, tid, pid, "ag_x", 1, "Running", db.now(), 0, "", "", "{}"))
        db.x("UPDATE tasks SET current_execution_id=?, agent_id=? WHERE id=?", (ex, "ag_x", tid))
        return tid, ex

    def test_findings_persisted_and_visible_in_report(self):
        pid = _project()
        tid, ex = self._running_task(pid)
        payload = {"findings": [{
            "title": "反射型 XSS", "severity": "high", "confidence": "confirmed",
            "target": "http://127.0.0.1:8000", "location": "/search?q=",
            "detail": "q 参数原样回显", "evidence": {"request": "GET /search?q=<x>",
                                                     "response": "<x>"},
        }]}
        result = {
            "ok": True,
            "output": "确认 /search 存在反射型 XSS。\n\n```json\n" + json.dumps(payload) + "\n```",
            "data": {"steps": []},
            "findings": payload["findings"],
        }
        got = orchestrator._settle(db.load_task(tid), {"id": "ag_x", "name": "终端"}, ex, result)
        self.assertTrue(got.get("ok"), got)
        row = db.q1("SELECT output_data FROM tasks WHERE id=?", (tid,))
        stored = json.loads(row["output_data"])["findings"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["severity"], "high")
        self.assertFalse(stored[0].get("unverified"), "带证据的高危不该被标待核实")

        found = reporter.collect_findings(pid)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["title"], "反射型 XSS")

    def test_settle_ingests_artifact_pointer(self):
        """只回了文件路径也能落定：平台把仓库内的文件读回产出。"""
        from backend import config

        pid = _project()
        tid, ex = self._running_task(pid)
        rel = f"reports/_art_test_{db.new_id('x')}.md"
        path = config.ROOT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# 侦察结论\n发现 /phpinfo.php 未鉴权，内网 IP 192.168.3.16", encoding="utf-8")
        try:
            got = orchestrator._settle(
                db.load_task(tid), {"id": "ag_x", "name": "终端"}, ex,
                {"ok": True, "output": f"Successfully wrote to {rel}", "data": {}},
            )
            self.assertTrue(got.get("ok"), got)
            row = db.q1("SELECT output FROM tasks WHERE id=?", (tid,))
            self.assertIn("phpinfo", row["output"])
        finally:
            path.unlink(missing_ok=True)

    def test_high_without_evidence_is_flagged_and_queues_verification(self):
        pid = _project()
        tid, ex = self._running_task(pid)
        result = {
            "ok": True,
            "output": "疑似 SQL 注入，登录框布尔差异。",
            "data": {"steps": []},
            "findings": [{"title": "疑似 SQL 注入", "severity": "high",
                          "confidence": "suspected", "location": "/login"}],
        }
        orchestrator._settle(db.load_task(tid), {"id": "ag_x", "name": "终端"}, ex, result)
        stored = json.loads(db.q1("SELECT output_data FROM tasks WHERE id=?",
                                  (tid,))["output_data"])["findings"]
        self.assertTrue(stored[0].get("unverified"))
        made = db.q("SELECT capability, meta FROM tasks WHERE project_id=? AND id<>?",
                    (pid, tid))
        self.assertEqual(len(made), 1, made)
        self.assertEqual(made[0]["capability"], "vuln_probe")


# ---------------------------------------------------------------- 不设人工限制


class TestNoArtificialLimits(_Base):
    """2026-11-09：平台不再用「保守默认值」限制 Agent 的正常作业。"""

    def test_bridge_ingests_artifact_file(self):
        root = Path(tempfile.mkdtemp(prefix="rabbit_art_"))
        target = root / "reports" / "recon.md"
        target.parent.mkdir(parents=True)
        target.write_text("# 侦察结论\n发现 /phpinfo.php 未鉴权", encoding="utf-8")
        body, used = ba.ingest_artifacts("Successfully wrote to reports/recon.md", root)
        self.assertIn("发现 /phpinfo.php 未鉴权", body)
        self.assertEqual(used[0]["path"], "reports/recon.md")

    def test_backend_ingests_artifact_file(self):
        from backend import artifacts

        root = Path(tempfile.mkdtemp(prefix="rabbit_art2_"))
        (root / "out").mkdir()
        (root / "out" / "a.json").write_text('{"ok": true}', encoding="utf-8")
        body, used = artifacts.ingest("报告已写入 out/a.json", root)
        self.assertIn('{"ok": true}', body)
        self.assertTrue(used)

    def test_artifact_reading_stays_inside_root(self):
        from backend import artifacts

        root = Path(tempfile.mkdtemp(prefix="rabbit_art3_"))
        outside = root.parent / "rabbit_outside_secret.md"
        outside.write_text("SECRET", encoding="utf-8")
        try:
            body, used = artifacts.ingest(f"见 {outside.as_posix()}", root)
            self.assertNotIn("SECRET", body)
            self.assertEqual(used, [])
        finally:
            outside.unlink(missing_ok=True)

    def test_port_scan_allows_more_than_1024_ports(self):
        original_probe, original_banner = runtimes._tcp_probe, runtimes._banner
        runtimes._tcp_probe = lambda host, port, timeout=0.6: False  # type: ignore[assignment]
        runtimes._banner = lambda host, port, timeout=1.0: ""       # type: ignore[assignment]
        try:
            got = runtimes.tool_port_scan({"target": "127.0.0.1", "ports": "1-2000"})
        finally:
            runtimes._tcp_probe, runtimes._banner = original_probe, original_banner
        self.assertEqual(got["data"]["scanned"], 2000)

    def test_path_discover_allows_large_dictionary(self):
        original = runtimes._fetch

        def fake_fetch(url, timeout=8.0, method="GET", body="", headers=None):
            return {"status": 404, "headers": {}, "body": "", "url": url, "latency_ms": 1}

        runtimes._fetch = fake_fetch  # type: ignore[assignment]
        try:
            paths = [f"/p{i}" for i in range(300)]
            got = runtimes.tool_path_discover({"target": "http://127.0.0.1:1", "paths": paths})
        finally:
            runtimes._fetch = original
        self.assertEqual(got["data"]["scanned"], 300)

    def test_vuln_probe_budget_defaults_are_generous(self):
        interval, cap = runtimes._probe_settings()
        self.assertLessEqual(interval, 0.1)
        self.assertGreaterEqual(cap, 2000)

    def test_policy_rate_zero_means_unlimited(self):
        policy.limiter.reset()
        task = {"capability": "port_scan", "risk": "active",
                "payload": {"target": "http://127.0.0.1:8000"}}
        project = {"id": "pj_unlimited", "targets": ["http://127.0.0.1:8000"]}
        for _ in range(300):
            self.assertTrue(policy.check(task, project)["allowed"])
        policy.limiter.reset()

    def test_planner_accepts_up_to_64_steps(self):
        from backend.master import planner as planner_mod

        steps = [{"key": f"k{i}", "title": f"T{i}", "capability": "agent_task"}
                 for i in range(64)]
        got = planner_mod._validate({"steps": steps})
        self.assertIsNotNone(got)
        self.assertEqual(len(got["steps"]), 64)


if __name__ == "__main__":
    unittest.main()
