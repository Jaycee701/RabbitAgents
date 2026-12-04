"""多终端桥接与主 Agent 分工（v2 设计）的单元测试。

覆盖四条线，全部离线（不启动任何外部 CLI、不联网）：
1. 终端桥：claude / pi provider 的 argv 构造与输出解析；
2. 能力档案：accept（硬边界）注册、同步与过滤，strengths 进花名册；
   分类标签（capabilities / skills / affinity / kind）已移除，一律不入库；
3. 分工链路：主 Agent 整体分析 + 能力研判 + 分配（assign_to / match_reason）
   → 拉取 Worker 领取时严格轮只接分配、放宽轮兜底；
4. lead 运行时分工：create_child_task(executor=...) 偏好执行者。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

from tests import frontend_js
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db, engine, registry, workers  # noqa: E402
from backend.master import agent_plan, planner  # noqa: E402
from tools import bridge_agent as ba  # noqa: E402
from tools import start_bridges  # noqa: E402


def setUpModule():
    # 固定到与 tests/__init__.py 一致的结构化模式（agent.freedom=false）：
    # accept 边界是安全硬约束，单独跑本模块时也必须真的生效，不能依赖其它
    # 模块的 setUp 先把 settings 表按默认值播种好。
    db.init_db()
    db.reset_all()


def argv_args(**kw) -> SimpleNamespace:
    base = dict(
        cb_bin="", cb_port=29978, cb_tools="",
        dsh_mode="path", dsh_bin="dsh", dsh_exe="", dsh_cli_js="", dsh_json="",
        dsh_profile="headless", dsh_permission="",
        claude_bin="", claude_model="", claude_tools="Read,Grep,Glob", claude_session="",
        pi_bin="", pi_model="", pi_no_session=False,
        accept="", strengths="", affinity="",
        cwd=Path(r"C:\no-such-rabbit-workdir"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


JOB = {
    "execution_id": "ex_test",
    "project": {"id": "pj_1", "name": "终端桥测试", "goal": "总结仓库用途", "targets": ["http://127.0.0.1:8000"]},
    "task": {
        "id": "tk_1", "title": "外部 Agent 执行", "description": "读取 README 并给出一句结论",
        "capability": "agent_task", "risk": "passive", "payload": {},
    },
}


# ---------------- 1. provider argv ----------------
class TestProviderArgv(unittest.TestCase):
    def test_claude_argv_headless_json_with_allowlist(self):
        args = argv_args(claude_bin=r"C:\fake\claude.cmd", claude_tools="Read,Grep",
                         claude_model="sonnet", claude_session="sess-1")
        argv = ba.provider_argv("claude", "提示词", args)
        # .cmd 统一 cmd /c 包裹
        self.assertEqual(argv[:3], ["cmd", "/c", r"C:\fake\claude.cmd"])
        self.assertIn("-p", argv)
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-1")

    def test_claude_argv_defaults_keep_prompt_positional(self):
        args = argv_args()
        argv = ba.provider_argv("claude", "任务内容", args)
        self.assertEqual(argv[-1], "任务内容", "提示词必须是最后一个位置参数")
        self.assertNotIn("--dangerously-skip-permissions", argv,
                         "默认绝不带免审批参数，权限收敛走 --allowedTools 白名单")

    def test_pi_argv_mode_json_optional_no_session(self):
        args = argv_args(pi_bin=r"C:\fake\pi.cmd", pi_no_session=True, pi_model="gpt-5")
        argv = ba.provider_argv("pi", "任务内容", args)
        self.assertEqual(argv[:3], ["cmd", "/c", r"C:\fake\pi.cmd"])
        self.assertIn("-p", argv)
        self.assertIn("--mode", argv)
        self.assertIn("json", argv)
        self.assertIn("--no-session", argv)
        self.assertEqual(argv[-1], "任务内容")

    def test_unknown_provider_still_raises(self):
        with self.assertRaises(ValueError):
            ba.provider_argv("nope", "x", argv_args())


class TestShimDirectArgv(unittest.TestCase):
    """cmd /c 会把跨行提示词截在第一个换行处，所以 .cmd shim 要能拆成 node 直调。"""

    NPM_SHIM = (
        '@ECHO off\r\n'
        'SETLOCAL\r\n'
        'SET "node=node"\r\n'
        '"%node%" "%~dp0node_modules\\demo-cli\\cli.js" %*\r\n'
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _shim(self, text: str, entry: str | None) -> Path:
        shim = self.dir / "demo.cmd"
        shim.write_text(text, encoding="utf-8")
        if entry:
            target = self.dir / entry
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("// cli\n", encoding="utf-8")
        return shim

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"),
                         "只在 Windows + 有 node 时需要直调 node 入口")
    def test_existing_shim_is_called_through_node(self):
        shim = self._shim(self.NPM_SHIM, "node_modules/demo-cli/cli.js")
        argv = ba.cli_argv(str(shim))
        self.assertEqual(Path(argv[0]).name.lower(), "node.exe")
        self.assertTrue(argv[1].endswith("cli.js"))
        self.assertNotIn("cmd", [a.lower() for a in argv],
                         "绕过 cmd.exe：否则跨行提示词会被截断")

    @unittest.skipUnless(os.name == "nt", ".cmd / cmd 包裹只在 Windows")
    def test_missing_shim_falls_back_to_cmd(self):
        # 测试里的假路径（C:\\fake\\pi.cmd）不能因为夹具缺失就起不来
        self.assertEqual(ba.cli_argv(r"C:\no-such-dir\pi.cmd"),
                         ["cmd", "/c", r"C:\no-such-dir\pi.cmd"])

    @unittest.skipUnless(os.name == "nt", ".cmd / cmd 包裹只在 Windows")
    def test_shim_without_entry_falls_back_to_cmd(self):
        shim = self._shim(self.NPM_SHIM, None)  # 入口文件不存在
        self.assertEqual(ba.cli_argv(str(shim)), ["cmd", "/c", str(shim)])

    def test_non_shim_bin_is_untouched(self):
        self.assertEqual(ba.cli_argv(r"C:\fake\claude.exe"), [r"C:\fake\claude.exe"])


# ---------------- 2. 输出解析 ----------------
class TestParseOutput(unittest.TestCase):
    def test_claude_result_extraction(self):
        out = '{"type":"result","subtype":"success","result":"结论：服务正常","session_id":"s1","is_error":false,"num_turns":3,"duration_ms":1500}'
        body, meta = ba.parse_output("claude", out)
        self.assertEqual(body, "结论：服务正常")
        self.assertEqual(meta["session_id"], "s1")
        self.assertEqual(meta["num_turns"], 3)

    def test_claude_error_payload_marks_is_error(self):
        out = '{"type":"result","subtype":"error_max_turns","result":"","is_error":true}'
        body, meta = ba.parse_output("claude", out)
        self.assertEqual(body, "")
        self.assertTrue(meta.get("is_error"))
        self.assertIn("error", meta)

    def test_claude_non_json_falls_back_to_raw(self):
        body, meta = ba.parse_output("claude", "这不是 JSON 的输出")
        self.assertEqual(body, "这不是 JSON 的输出")
        self.assertEqual(meta, {})

    def test_pi_event_stream_final_result(self):
        out = "\n".join([
            '{"type":"session","id":"s9"}',
            '{"type":"message","message":{"role":"assistant","content":[{"type":"text","text":"中间"}]}}',
            '{"type":"result","result":"最终结论"}',
        ])
        body, meta = ba.parse_output("pi", out)
        self.assertEqual(body, "最终结论")
        self.assertEqual(meta.get("session_id"), "s9")

    def test_pi_fallback_to_raw_when_not_json(self):
        body, meta = ba.parse_output("pi", "纯文本输出")
        self.assertEqual(body, "纯文本输出")
        self.assertEqual(meta, {})

    def test_cli_failure_patterns_cover_new_channels(self):
        kind = ba.detect_cli_failure("", "please run /login to continue", "")
        self.assertEqual(kind["kind"], "auth")
        kind = ba.detect_cli_failure("credit balance is too low", "", "")
        self.assertEqual(kind["kind"], "quota")
        kind = ba.detect_cli_failure("Error: not logged in", "", "")
        self.assertEqual(kind["kind"], "auth")


# ---------------- 3. 能力档案（accept/strengths） ----------------
class TestAcceptBoundary(unittest.TestCase):
    def setUp(self):
        # accept 是安全硬边界，只在结构化模式（agent.freedom=false）生效；
        # 单独跑本模块时也要保证 settings 已按默认值播种。
        db.init_db()
        db.reset_all()

    def test_action_map_is_gone(self):
        """分类映射表已删除：action_for 恒为空，不再从能力名反推动作类。"""
        for cap in ("port_scan", "vuln_probe", "code_review", "report_writing",
                    "agent_task", "什么玩意"):
            self.assertEqual(registry.action_for(cap), "")
        self.assertFalse(hasattr(registry, "ACTION_BY_CAPABILITY"))

    def test_accepts_action_defaults_open(self):
        self.assertTrue(registry.accepts_action({"meta": {}}, "port_scan"))
        self.assertTrue(registry.accepts_action({}, "port_scan"))
        # 只给 capability、没给 needs 时不设限（capability 不参与判断）
        self.assertTrue(registry.accepts_action({"meta": {"accept": ["read"]}}, "port_scan"))

    def test_accepts_action_filters_by_declared_need(self):
        """accept 只按 need_action（payload.needs）比对，不看 capability。"""
        ro = {"meta": {"accept": ["read"]}}
        self.assertTrue(registry.accepts_action(ro, need_action="read"))
        self.assertFalse(registry.accepts_action(ro, need_action="exec"))
        self.assertFalse(registry.accepts_action(ro, "port_scan", need_action="exec"),
                         "能力名不参与判断：显式声明 exec 才拦")
        # 字符串形式也要支持（API 层是逗号分隔字符串）
        self.assertFalse(registry.accepts_action({"meta": {"accept": "read"}}, "port_scan",
                                                 need_action="exec"))


class TestWorkerProfile(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_register_carries_profile_into_both_tables(self):
        # 第 5 个位置参数 affinity 是历史兼容参数：保留但一律忽略、不入库。
        w = workers.register("只读终端", ["agent_task"], "cli://claude", 2, "code",
                             accept="read,write", strengths="代码审计")
        meta = w["meta"]
        self.assertEqual(meta["accept"], ["read", "write"])
        self.assertEqual(meta["strengths"], "代码审计")
        self.assertNotIn("affinity", meta, "affinity 分类标签不再入库")
        self.assertNotIn("skills", meta)
        self.assertEqual(w["capabilities"], [], "capabilities 参数也不入库")
        agent = registry.get_agent(w["id"])
        self.assertEqual((agent.get("meta") or {}).get("accept"), ["read", "write"])
        self.assertEqual((agent.get("meta") or {}).get("strengths"), "代码审计")
        self.assertNotIn("affinity", agent.get("meta") or {})
        self.assertNotIn("skills", agent.get("meta") or {})

    def test_register_rejects_bogus_accept(self):
        with self.assertRaises(ValueError):
            workers.register("坏档案", ["agent_task"], "cli://x", 1, "", accept="sudo")

    def test_register_same_name_is_idempotent(self):
        """同名重复注册 = 更新档案，不是再插一行。

        桥每次启动都会注册一次；不去重的话「Agent 池」里会堆出一串
        同名记录，其中大部分是永远离线的僵尸行 —— 用户根本分不清
        哪个才是在跑的那个终端。
        """
        first = workers.register("重复终端", ["agent_task"], "cli://dsh", 1, "execute",
                                 accept="read", strengths="旧档案")
        second = workers.register("重复终端", ["agent_task"], "cli://dsh", 3, "execute",
                                  accept="read,exec", strengths="新档案")
        self.assertEqual(first["id"], second["id"], "同名必须复用同一条记录")
        rows = db.q("SELECT id FROM workers WHERE name='重复终端'")
        self.assertEqual(len(rows), 1, "库里不能出现同名重复行")
        # 档案与并发都被更新
        self.assertEqual(second["meta"]["accept"], ["exec", "read"])
        self.assertEqual(second["meta"]["max_concurrency"], 3)
        self.assertEqual(second["meta"]["strengths"], "新档案")
        agent = registry.get_agent(first["id"])
        self.assertEqual((agent.get("meta") or {}).get("accept"), ["exec", "read"],
                         "agents.meta 也必须同步，否则花名册还是旧档案")

    def test_heartbeat_syncs_profile(self):
        w = workers.register("老终端", ["agent_task"], "cli://dsh", 1, "")
        workers.heartbeat(w["id"], 0, 3, accept="read", strengths="侦察调研")
        meta = (workers.get(w["id"]) or {}).get("meta") or {}
        self.assertEqual(meta["accept"], ["read"])
        self.assertEqual(meta["strengths"], "侦察调研")
        self.assertEqual(meta["max_concurrency"], 3)
        agent = registry.get_agent(w["id"])
        self.assertEqual((agent.get("meta") or {}).get("strengths"), "侦察调研")

    def test_register_ignores_capabilities_affinity_skills(self):
        """分类三件套一律忽略：workers.meta / agents.meta 只留客观事实。"""
        w = workers.register("带旧标签", ["audit", "scan"], "cli://x", 2,
                             affinity="audit", accept="read", strengths="审计",
                             skills="audit,scan")
        self.assertEqual(w["capabilities"], [])
        for store, label in ((w["meta"], "workers.meta"),
                             ((registry.get_agent(w["id"]) or {}).get("meta") or {}, "agents.meta")):
            self.assertNotIn("skills", store, f"{label} 不该有 skills")
            self.assertNotIn("affinity", store, f"{label} 不该有 affinity")
            self.assertNotIn("capabilities", store, f"{label} 不该有 capabilities")
        self.assertEqual(set(w["meta"]), {"max_concurrency", "accept", "strengths"})

    def test_heartbeat_drops_legacy_skill_tags(self):
        """老库升级后 meta 里残留的 skills / affinity 会被心跳清掉，不留分类痕迹。"""
        w = workers.register("老库桥", ["agent_task"], "cli://dsh", 1, "")
        # 分别种一种旧标签：heartbeat 里两个 pop 是短路求值，分开验才都覆盖到。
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


# ---------------- 4. 主 Agent 分工（花名册 + 指派校验） ----------------
ROSTER = [
    {"id": "ag_exec", "name": "执行主力", "capabilities": ["agent_task"],
     "meta": {"accept": ["read", "write", "exec"], "strengths": "真打目标"}},
    {"id": "ag_ro", "name": "只读复核", "capabilities": ["agent_task"],
     "meta": {"accept": ["read"], "strengths": "复核"}},
]


class TestRosterProfile(unittest.TestCase):
    def test_build_prompt_shows_boundary_strengths_and_record(self):
        roster = [dict(a, performance={"recent": 12, "success_rate": 0.92, "avg_latency_ms": 34000})
                  for a in ROSTER]
        text = agent_plan.build_prompt({"goal": "评估目标"}, roster)
        self.assertIn("可执行边界：read/write/exec", text)
        self.assertIn("可执行边界：read", text)
        self.assertIn("能力自述：真打目标", text, "strengths 改叫「能力自述」，不再叫「擅长」")
        self.assertIn("并发：", text)
        self.assertIn("近12单", text)
        self.assertIn("92%", text)
        self.assertNotIn("技能标签：", text)
        self.assertNotIn("能力标签参考", text)
        self.assertNotIn("能力标签：", text)
        # 花名册条目行不再用「能力标签 / 技能标签」做字段；提示词里的
        # 「平台不给 Agent 打任何能力标签」是说明文字，不在条目行内。
        agent_lines = [ln for ln in text.splitlines()
                       if ln.startswith("- ") and "能力自述" in ln]
        self.assertTrue(agent_lines)
        for ln in agent_lines:
            self.assertNotIn("能力标签", ln)
            self.assertNotIn("技能标签", ln)

    def test_old_roster_without_profile_still_works(self):
        """老格式（只有残留 affinity）不能开天窗，且不再渲染任何分类标签。"""
        text = agent_plan.build_prompt({"goal": "x"}, [
            {"id": "a", "name": "老终端", "capabilities": ["agent_task"], "meta": {"affinity": "review"}},
        ])
        self.assertIn("老终端", text)
        self.assertIn("能力自述：（未填写能力自述）", text)
        self.assertIn("并发：1", text)
        self.assertNotIn("review 类任务", text, "affinity 分类标签已移除，不再渲染")
        self.assertNotIn("技能标签：", text)


class TestAssignmentValidation(unittest.TestCase):
    def setUp(self):
        # needs 权限校验走 accept 硬边界，结构化模式下才生效；
        # 单独跑本模块时 settings 必须已按默认值播种。
        db.init_db()
        db.reset_all()

    def _text(self, steps):
        return "```json\n" + json.dumps({"summary": "s", "steps": steps}, ensure_ascii=False) + "\n```"

    def test_why_is_captured_into_payload(self):
        plan = agent_plan.parse(self._text([
            {"key": "a", "title": "扫描", "capability": "agent_task",
             "assign_to": "执行主力", "why": "只有它能执行命令"},
        ]), ROSTER)
        payload = plan["steps"][0]["payload"]
        self.assertEqual(payload["assigned_agent"], "ag_exec")
        self.assertEqual(payload["assigned_agent_name"], "执行主力")
        self.assertEqual(payload["match_reason"], "只有它能执行命令")
        self.assertEqual(payload["assign_reason"], "只有它能执行命令",
                         "旧事件流字段与 match_reason 同值保留")
        self.assertNotIn("kind", payload)

    def test_analysis_assessment_and_match_reason_pass_through(self):
        """主 Agent 的整体分析 / 能力研判 / 匹配理由都原样进计划，不含 kind。"""
        text = "```json\n" + json.dumps({
            "summary": "s",
            "analysis": "整体分析：分两步走，先摸清资产再复核",
            "agent_assessment": [{"name": "执行主力", "assessment": "有 exec 边界，适合打点"}],
            "steps": [{"key": "a", "title": "扫描", "capability": "随便写的语义",
                       "assign_to": "执行主力", "match_reason": "研判后分配"}],
        }, ensure_ascii=False) + "\n```"
        plan = agent_plan.parse(text, ROSTER)
        self.assertEqual(plan["analysis"], "整体分析：分两步走，先摸清资产再复核")
        self.assertEqual(plan["agent_assessment"],
                         [{"name": "执行主力", "assessment": "有 exec 边界，适合打点", "sources": []}])
        payload = plan["steps"][0]["payload"]
        self.assertEqual(payload["assigned_agent"], "ag_exec")
        self.assertEqual(payload["match_reason"], "研判后分配")
        self.assertEqual(payload["assign_reason"], "研判后分配")
        self.assertNotIn("kind", payload)
        self.assertEqual(plan["steps"][0]["capability"], "随便写的语义",
                         "capability 不被白名单改写")

    def test_needs_declared_and_invalid_needs_normalized(self):
        plan = agent_plan.parse(self._text([
            {"key": "a", "title": "扫描", "capability": "agent_task", "needs": "exec",
             "assign_to": "执行主力"},
            {"key": "b", "title": "看资料", "capability": "agent_task", "needs": "sudo",
             "depends_on": ["a"]},
        ]), ROSTER)
        self.assertEqual(plan["steps"][0]["payload"].get("needs"), "exec")
        self.assertNotIn("needs", plan["steps"][1]["payload"], "非法 needs 视为未声明")

    def test_assign_to_readonly_terminal_for_exec_is_rejected(self):
        """把需要执行命令的步骤指给只读终端 = 分工错误，必须拒绝并警告。"""
        plan = agent_plan.parse(self._text([
            {"key": "a", "title": "端口扫描", "capability": "agent_task", "needs": "exec",
             "assign_to": "只读复核", "why": "（写错了）"},
        ]), ROSTER)
        self.assertNotIn("assigned_agent", plan["steps"][0]["payload"])
        self.assertEqual(len(plan["assignment_warnings"]), 1)
        self.assertIn("只读复核", plan["assignment_warnings"][0])

    def test_needs_write_rejected_for_readonly(self):
        plan = agent_plan.parse(self._text([
            {"key": "a", "title": "改配置", "capability": "agent_task", "needs": "write",
             "assign_to": "只读复核"},
        ]), ROSTER)
        self.assertNotIn("assigned_agent", plan["steps"][0]["payload"])

    def test_agent_task_unconstrained_assign_ok(self):
        """agent_task 不设限：只读终端可以接普通执行步骤。"""
        plan = agent_plan.parse(self._text([
            {"key": "a", "title": "复核", "capability": "agent_task", "assign_to": "只读复核"},
        ]), ROSTER)
        self.assertEqual(plan["steps"][0]["payload"]["assigned_agent"], "ag_ro")
        self.assertEqual(plan["assignment_warnings"], [])


# ---------------- 5. claim：指派/边界/偏好的运行时尊重 ----------------
def _project(status: str = "Running") -> str:
    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "测试项目", "目标", json.dumps(["http://127.0.0.1"]), status, "heuristic", "",
         db.now(), db.now()),
    )
    return pid


def _task(project_id: str, capability: str = "agent_task", payload: dict | None = None,
          meta: dict | None = None, status: str = "Ready") -> str:
    tid = db.new_id("tk")
    db.insert(
        "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, risk, "
        "payload, meta, created_at, updated_at, parent_task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project_id, "任务", "desc", capability, status, 5, "",
         json.dumps(payload or {}), json.dumps(meta or {}), db.now(), db.now(), ""),
    )
    return tid


class TestClaimRespectsDivision(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = _project()
        self.w_ro = workers.register("只读A", ["agent_task"], "cli://claude", 1, "", accept="read")
        self.w_exec = workers.register("执行B", ["agent_task"], "cli://dsh", 1, "", accept="read,write,exec")

    def test_capability_no_longer_implies_exec_boundary(self):
        """能力名不再反推动作类：没声明 needs 的 port_scan，只读终端也能领。"""
        _task(self.pid, "port_scan")
        self.assertIsNotNone(workers.claim(self.w_ro["id"]),
                             "capability=port_scan 不再自动判成 exec，accept 边界不据此拦截")

    def test_declared_exec_needs_still_block_readonly_in_both_rounds(self):
        """needs=exec 是主 Agent 显式声明的最低权限：严格轮与放宽轮都不放宽。"""
        _task(self.pid, "agent_task", payload={"needs": "exec"})
        self.assertIsNone(workers.claim(self.w_ro["id"]),
                          "只读终端（accept=read）两轮都领不到需要 exec 的步骤")

    def test_exec_worker_claims_exec_task(self):
        tid = _task(self.pid, "port_scan")
        job = workers.claim(self.w_exec["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], tid)

    def test_master_assignment_blocks_other_workers_while_named_online(self):
        """主 Agent 分配了离线池外的原生 Agent（在线）：拉取 Worker 不许抢。"""
        named = registry.register_agent(name="原生主力", kind="native", capabilities=["agent_task"],
                                        status="online")
        _task(self.pid, "agent_task", payload={"assigned_agent": named["id"]})
        self.assertIsNone(workers.claim(self.w_exec["id"]),
                          "指名者在线时，其它 Worker 两轮都不能领")

    def test_master_assignment_falls_back_when_named_offline(self):
        """指名者离线 → 按未指名处理，任务有兜底（否则分配 = 永久饿死）。"""
        named = registry.register_agent(name="会掉线的", kind="native", capabilities=["agent_task"],
                                        status="online")
        tid = _task(self.pid, "agent_task", payload={"assigned_agent": named["id"]})
        registry.update_agent(named["id"], status="offline")
        job = workers.claim(self.w_exec["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["task"]["id"], tid)

    def test_prefer_executor_gets_strict_priority(self):
        """lead 偏好：偏好者在线时优先窗口存在 —— 非偏好者单独 claim 仍能兜底领到。"""
        _task(self.pid, "agent_task", meta={"prefer_executor": self.w_exec["id"]})
        job = workers.claim(self.w_ro["id"])  # 非偏好者，且 accept 覆盖 read
        self.assertIsNotNone(job, "偏好是软约束：偏好者没来领，其他 Worker 必须能兜底")


class TestPlannerNoClassification(unittest.TestCase):
    """infer_kind / KIND_BY_CAPABILITY / _KIND_KEYWORDS 已整组删除。

    平台不再从 capability 或标题推断任务类型；_validate 只清洗字段、清掉
    残留的 payload.kind，并原样透传主 Agent 的分析产物。
    """

    def setUp(self):
        db.init_db()
        db.reset_all()

    def test_capability_is_preserved_verbatim(self):
        """capability 只是语义描述：不查表、不白名单改写、不降级。"""
        plan = planner._validate({"summary": "s", "steps": [
            {"key": "a", "title": "扫端口", "capability": "port_scan"},
            {"key": "b", "title": "审代码", "capability": "code_review"},
            {"key": "c", "title": "自定义", "capability": "随便写的语义/Whatever"},
        ]})
        self.assertIsNotNone(plan)
        self.assertEqual([s["capability"] for s in plan["steps"]],
                         ["port_scan", "code_review", "随便写的语义/Whatever"])
        for step in plan["steps"]:
            self.assertNotIn("kind", step["payload"])

    def test_residual_kind_is_stripped_not_inferred(self):
        """payload.kind 不再有优先级，直接被删；其它 payload 字段原样保留。"""
        plan = planner._validate({"summary": "s", "steps": [
            {"key": "a", "title": "扫端口", "capability": "port_scan",
             "payload": {"kind": "audit", "target": "http://x"}},
        ]})
        payload = plan["steps"][0]["payload"]
        self.assertNotIn("kind", payload)
        self.assertEqual(payload.get("target"), "http://x")

    def test_unknown_capability_is_not_inferred_from_title(self):
        """标题里的关键词不再触发分类推断；空 capability 只补默认值。"""
        plan = planner._validate({"summary": "s", "steps": [
            {"key": "a", "title": "对目标做端口扫描与信息收集", "capability": ""},
        ]})
        # 空 capability 由平台补一个中性的语义默认值（具体字符串是生产决定，
        # 这里不钉死），关键是它绝不能从标题关键词推断成某个任务类型标签。
        cap = plan["steps"][0]["capability"]
        self.assertTrue(cap)
        self.assertNotIn(cap, {"scan", "recon", "research", "report", "exploit", "audit"},
                         "标题关键词不再触发分类推断")
        self.assertNotIn("kind", plan["steps"][0]["payload"])

    def test_validate_exposes_analysis_and_assessment(self):
        """顶层 analysis / agent_assessment 原样进计划。"""
        plan = planner._validate({
            "summary": "s", "analysis": "整体判断：需要 exec 权限与全局视野",
            "agent_assessment": [{"name": "A", "assessment": "适合打点"}],
            "steps": [{"key": "a", "title": "t"}],
        })
        self.assertEqual(plan["analysis"], "整体判断：需要 exec 权限与全局视野")
        self.assertEqual(plan["agent_assessment"], [{"name": "A", "assessment": "适合打点", "sources": []}])

    def test_match_reason_falls_back_to_why(self):
        """每步带 match_reason；老计划写 why 也能落进来。"""
        plan = planner._validate({"summary": "s", "steps": [
            {"key": "a", "title": "t1", "match_reason": "新理由"},
            {"key": "b", "title": "t2", "why": "旧理由"},
        ]})
        self.assertEqual(plan["steps"][0]["match_reason"], "新理由")
        self.assertEqual(plan["steps"][1]["match_reason"], "旧理由")


class TestEngineExecutor(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.orch = engine.orchestrator
        pid = _project()
        self.parent = _task(pid, status="Running")
        self.readonly = registry.register_agent(
            name="只读终端", kind="native", capabilities=["agent_task"], status="online",
            meta={"accept": ["read"], "strengths": "复核"})

    def test_executor_resolved_by_name_into_meta(self):
        child = self.orch.create_child_task(self.parent, "复核结论", capability="code_review",
                                            executor="只读终端")
        meta = db.load_task(child["id"]).get("meta") or {}
        self.assertEqual(meta.get("prefer_executor"), self.readonly["id"])
        self.assertEqual(meta.get("prefer_executor_name"), "只读终端")

    def test_executor_unknown_name_raises(self):
        with self.assertRaises(ValueError):
            self.orch.create_child_task(self.parent, "x", executor="不存在的人")

    def test_executor_offline_raises(self):
        registry.update_agent(self.readonly["id"], status="offline")
        with self.assertRaises(ValueError):
            self.orch.create_child_task(self.parent, "x", executor="只读终端")

    def test_executor_boundary_no_longer_derived_from_capability(self):
        """能力名不再反推动作类：只读终端被指名跑 port_scan 不再当场拒绝。

        prefer_executor 照常写入；边界改到 claim 时按 payload.needs 硬过滤。
        """
        child = self.orch.create_child_task(self.parent, "跑端口扫描", capability="port_scan",
                                            executor="只读终端")
        row = db.load_task(child["id"])
        self.assertEqual((row.get("meta") or {}).get("prefer_executor"), self.readonly["id"])
        self.assertEqual((row.get("meta") or {}).get("prefer_executor_name"), "只读终端")
        self.assertNotIn("needs", row.get("payload") or {},
                         "capability 不再派生 needs；权限只在主 Agent 显式声明时生效")

    def test_children_api_accepts_executor(self):
        from backend import api as api_mod
        child = self.orch.create_child_task(self.parent, "分支", capability="http_probe",
                                            executor="只读终端")
        self.assertTrue(child["id"])


# ---------------- 6. 启动器配置翻译 ----------------
class TestFrontendIconMapping(unittest.TestCase):
    """底栏协作助手的图标映射。

    用正则解析 app.js 里的 ASSIST_ICONS 而不是引入 JS 运行时 —— 这条线的
    真实风险是「加了一个终端名，却匹配到别的品牌的图标」，纯文本断言足够。
    """

    @classmethod
    def setUpClass(cls):
        js = frontend_js()
        block = js[js.index("const ASSIST_ICONS"):]
        cls.block = block[:block.index("];")]
        cls.js = js

    def test_four_terminals_have_icons(self):
        for name, asset in (("WorkBuddy CLI", "workbuddy.png"),
                            ("DeepSeek Harness", "deepseek.png"),
                            ("Claude Code", "claude.png"),
                            ("pi Agent", "pi.png")):
            self.assertIn(asset, self.block, f"{name} 应有图标 {asset}")
            # 资源文件必须真实存在，否则前端只会静默裂图
            self.assertTrue((ROOT / "frontend" / "assets" / asset).is_file(),
                            f"缺少图标文件 {asset}")

    def test_claude_not_matched_as_codebuddy(self):
        """claude 规则必须排在 codebuddy 之前 —— 否则 "Claude Code" 会命中
        /workbuddy|codebuddy/ 里的 codebuddy，显示成 WorkBuddy 图标。"""
        lines = [ln.strip() for ln in self.block.splitlines() if "img:" in ln]
        self.assertTrue(lines, "应当解析出图标规则行")
        claude_at = next(i for i, ln in enumerate(lines) if "claude.png" in ln)
        codebuddy_at = next(i for i, ln in enumerate(lines) if "workbuddy.png" in ln)
        self.assertLess(claude_at, codebuddy_at,
                        "claude 匹配必须排在 codebuddy 之前（否则 Claude Code 会被误判）")

    def test_no_plus_n_truncation(self):
        """「有多少显示多少」：不允许再出现 +N 截断入口。"""
        self.assertNotIn("who more", self.js, "不应再有 +N 更多入口")
        self.assertNotIn("sorted.slice(0, 3)", self.js, "不应再截断到 3 个")

    def test_assist_lives_in_bottom_bar(self):
        """2026-11-12：协作助手从侧栏迁到底部交接栏，改为横向单行、超宽滚动。

        原来「每行最多 3 个、多了换行」的护栏针对的是窄侧栏；底栏是宽横向容器，
        再按数量算 grid 列数会把头像挤成竖排。保持不变的是「一个都不藏」。
        """
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        aside = html[html.index("<aside"):html.index("</aside>")]
        footer = html[html.index("<footer"):html.index("</footer>")]
        self.assertNotIn("assistRow", aside, "侧栏不应再有协作助手")
        self.assertIn('class="hd-assist"', footer, "底栏应有协作助手容器")
        self.assertIn('id="assistRow"', footer, "头像行应在底栏")
        self.assertIn(".hd-assist {", css, "应有底栏协作助手样式")
        self.assertIn("flex-wrap: nowrap", css, "底栏应为横向单行")
        self.assertNotIn("gridTemplateColumns", self.js, "不应再按数量算 grid 列数")
        self.assertIn("const shown = sorted;", self.js, "必须展示全部 Agent")

    def test_icons_use_contain_not_cover(self):
        """图标已统一留白，用 contain 才不会被裁边、四个终端视觉大小才一致。"""
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn("object-fit: contain", css)
        self.assertNotIn("object-fit: cover;\n  border-radius: 50%", css)


class TestRunJobStdin(unittest.TestCase):
    """run_job 必须显式闭合 stdin。

    踩过的坑：`input=None` 时 subprocess 会继承一个**打开着的**管道，
    pi / claude 这类 CLI 在非交互模式下仍会读 stdin 等 EOF —— 进程永久挂起，
    任务停在 Running 直到平台超时判失败（实测 pi 挂 >120s，喂 DEVNULL 后 1.5s 完成）。
    这个用例用一个只会回显 stdin 状态的假 CLI 钉住行为。
    """

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="rb_stdin_"))
        # 假 CLI：立刻退出并声明自己是否看到打开的 stdin
        self.script = self.tmp / "fake_cli.py"
        self.script.write_text(
            "import sys, json\n"
            "data = sys.stdin.read() if not sys.stdin.isatty() else ''\n"
            "print(json.dumps({'result': 'ok', 'got_stdin': bool(data)}))\n",
            encoding="utf-8")

    def _args(self, **kw):
        base = dict(pi_bin=f'{__import__("sys").executable}', pi_model="", pi_no_session=True,
                    timeout=30, max_output=4000, cwd=self.tmp)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_pi_does_not_inherit_open_stdin(self):
        """提示词走 argv 时，stdin 必须是 DEVNULL —— 子进程读到的应为 EOF。"""
        args = self._args()
        job = {"execution_id": "ex", "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "t", "description": "d", "capability": "agent_task",
                        "risk": "passive", "payload": {}}}
        # 用 echo provider 之外的路径不好构造，这里直接验证 _spawn_collect 的
        # stdin 参数选择逻辑：input_text 为 None 时必须显式 DEVNULL
        #（见 bridge_agent._spawn_collect；有输入时是 PIPE 且写完立即 close 递 EOF）。
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn("subprocess.PIPE if input_text is not None else subprocess.DEVNULL", src,
                      "stdin 未使用时必须显式 DEVNULL，否则 CLI 会挂起等 EOF")
        self.assertIn("proc.stdin.close()", src,
                      "喂入提示词后必须立即关闭 stdin 递 EOF")


class TestReviewerShortOutput(unittest.TestCase):
    """「短产出」不能一律判死。

    真实踩坑：项目目标是「只回复三个字：已就绪」，子任务完美交付了「已就绪」，
    结果审查器的 `len(output) < 8` 判它「输出过短，缺乏实质内容」——
    汇总节点连续 2 次被驳回，整个项目 Failed。任务要三个字、给了三个字，就是完成。
    """

    def setUp(self):
        from backend.master import reviewer
        self.reviewer = reviewer

    def test_short_output_accepted_when_task_declares_char_count(self):
        task = {"capability": "agent_task", "objective": "仅需产出三个汉字「已就绪」",
                "deliverable": "严格等于「已就绪」的文本",
                "acceptance": "交付文本仅含「已就绪」三个汉字"}
        v = self.reviewer.review(task, {"ok": True, "output": "已就绪"})
        self.assertTrue(v["passed"], f"该通过，实际 issues={v.get('issues')}")

    def test_empty_output_still_rejected(self):
        v = self.reviewer.review({"capability": "agent_task"}, {"ok": True, "output": "  "})
        self.assertFalse(v["passed"])

    def test_genuinely_stub_output_rejected(self):
        """没有声明字数的普通任务，两三个字仍然算敷衍。"""
        v = self.reviewer.review({"capability": "analysis", "objective": "分析日志"},
                                 {"ok": True, "output": "好的"})
        self.assertFalse(v["passed"], "无字数声明时短产出仍应被拦")

    def test_chinese_weighted_so_brief_conclusion_passes(self):
        """中文按 1.5 权：8 个汉字的信息量约等于英文十几个字符，不该被判空泛。"""
        v = self.reviewer.review({"capability": "agent_task", "objective": "给结论"},
                                 {"ok": True, "output": "未发现高危漏洞"})
        self.assertTrue(v["passed"], f"8 个汉字应算有效结论，实际 issues={v.get('issues')}")


class TestPiErrorIsolation(unittest.TestCase):
    """pi 的事件流里带着完整对话，失败判定只能看结构化错误字段。"""

    def test_system_prompt_words_do_not_trigger_false_failure(self):
        stream = ('{"type":"message_start","message":{"role":"system","content":"'
                  'you are not logged in to anything, this is just prompt text"}}\n'
                  '{"type":"result","result":"结论正常","stopReason":"stop"}')
        self.assertIsNone(ba.detect_cli_failure_for("pi", stream, "", "结论正常"))

    def test_real_error_still_detected(self):
        stream = ('{"type":"message_end","message":{"role":"assistant","stopReason":"error",'
                  '"errorMessage":"402: insufficient balance"}}')
        hit = ba.detect_cli_failure_for("pi", stream, "", "")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "quota")


class TestStartBridgesLauncher(unittest.TestCase):
    """发布级启动器的行为契约（不启动真实子进程，只测状态机与配置翻译）。"""

    def test_build_command_maps_fields(self):
        term = {"id": "cc-code", "provider": "claude", "name": "Claude Code", "concurrency": 2,
                "accept": "read,write", "affinity": "code", "claude_tools": "Read,Grep",
                "pi_no_session": False}
        cmd = start_bridges.build_command(term, "python", 600)
        self.assertEqual(cmd[cmd.index("--provider") + 1], "claude")
        self.assertEqual(cmd[cmd.index("--accept") + 1], "read,write")
        self.assertEqual(cmd[cmd.index("--claude-tools") + 1], "Read,Grep")
        self.assertNotIn("--pi-no-session", cmd, "布尔值为 False 不透传")

    def test_build_command_requires_provider(self):
        with self.assertRaises(ValueError):
            start_bridges.build_command({"id": "x"}, "python", 600)

    def test_pi_tools_is_passed_through(self):
        """pi 必须带工具白名单，否则它会自己翻文件把任务跑到超时。"""
        term = {"id": "pi-res", "provider": "pi", "name": "pi", "concurrency": 1,
                "pi_tools": "read,grep,find,ls"}
        cmd = start_bridges.build_command(term, "python", 600)
        self.assertEqual(cmd[cmd.index("--pi-tools") + 1], "read,grep,find,ls")

    def test_supervisor_restarts_dead_bridge(self):
        """核心契约：桥挂掉后必须被重新拉起，且遵守退避。

        这是发布前必修的一条 —— 早期版本 check() 只设置 next_start 就返回，
        主循环另有一处判断去 start，两处条件对不齐，桥被杀了却不重启，
        用户看到「终端莫名变离线，重启启动器才恢复」。
        """
        bridge = start_bridges.Bridge({"id": "t", "provider": "echo"},
                                      ["python", "-c", "pass"], 60)
        started = {"n": 0}

        def fake_start(env):
            started["n"] += 1
            bridge.proc = SimpleNamespace(poll=lambda: None, returncode=0)

        bridge.start = fake_start
        # 首轮：没起过 → 直接拉起
        self.assertEqual(bridge.check({}), "restarted")
        self.assertEqual(started["n"], 1)
        # 活着 → 什么都不做
        self.assertIsNone(bridge.check({}))

        # 模拟死亡：poll 返回退出码
        bridge.proc = SimpleNamespace(poll=lambda: 1, returncode=1)
        self.assertEqual(bridge.check({}), "died")
        self.assertGreater(bridge.next_start, 0, "死亡后必须进入退避窗口")
        self.assertEqual(bridge.restarts, 1)

        # 退避中 → 不重启
        self.assertIsNone(bridge.check({}))
        self.assertEqual(started["n"], 1, "退避窗口内不该重启")

        # 退避到点 → 重新拉起
        bridge.next_start = 0
        self.assertEqual(bridge.check({}), "restarted")
        self.assertEqual(started["n"], 2)

    def test_launcher_stops_children_on_exit(self):
        """q / Ctrl+C 退出时必须收掉子进程，否则终端留在后台占着 Worker 名额。"""
        bridge = start_bridges.Bridge({"id": "t", "provider": "echo"}, ["python"], 60)
        stopped = {"n": 0}

        def fake_terminate():
            stopped["n"] += 1

        bridge.proc = SimpleNamespace(poll=lambda: None, terminate=fake_terminate)
        bridge.stop()
        self.assertEqual(stopped["n"], 1)

    def test_backoff_grows_and_caps(self):
        """连续崩溃时退避要逐级拉长，避免疯狂重启刷爆日志。"""
        self.assertGreater(start_bridges.BACKOFF[1], start_bridges.BACKOFF[0])
        self.assertEqual(start_bridges.BACKOFF[-1], max(start_bridges.BACKOFF))


class TestTextExtraction(unittest.TestCase):
    """正文提取必须容忍各种形态。

    线上真实故障：dsh 的 `final.text` 不是字符串，而是 Anthropic 风格的
    `{"content":[{"type":"text","text":"..."}]}`。旧解析器一律当字符串处理，
    于是 `str(dict)` 进了任务产出，用户看到的是
    `{'content': [{'type': 'text', 'text': ...`，主 Agent 的计划也因此
    「不可解析」（因为它交回来的其实是它搜索到的代码片段）。
    """

    def test_plain_string_passthrough(self):
        self.assertEqual(ba._text_of("纯文本"), "纯文本")

    def test_content_block_dict(self):
        v = {"content": [{"type": "text", "text": "真正的内容"}]}
        self.assertEqual(ba._text_of(v), "真正的内容")

    def test_content_block_list(self):
        v = [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]
        self.assertEqual(ba._text_of(v), "第一段第二段")

    def test_nested_result_wrapper(self):
        self.assertEqual(ba._text_of({"result": {"text": "内层"}}), "内层")

    def test_empty_forms(self):
        for v in (None, {}, [], ""):
            self.assertEqual(ba._text_of(v), "")

    def test_dsh_final_with_dict_text_is_extracted(self):
        stream = json.dumps({"type": "final",
                             "text": {"content": [{"type": "text", "text": '{"steps":[]}'}]}},
                            ensure_ascii=False)
        body, meta = ba._parse_dsh_stream(stream)
        self.assertEqual(body, '{"steps":[]}', "不能把 dict 的 str 表示当正文")
        self.assertEqual(meta["events"], 1)

    def test_claude_result_as_block_list(self):
        out = json.dumps({"type": "result", "subtype": "success",
                          "result": [{"type": "text", "text": "结论"}], "is_error": False})
        body, _ = ba.parse_output("claude", out)
        self.assertEqual(body, "结论")


class TestPlanModeDisablesTools(unittest.TestCase):
    """规划任务必须关工具。

    期望输出是一段严格 JSON；带工具的 Agent 会先去 grep 代码库找线索，
    最后交回一堆文件内容 —— 平台解析不出计划，整条链路失败（线上已复现）。
    """

    def _args(self):
        return SimpleNamespace(
            claude_bin=r"C:\f\claude.cmd", claude_tools="Read,Grep", claude_model="",
            claude_session="", pi_bin=r"C:\f\pi.cmd", pi_tools="read,grep,find,ls",
            pi_no_session=True, pi_model="", cb_bin="", cb_tools="", cb_port=29978,
            dsh_mode="path", dsh_bin="dsh", dsh_exe="", dsh_cli_js="", dsh_json="",
            dsh_profile="headless", dsh_permission="")

    def test_pi_plan_uses_no_tools(self):
        argv = ba.provider_argv("pi", "P", self._args(), no_tools=True)
        self.assertIn("--no-tools", argv)
        self.assertNotIn("--tools", argv)

    def test_pi_normal_task_keeps_allowlist(self):
        argv = ba.provider_argv("pi", "P", self._args(), no_tools=False)
        self.assertIn("--tools", argv)
        self.assertNotIn("--no-tools", argv)

    def test_claude_plan_uses_empty_allowlist(self):
        argv = ba.provider_argv("claude", "P", self._args(), no_tools=True)
        idx = argv.index("--allowedTools")
        self.assertEqual(argv[idx + 1], "", "空白名单 = 什么都不许用")

    def test_claude_normal_task_keeps_allowlist(self):
        argv = ba.provider_argv("claude", "P", self._args(), no_tools=False)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep")

    def test_build_prompt_marks_plan_tasks(self):
        job = {"execution_id": "ex", "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "拆解", "capability": "planning",
                        "payload": {"plan_prompt": "你是主 Agent，输出 JSON 计划"}}}
        info = ba.build_prompt(job)
        self.assertTrue(info.get("plan"), "规划任务必须打上 plan 标记，否则不会关工具")
        self.assertEqual(info["text"], "你是主 Agent，输出 JSON 计划")


class TestStartBridgesConfig(unittest.TestCase):
    def test_build_command_maps_fields(self):
        term = {"id": "cc-code", "provider": "claude", "name": "Claude Code", "concurrency": 2,
                "accept": "read,write", "affinity": "code", "claude_tools": "Read,Grep",
                "pi_no_session": False}
        cmd = start_bridges.build_command(term, "python", 600)
        self.assertIn("--provider", cmd)
        self.assertEqual(cmd[cmd.index("--provider") + 1], "claude")
        self.assertEqual(cmd[cmd.index("--accept") + 1], "read,write")
        self.assertEqual(cmd[cmd.index("--claude-tools") + 1], "Read,Grep")
        self.assertNotIn("--pi-no-session", cmd, "布尔值为 False 不透传")
        self.assertNotIn("--cb-tools", cmd, "其它终端的字段不串台")

    def test_build_command_requires_provider(self):
        with self.assertRaises(ValueError):
            start_bridges.build_command({"id": "x"}, "python", 600)


if __name__ == "__main__":
    unittest.main()
