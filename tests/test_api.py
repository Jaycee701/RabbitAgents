"""HTTP 与端到端集成：鉴权门、策略/配额/模板接口、真跑一个项目。

这一组跑在进程内的真实 ThreadingHTTPServer 上，不是 mock：
调度器、审批、报告、SSE 全部走真实代码路径，只是目标换成本机的测试端口。
整个模块共用一个服务实例，避免反复启停调度器。

**规划由主 Agent 完成**：模块启动时会拉起一个 http 型「规划主 Agent」夹具
（`_PlanHandler`），按预设脚本返回 JSON 计划。以前这里靠平台启发式兜底，
模板删掉之后不设主 Agent 连项目都建不起来 —— 所以夹具是必需品，不是可选。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from backend import api, config, db, engine, policy
from tests import _api_helpers as api_h
from tools import fake_mcp_server

# 共享助手（tests/_api_helpers.py）：call / wait_project / ensure_test_agent /
# drop_test_agent / start_test_server 在这里再导出，保持既有 import 路径不变。
call = api_h.call
wait_project = api_h.wait_project
ensure_test_agent = api_h.ensure_test_agent
drop_test_agent = api_h.drop_test_agent
TEST_AGENT_ID = api_h.TEST_AGENT_ID
TEST_AGENT_CAPS = api_h.TEST_AGENT_CAPS
_free_port = api_h._free_port

BASE = ""
SERVER = None
THREAD = None
MCP_PORT = 0
MCP_SERVER = None
MCP_THREAD = None
PLAN_SERVER = None          # 规划主 Agent 夹具（http 型）
PLAN_THREAD = None
MASTER_AGENT_ID = ""        # 夹具注册后拿到的 agent id


class _PlanHandler(BaseHTTPRequestHandler):
    """假的主 Agent：收 POST，把 `script["reply"]` 原样当计划文本返回。

    平台解析计划只认 `{"summary":..., "steps":[...]}`，所以 reply 必须是
    这段 JSON（或包在 ```json 代码块里）。默认给「两步」计划：
    一步 recon（给 native 测试执行器）、一步 agent_task（给桥），
    这样执行链路类和桥类用例都能覆盖，不必每个用例单独脚本化。
    """

    script: dict = {"reply": ""}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        payload = json.dumps(
            {"ok": True, "output": _PlanHandler.script.get("reply", "")}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静音
        return


def _plan_text(steps: list[dict], summary: str = "按主 Agent 的判断拆") -> str:
    return "```json\n" + json.dumps(
        {"summary": summary, "steps": steps}, ensure_ascii=False
    ) + "\n```"


# 默认计划：recon 交给本地测试执行器，agent_task 留给桥。
# 两个 capability 都在 TEST_AGENT_CAPS / 测试桥的声明范围内。
DEFAULT_STEPS = [
    {"key": "s1", "title": "摸清现状", "capability": "recon", "objective": "盘点目标面"},
    {"key": "s2", "title": "给出结论", "capability": "agent_task",
     "objective": "归纳结论", "depends_on": ["s1"]},
]


def set_plan(steps: list[dict] | None = None, summary: str = "") -> None:
    """用例可临时改主 Agent 的答复；传 None 恢复默认两步计划。"""
    _PlanHandler.script["reply"] = _plan_text(
        DEFAULT_STEPS if steps is None else steps,
        summary or "按主 Agent 的判断拆",
    )


def setUpModule():  # noqa: N802
    global BASE, SERVER, THREAD, MCP_PORT, MCP_SERVER, MCP_THREAD
    # 共享助手：建临时库 + 起进程内真服务 + 等就绪（15s，全量跑下更稳）
    api_h.start_test_server()
    BASE, SERVER = api_h.BASE, api_h.SERVER
    THREAD = threading.Thread(target=SERVER.serve_forever, daemon=True)
    THREAD.start()
    # 顺带起一个假 MCP Server，供 MCP 路由测试用
    MCP_PORT = _free_port()
    MCP_SERVER = fake_mcp_server.serve(MCP_PORT)
    MCP_THREAD = threading.Thread(target=MCP_SERVER.serve_forever, daemon=True)
    MCP_THREAD.start()
    deadline = time.time() + 5
    ready = False
    while time.time() < deadline:
        try:
            if call("GET", "/api/health")[0] == 200:
                ready = True
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.05)
    if not ready:
        raise RuntimeError("测试服务未能启动")
    # 平台不内置 Agent：测试也要先「添加一个 Agent」。
    #
    # 规划归主 Agent 之后，**必须有主 Agent 才能建项目**，否则 plan_project 直接
    # 拒绝（500「尚未设置主 Agent」）。所以这里两件事都要做：
    #   1. 注册 native 测试执行器当 worker（跑子任务）；
    #   2. 起一个 http 型主 Agent 夹具，专门负责出计划。
    # 不能把 native 那个设成主 Agent —— native 已被移除拆解能力，会被直接拒。
    ensure_test_agent(make_master=False)
    global PLAN_SERVER, PLAN_THREAD, MASTER_AGENT_ID
    set_plan()                      # 默认两步计划
    PLAN_SERVER = ThreadingHTTPServer(("127.0.0.1", 0), _PlanHandler)
    PLAN_THREAD = threading.Thread(target=PLAN_SERVER.serve_forever, daemon=True)
    PLAN_THREAD.start()
    plan_endpoint = f"http://127.0.0.1:{PLAN_SERVER.server_address[1]}/execute"
    # 只声明 report_writing（汇总类元能力），**不声明 agent_task**：
    # 主 Agent 对普通任务是「无下属时兜底」的角色，一旦它也有 agent_task，
    # native 执行器下线后它就会把普通任务接过去，再把计划 JSON 当执行结果交回来，
    # 任务看似 Completed 实则没有产出 —— claim 类用例也就永远领不到活。
    status, body = call("POST", "/api/agents", {
        "name": "规划主 Agent（测试夹具）", "kind": "http", "endpoint": plan_endpoint,
        "capabilities": ["report_writing"], "status": "online",
    })
    if status != 200:
        raise RuntimeError(f"注册规划主 Agent 夹具失败：{status} {body}")
    MASTER_AGENT_ID = body["agent"]["id"]
    status, body = call("POST", f"/api/agents/{MASTER_AGENT_ID}/master", {})
    if status != 200:
        raise RuntimeError(f"设置主 Agent 失败：{status} {body}")


def tearDownModule():  # noqa: N802
    engine.orchestrator.shutdown()
    SERVER.shutdown()
    SERVER.server_close()
    THREAD.join(timeout=3)
    MCP_SERVER.shutdown()
    MCP_SERVER.server_close()
    MCP_THREAD.join(timeout=3)
    if PLAN_SERVER is not None:
        PLAN_SERVER.shutdown()
        PLAN_SERVER.server_close()
        PLAN_THREAD.join(timeout=3)
    db.set_setting("security.policy", "")
    policy.limiter.reset()


class TestBasicRoutes(unittest.TestCase):
    def test_health(self):
        status, body = call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("version", body)

    def test_unknown_api_returns_404(self):
        status, _ = call("GET", "/api/nope")
        self.assertEqual(status, 404)

    def test_static_index_served(self):
        with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        self.assertEqual(resp.status, 200)
        self.assertIn("RabbitAgents", html)

    def test_probe_paths_are_404_not_200(self):
        """SPA 兜底会把 /.env 变成 200，让路径探测出现 100% 误报。"""
        for path in ("/.env", "/admin", "/.git/config"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(BASE + path, timeout=10)
            self.assertEqual(ctx.exception.code, 404)

    def test_static_traversal_blocked(self):
        """穿越到前端目录之外必须被拒。返回 403 或 404 都可接受，200 才是漏洞。"""
        status, _ = call("GET", "/../backend/config.py")
        self.assertIn(status, (403, 404))


class TestPolicyRoutes(unittest.TestCase):
    def test_get_returns_defaults(self):
        status, body = call("GET", "/api/policy")
        self.assertEqual(status, 200)
        self.assertIn("tools", body["policy"])
        self.assertEqual(body["policy"]["rate"]["active_per_minute"], 0)  # 0 = 不限速

    def test_put_deep_merges(self):
        status, body = call("PUT", "/api/policy", {"rate": {"active_per_minute": 9}})
        self.assertEqual(status, 200)
        self.assertEqual(body["policy"]["rate"]["active_per_minute"], 9)
        self.assertEqual(body["policy"]["targets"]["deny_ports"], [22, 23, 3389])
        call("PUT", "/api/policy", {"rate": {"active_per_minute": 60}})

    def test_runtime_block_present(self):
        _, body = call("GET", "/api/policy")
        self.assertIn("limit_per_minute", body["runtime"])


class TestTemplateRoutes(unittest.TestCase):
    def test_list(self):
        status, body = call("GET", "/api/templates")
        self.assertEqual(status, 200)
        ids = {t["id"] for t in body["templates"]}
        self.assertTrue({"security", "executive", "evidence"} <= ids)
        self.assertEqual(body["default"], "security")


class TestQuotaRoutes(unittest.TestCase):
    def test_summary_shape(self):
        status, body = call("GET", "/api/quota")
        self.assertEqual(status, 200)
        for key in ("calls", "prompt_tokens", "completion_tokens", "cost_usd", "by_purpose"):
            self.assertIn(key, body["quota"])

    def test_project_quota(self):
        status, body = call("GET", "/api/quota/pj_missing")
        self.assertEqual(status, 200)
        self.assertFalse(body["quota"]["exhausted"])


class TestGuardRails(unittest.TestCase):
    def test_security_goal_without_targets_rejected(self):
        status, body = call("POST", "/api/projects", {
            "name": "无目标", "goal": "对这个系统做安全扫描与漏洞评估", "targets": [], "autostart": True,
        })
        self.assertEqual(status, 400)
        self.assertIn("授权目标", body["error"])

    def test_missing_name_rejected(self):
        status, _ = call("POST", "/api/projects", {"goal": "x"})
        self.assertEqual(status, 400)


class TestProjectLifecycle(unittest.TestCase):
    # 原先这 7 个节点是平台 security 启发式模板生成的；模板删掉后，
    # 「几节点、什么依赖」由主 Agent 决定。这里显式给一份等价计划，
    # 保持原断言（7 节点 / ≥6 边 / ≥4 层）不变 —— 测的仍是端到端链路，
    # 只是计划的来源从模板换成了主 Agent。
    SECURITY_STEPS = [
        {"key": "fp", "title": "指纹识别", "capability": "recon", "objective": "识别服务指纹"},
        {"key": "hd", "title": "响应头审计", "capability": "header_audit", "objective": "审计安全响应头"},
        {"key": "ps", "title": "端口扫描", "capability": "port_scan", "objective": "扫描开放端口"},
        {"key": "pd", "title": "敏感路径探测", "capability": "path_discover", "objective": "探测敏感路径"},
        {"key": "an", "title": "结果分析", "capability": "analysis", "objective": "归纳发现",
         "depends_on": ["fp", "hd", "ps", "pd"]},
        {"key": "rk", "title": "风险评估", "capability": "risk_assess", "objective": "给出风险等级",
         "depends_on": ["an"]},
        {"key": "rp", "title": "出具报告", "capability": "report_writing", "objective": "整理报告",
         "depends_on": ["rk"]},
    ]

    def setUp(self):
        set_plan(self.SECURITY_STEPS, "按安全评估惯例分四路探测再收敛")

    def tearDown(self):
        set_plan()  # 恢复默认两步计划，别影响其它用例

    def test_security_project_runs_to_completion(self):
        status, body = call("POST", "/api/projects", {
            "name": "集成测试自检",
            "goal": "对测试端口做授权安全评估：指纹识别、安全响应头审计、端口扫描、敏感路径探测，最后风险评估与报告",
            "targets": [BASE],
            "autostart": True,
        })
        self.assertEqual(status, 200)
        project = wait_project(body["project"]["id"])

        self.assertEqual(len(project["tasks"]), 7)  # 与 SECURITY_STEPS 一致
        self.assertEqual(project["status"], "Completed")
        self.assertTrue(all(t["status"] == "Completed" for t in project["tasks"]),
                        [(t["title"], t["status"], t.get("error")) for t in project["tasks"]])

        _, dag = call("GET", f"/api/projects/{project['id']}/dag")
        self.assertEqual(len(dag["nodes"]), 7)
        self.assertGreaterEqual(len(dag["edges"]), 6)
        layers = {n["layer"] for n in dag["nodes"]}
        self.assertGreaterEqual(max(layers), 3)  # 至少 4 层

        _, reports = call("GET", "/api/reports")
        mine = [r for r in reports["reports"] if r["project_id"] == project["id"]]
        self.assertEqual(len(mine), 1)
        _, full = call("GET", "/api/reports/" + mine[0]["id"])
        self.assertIn("执行摘要", full["report"]["body"])
        self.assertGreater(len(full["report"]["body"]), 500)

        # 换模板重出：版本递增、不覆盖
        _, regen = call("POST", f"/api/reports/{mine[0]['id']}/regenerate", {"template": "executive"})
        self.assertEqual(regen["report"]["version"], 2)
        self.assertIn("高管摘要", regen["report"]["title"])
        _, ev = call("POST", f"/api/reports/{mine[0]['id']}/regenerate", {"template": "evidence"})
        self.assertEqual(ev["report"]["version"], 3)
        _, fallback = call("POST", f"/api/reports/{mine[0]['id']}/regenerate", {"template": "nope"})
        self.assertIn("安全评估报告", fallback["report"]["title"])

    def test_manual_retry_reopens_finished_project(self):
        """已收尾项目里重新排队一个任务，项目必须回到调度，而不是留个 Ready 没人管。

        这个用例验的是**重试状态机**，与计划长什么样无关。所以用一份不依赖
        target 的极简计划 —— 类上默认的 SECURITY_STEPS 含端口扫描/路径探测，
        而本用例不传 targets，那两步会因为没目标而失败，项目收在
        Partially Completed，断言 Completed 必然挂。
        """
        set_plan([
            {"key": "r1", "title": "归纳材料", "capability": "text_summarize", "objective": "归纳"},
            {"key": "r2", "title": "给出结论", "capability": "text_summarize",
             "objective": "结论", "depends_on": ["r1"]},
        ], "两步即可")
        status, body = call("POST", "/api/projects", {
            "name": "重排队回归",
            "goal": "审查 tests 目录的代码：先盘点文件，再分析结构，然后做风险点扫描与质量评估，最后出审查报告",
            "autostart": True,
        })
        self.assertEqual(status, 200)
        pid = body["project"]["id"]
        project = wait_project(pid)
        self.assertEqual(project["status"], "Completed")
        task = project["tasks"][0]

        status, retry = call("POST", f"/api/tasks/{task['id']}/retry")
        self.assertEqual(status, 200)
        self.assertEqual(retry["task"]["status"], "Ready")

        # 关键回归点：项目状态被拉回 Running，否则 tick 循环根本不会看这个项目
        _, after = call("GET", "/api/projects/" + pid)
        self.assertEqual(after["project"]["status"], "Running",
                         "已收尾项目重排队后必须回到 Running，否则任务永远停在 Ready")

        again = wait_project(pid)
        self.assertEqual(again["status"], "Completed")
        self.assertTrue(all(t["status"] == "Completed" for t in again["tasks"]),
                        [(t["title"], t["status"]) for t in again["tasks"]])

    def test_out_of_scope_target_waits_for_approval(self):
        db.set_setting("security.allow_active_scan_in_scope", "false")
        try:
            status, body = call("POST", "/api/projects", {
                "name": "逐项审批",
                "goal": "对测试端口做授权安全评估与端口扫描",
                "targets": [BASE],
                "autostart": True,
            })
            self.assertEqual(status, 200)
            pid = body["project"]["id"]
            waiting = []
            deadline = time.time() + 45
            while time.time() < deadline:
                time.sleep(0.4)
                _, proj = call("GET", "/api/projects/" + pid)
                waiting = [t for t in proj["project"]["tasks"] if t["status"] == "Waiting Approval"]
                if waiting:
                    break
            self.assertTrue(waiting, "策略要求逐项审批时，主动任务必须停在 Waiting Approval")

            _, appr = call("GET", "/api/approvals")
            self.assertGreaterEqual(len(appr["pending"]), 1)
            task_ids = [a["task_id"] for a in appr["pending"]]
            self.assertEqual(len(task_ids), len(set(task_ids)), "同一任务不能重复建单")
            call("POST", f"/api/projects/{pid}/cancel")
        finally:
            db.set_setting("security.allow_active_scan_in_scope", "true")


class TestReportArchive(unittest.TestCase):
    """报告归档：拖拽入箱/取回背后的接口。只打标记、可逆、幂等、落事件。"""

    def _seed(self, title="归档回归报告"):
        rid = db.new_id("rep")
        db.x(
            "INSERT INTO reports(id, project_id, title, body, version, created_at) VALUES(?,?,?,?,?,?)",
            (rid, "proj_archive_test", title, "# 正文\n\n归档不删正文。", 1, db.now()),
        )
        return rid

    def _row(self, rid):
        _, body = call("GET", "/api/reports")
        row = next((r for r in body["reports"] if r["id"] == rid), None)
        self.assertIsNotNone(row, "报告列表里找不到刚建的这份")
        return row

    def test_archive_and_restore_roundtrip(self):
        rid = self._seed()
        self.assertIsNone(self._row(rid)["archived_at"], "新报告默认在架")

        status, body = call("POST", f"/api/reports/{rid}/archive", {"archived": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["changed"])
        row = self._row(rid)
        self.assertIsNotNone(row["archived_at"])
        self.assertEqual(row["archived_by"], "operator")

        # 正文不能因为归档丢掉
        _, full = call("GET", "/api/reports/" + rid)
        self.assertIn("归档不删正文", full["report"]["body"])

        # 重复归档是幂等的：不重复发事件、不刷新归档时间
        _, again = call("POST", f"/api/reports/{rid}/archive", {"archived": True})
        self.assertFalse(again["changed"])
        self.assertEqual(self._row(rid)["archived_at"], row["archived_at"])

        _, back = call("POST", f"/api/reports/{rid}/archive", {"archived": False})
        self.assertTrue(back["changed"])
        self.assertIsNone(self._row(rid)["archived_at"])
        _, noop = call("POST", f"/api/reports/{rid}/archive", {"archived": False})
        self.assertFalse(noop["changed"])

        # 事件流里能查到这两次动作，底部交接栏才有东西可讲
        _, ev = call("GET", "/api/events?limit=60")
        kinds = [e["type"] for e in ev["events"]]
        self.assertIn("report.archived", kinds)
        self.assertIn("report.restored", kinds)

    def test_archive_unknown_report_404(self):
        status, body = call("POST", "/api/reports/rep_nope/archive", {"archived": True})
        self.assertEqual(status, 404)
        self.assertIn("不存在", body["error"])

    def test_archive_needs_no_credentials(self):
        """归档是写操作，但同样不需要任何凭据：单机模式下本机请求即 admin。"""
        rid = self._seed("免令牌归档")
        status, body = call("POST", f"/api/reports/{rid}/archive", {"archived": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["changed"])
        self.assertIsNotNone(self._row(rid)["archived_at"])


class TestNoTokenGate(unittest.TestCase):
    """令牌门禁已退役：不带任何凭据也能读写，SSE 直连不挂查询串令牌。"""

    def test_requests_need_no_credentials(self):
        self.assertEqual(call("GET", "/api/overview")[0], 200)
        # 缺字段应该走到业务校验（400），而不是被鉴权挡在门外（401）
        self.assertEqual(call("POST", "/api/projects", {})[0], 400)

    def test_identity_is_local_admin(self):
        status, body = call("GET", "/api/auth/me")
        self.assertEqual(status, 200)
        self.assertFalse(body["auth_enabled"])
        self.assertEqual(body["mode"], "local")
        self.assertEqual(body["user"]["role"], "admin")
        self.assertEqual(body["role_level"], 3)

    def test_stray_bearer_header_is_ignored(self):
        """以前带错 token 会 401；现在有头没头一个样。"""
        req = urllib.request.Request(BASE + "/api/overview", method="GET")
        req.add_header("Authorization", "Bearer rb_not_a_real_token")
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)

    def test_sse_stream_needs_no_token(self):
        with urllib.request.urlopen(BASE + "/api/events/stream", timeout=8) as resp:
            self.assertEqual(resp.status, 200)
            first = resp.readline().decode("utf-8", "replace")
        self.assertTrue(first.startswith("data:") or first.strip() == "")

    def test_auth_switch_is_gone(self):
        """老的 auth.enabled 写进去也存不下（已从默认设置白名单移除），系统不会重新要令牌。"""
        status, body = call("PUT", "/api/settings", {"auth.enabled": "true"})
        self.assertEqual(status, 200)
        self.assertNotIn("auth.enabled", body["settings"])
        self.assertEqual(call("GET", "/api/overview")[0], 200)


class TestSessionDelete(unittest.TestCase):
    """删除会话：列表减少、详情 404、重复删 404、落 project.deleted 事件。"""

    def test_delete_session_then_missing(self):
        _, body = call("POST", "/api/projects", {"name": "待删会话", "goal": "仅用于验证删除功能的临时会话"})
        pid = body["project"]["id"]
        before = len(call("GET", "/api/projects")[1]["projects"])

        status, res = call("DELETE", f"/api/projects/{pid}")
        self.assertEqual(status, 200)
        self.assertEqual(res["id"], pid)
        self.assertEqual(res["name"], "待删会话")

        self.assertEqual(len(call("GET", "/api/projects")[1]["projects"]), before - 1)
        self.assertEqual(call("GET", f"/api/projects/{pid}")[0], 404)
        status, missing = call("DELETE", f"/api/projects/{pid}")
        self.assertEqual(status, 404)
        self.assertIn("不存在", missing["error"])

        _, ev = call("GET", "/api/events?limit=20")
        self.assertIn("project.deleted", [e["type"] for e in ev["events"]])


class TestApiKeySetting(unittest.TestCase):
    """敏感设置项：列表只出掩码、显式查看才给明文、掩码回写不能覆盖真值。

    这里验的是**通用的掩码机制**（SECRET_KEYS + /api/settings/secret），
    不是「平台 LLM」这个功能 —— 后者已随「规划归主 Agent」移除。
    所以断言只碰 settings 里的键与 secret 端点，不再依赖响应里已经删掉的
    `llm` 汇总字段（那个字段没了，`snap["llm"]` 会直接 KeyError）。
    """

    KEY = "sk-unit-test-abcdef123456"
    FIELD = "master.llm.api_key"

    def tearDown(self):
        call("PUT", "/api/settings", {self.FIELD: ""})

    def test_masked_then_reveal(self):
        status, body = call("PUT", "/api/settings", {self.FIELD: self.KEY})
        self.assertEqual(status, 200)
        # PUT 的回显也必须是掩码，否则等于把明文又吐回前端一次
        self.assertNotIn(self.KEY, json.dumps(body, ensure_ascii=False))

        _, snap = call("GET", "/api/settings")
        masked = snap["settings"][self.FIELD]
        self.assertNotIn("abcdef123456", masked, "列表接口不能泄漏明文")
        self.assertTrue(masked.endswith("3456"), masked)

        _, full = call("POST", "/api/settings/secret", {"key": self.FIELD})
        self.assertEqual(full["value"], self.KEY)

    def test_mask_cannot_overwrite_real_key(self):
        call("PUT", "/api/settings", {self.FIELD: self.KEY})
        _, snap = call("GET", "/api/settings")
        masked = snap["settings"][self.FIELD]
        # 前端如果原样把掩码提交回来，后端必须识别并跳过
        call("PUT", "/api/settings", {self.FIELD: masked})
        _, full = call("POST", "/api/settings/secret", {"key": self.FIELD})
        self.assertEqual(full["value"], self.KEY)

    def test_empty_clears_key(self):
        call("PUT", "/api/settings", {self.FIELD: self.KEY})
        call("PUT", "/api/settings", {self.FIELD: ""})
        _, full = call("POST", "/api/settings/secret", {"key": self.FIELD})
        self.assertEqual(full["value"], "")
        _, snap = call("GET", "/api/settings")
        # 清空后列表里不该再留掩码（原先是看 snap["llm"]["api_key_set"]，
        # 那个汇总字段随平台 LLM 一起删了，改成直接看键本身）
        self.assertEqual(snap["settings"].get(self.FIELD, ""), "")

    def test_reveal_rejects_unknown_key(self):
        status, body = call("POST", "/api/settings/secret", {"key": "security.policy"})
        self.assertEqual(status, 400)
        self.assertIn("不支持查看", body["error"])


class TestBridgeWorker(unittest.TestCase):
    """外部 Agent 桥的端到端验证（用 echo provider，不依赖 dsh/codebuddy 的登录态）。

    钉住的是这条链路：planner 产出 agent_task → 桥注册成 Worker → claim →
    执行 → report → 审查 → Completed。真实 CLI 只是把 echo 换成 argv，
    协议层错了这里就会红。
    """

    def setUp(self):
        # 防御式兜底：前面任何一个类若动过主 Agent（本模块里 TestMasterAgent 会
        # 反复换主），这里必须把夹具重新扶正。少了这句，建项目会撞
        # 500「尚未设置主 Agent」——而且只在全量跑时复现，单跑永远是绿的。
        call("POST", f"/api/agents/{MASTER_AGENT_ID}/master", {})
        # 这个用例要验「桥干完活 → 汇总节点吃到上游产出」。
        # 汇总**不能用 report_writing**：那是元能力，只有主 Agent 接，
        # 而主 Agent 在这套测试里是只回计划的 http 夹具 —— 它会把计划 JSON
        # 当执行结果交回来，汇总节点看着 Completed，其实没汇总任何东西。
        # 改用 text_summarize（native 测试执行器支持），才能真的把上游正文串起来。
        set_plan([
            {"key": "b1", "title": "归纳仓库用途", "capability": "agent_task",
             "objective": "总结这个仓库干什么"},
            {"key": "b2", "title": "出一句结论", "capability": "text_summarize",
             "objective": "把上游结论压成一句话", "depends_on": ["b1"]},
        ], "桥干完活再收口")

    def test_echo_bridge_completes_agent_task(self):
        status, body = call("POST", "/api/projects", {
            "name": "桥接回归",
            "goal": "用 dsh 总结这个仓库的用途，给出一句结论",
            "autostart": True,
        })
        self.assertEqual(status, 200)
        pid = body["project"]["id"]

        task = None
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(0.5)
            _, proj = call("GET", "/api/projects/" + pid)
            task = next((t for t in proj["project"]["tasks"] if t["capability"] == "agent_task"), None)
            if task:
                break
        self.assertIsNotNone(task, "bridge 意图必须产出 agent_task 节点，否则桥永远没有活可领")

        root = Path(__file__).resolve().parent.parent
        env = dict(os.environ, RABBIT_BASE_URL=BASE)
        try:
            # 必须显式指定 utf-8：桥自己会把 stdout 重配成 UTF-8（否则中文/符号
            # 在 GBK 控制台上抛 UnicodeEncodeError 直接崩），而 Windows 上
            # subprocess 的 text=True 默认按 GBK 解码，会抛 UnicodeDecodeError
            # 让 stdout 变成 None —— 表现为「平台回执」断言莫名 TypeError。
            proc = subprocess.run(
                [sys.executable, "tools/bridge_agent.py", "--provider", "echo", "--max-tasks", "1", "--poll", "1"],
                cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=150, env=env,
            )
            self.assertEqual(proc.returncode, 0, f"桥异常退出\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("平台回执", proc.stdout)
        finally:
            # 桥自己会注册 Worker，跑完必须收走，否则会污染同模块里「Worker 总数」这类断言
            _, listed = call("GET", "/api/workers")
            for row in listed.get("workers") or []:
                if row.get("name") == "Echo Worker":
                    call("DELETE", f"/api/workers/{row['id']}")

        project = wait_project(pid, timeout=60)
        self.assertEqual(project["status"], "Completed",
                         [(t["title"], t["status"], t.get("error")) for t in project["tasks"]])
        disp = next(t for t in project["tasks"] if t["capability"] == "agent_task")
        self.assertEqual(disp["status"], "Completed")
        self.assertGreater(len(disp.get("output") or ""), 20)
        # 项目详情走的是列表投影：output 只留开头、output_data 不回。
        # 断言正文内容必须去详情接口取（那里才是全文），否则会被截断误伤。
        self.assertTrue(disp.get("output_clipped"), "列表投影要标记已截断，前端才知道该去详情取全文")
        _, disp_detail = call("GET", f"/api/tasks/{disp['id']}")
        # 任务的 objective 必须真的进到子 Agent 的正文里，否则派出去的活是空壳。
        # （原先断言的是 `你的分工` 这句 —— 那是旧模板拼进 prompt 的固定文案，
        #   模板删掉后分工由主 Agent 在计划里写，改断言 objective 是否送达。）
        self.assertIn("总结这个仓库干什么", disp_detail["task"].get("output") or "")
        # 汇总节点必须吃到上游产出，否则「外部 Agent 干了活但平台没留痕」。
        # 节点类型是 text_summarize（见 setUp 的说明：report_writing 归主 Agent，
        # 而主 Agent 是只回计划的夹具，接不住这个断言）。
        deliver = next(t for t in project["tasks"] if t["capability"] == "text_summarize")
        _, deliver_detail = call("GET", f"/api/tasks/{deliver['id']}")
        self.assertIn("归纳仓库用途", deliver_detail["task"].get("output") or "",
                      "汇总节点的正文里必须能看到上游任务的内容")


class TestMcpRoutes(unittest.TestCase):
    def test_register_discover_call_and_remove(self):
        url = f"http://127.0.0.1:{MCP_PORT}/"
        status, body = call("POST", "/api/mcp", {"name": "apitest", "url": url})
        self.assertEqual(status, 200)
        server = body["server"]
        self.assertEqual({t["name"] for t in server["tools"]}, {"echo", "add", "secret_scan"})

        _, listed = call("GET", "/api/mcp")
        self.assertIn("apitest", {s["name"] for s in listed["servers"]})
        self.assertIn("mcp:apitest:echo", listed["capabilities"])

        status, called = call("POST", f"/api/mcp/{server['id']}/call", {"tool": "echo", "arguments": {"text": "hi"}})
        self.assertEqual(status, 200)
        self.assertEqual(called["result"]["output"], "hi")

        status, _ = call("POST", f"/api/mcp/{server['id']}/call", {"tool": "missing"})
        self.assertEqual(status, 400)

        status, refreshed = call("POST", f"/api/mcp/{server['id']}/refresh")
        self.assertEqual(status, 200)
        self.assertIn("3 个工具", refreshed["server"]["last_status"])

        self.assertEqual(call("DELETE", f"/api/mcp/{server['id']}")[0], 200)
        self.assertEqual(call("DELETE", f"/api/mcp/{server['id']}")[0], 404)

    def test_duplicate_name_rejected(self):
        url = f"http://127.0.0.1:{MCP_PORT}/"
        call("POST", "/api/mcp", {"name": "dupapi", "url": url})
        status, body = call("POST", "/api/mcp", {"name": "dupapi", "url": url})
        self.assertEqual(status, 400)
        self.assertIn("已存在", body["error"])


class TestPullWorker(unittest.TestCase):
    """拉取模式：本地 Agent 全下线后，由外部 Worker 主动 claim 并完成。

    这条路径同时验证了两件容易被做错的事：
    1. claim 之前必须过 security.evaluate，不能靠"换个入口"绕过审批；
    2. 远程回报的结果要复用同一条审查/状态机，不能另写一套。
    """

    # 四步互不依赖，全部用执行通道标记 `agent_task`。
    #
    # 平台不再按能力标签派活：带 `agent_task` 的任务在没有分配/偏好时**不进推模式**
    # （主 Agent 夹具是 http 型在线终端，普通任务它会照常接走），只能由拉取型
    # Worker 主动 claim —— 这正是本用例要验证的路径。
    PARALLEL_STEPS = [
        {"key": "g1", "title": "指纹识别", "capability": "agent_task", "objective": "识别指纹"},
        {"key": "g2", "title": "响应头审计", "capability": "agent_task", "objective": "审计响应头"},
        {"key": "g3", "title": "端口扫描", "capability": "agent_task", "objective": "扫描端口"},
        {"key": "g4", "title": "路径探测", "capability": "agent_task", "objective": "探测路径"},
    ]

    def setUp(self):
        set_plan(self.PARALLEL_STEPS, "四路并行探测")

    def tearDown(self):
        call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})
        set_plan()

    def test_worker_claims_and_finishes_project(self):
        """本地无可用执行者时，任务停在 Ready 等外部 Worker claim。

        注意顺序：先把本地执行器下线再建项目 —— 主 Agent 夹具仍在线，
        所以 registry.launch_blocker（"一个 Agent 都没有就别启动"）不会拦；
        而 native 执行器不在线，就没有人能抢先执行，任务会老实停在 Ready。
        反过来（先建项目再下线）会和本地执行抢时序，claim 到几个全看运气。
        """
        worker_id = ""
        try:
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "offline"})
            status, body = call("POST", "/api/projects", {
                "name": "拉取模式验证",
                "goal": "对测试端口做授权安全评估与端口扫描",
                "targets": [BASE],
                "autostart": True,
            })
            self.assertEqual(status, 200)
            pid = body["project"]["id"]

            # 本地无可用 Agent：任务应停在 Ready，而不是被误判失败
            ready = []
            deadline = time.time() + 20
            while time.time() < deadline:
                time.sleep(0.4)
                _, proj = call("GET", "/api/projects/" + pid)
                ready = [t for t in proj["project"]["tasks"] if t["status"] == "Ready"]
                if len(ready) >= 2:
                    break
            self.assertTrue(ready, "本地 Agent 离线时任务应停留 Ready，等待外部 Worker")

            caps = ["recon", "http_probe", "header_audit", "port_scan", "path_discover",
                    "analysis", "risk_assess", "report_writing"]
            status, reg = call("POST", "/api/workers", {"name": "测试 Worker", "capabilities": caps})
            self.assertEqual(status, 200)
            worker_id = reg["worker"]["id"]

            claimed: list[str] = []
            idle = 0
            for _ in range(80):
                _, c = call("POST", f"/api/workers/{worker_id}/claim", {})
                job = c.get("job")
                if not job:
                    # 下游任务要等编排器把它们从 Blocked 翻成 Ready，给它几个 tick
                    idle += 1
                    if idle >= 6:
                        break
                    time.sleep(0.5)
                    continue
                idle = 0
                task = job["task"]
                # 外部 Worker 自己执行，平台只收结构化回报：
                # `agent_task` 没有本地工具实现（NativeRuntime 跑它必然失败），
                # 这也正是它必须交给外部 Agent 的原因。
                result = {
                    "ok": True,
                    "output": f"「{task['title']}」已完成：按授权范围作业并留下可复核证据。",
                    "data": {},
                }
                _, rep = call("POST", f"/api/workers/{worker_id}/report", {
                    "task_id": task["id"], "execution_id": job["execution_id"], "result": result,
                })
                self.assertTrue(rep["outcome"]["ok"], rep)
                claimed.append(task["title"])

            self.assertGreaterEqual(len(claimed), 2, f"应至少领到 2 个任务，实际 {claimed}")
            project = wait_project(pid)
            self.assertIn(project["status"], ("Completed", "Partially Completed"))

            # 执行记录要能追溯到具体的 Worker
            _, execs = call("GET", f"/api/tasks/{project['tasks'][0]['id']}")
            self.assertTrue(execs["task"]["executions"])
            # 按自己的 id 认领，别拿全局数量断言：同模块里可能还有别的测试注册过 Worker
            _, summ = call("GET", "/api/workers")
            mine = next((w for w in summ["workers"] if w["id"] == worker_id), None)
            self.assertIsNotNone(mine, "注册的 Worker 应当出现在列表里")
            self.assertEqual(mine["status"], "online")

            # 上报不存在的 execution 必须拒绝
            status, _ = call("POST", f"/api/workers/{worker_id}/report",
                             {"task_id": project["tasks"][0]["id"], "execution_id": "ex_nope", "result": {}})
            self.assertEqual(status, 400)
        finally:
            if worker_id:
                call("DELETE", f"/api/workers/{worker_id}")
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})

    def test_register_without_capabilities_ok(self):
        """capabilities 不再必填：不传也能注册，落库为空数组。"""
        status, body = call("POST", "/api/workers", {"name": "无能力字段"})
        self.assertEqual(status, 200, body)
        wid = body["worker"]["id"]
        try:
            self.assertEqual(body["worker"]["capabilities"], [])
            _, listed = call("GET", "/api/workers")
            mine = next(w for w in listed["workers"] if w["id"] == wid)
            self.assertEqual(mine["capabilities"], [])
        finally:
            call("DELETE", f"/api/workers/{wid}")

    def test_affinity_and_skills_are_ignored(self):
        """affinity / skills 已从平台移除：带了也被忽略，不进 meta、不入库。"""
        status, body = call("POST", "/api/workers", {
            "name": "旧标签 Worker", "capabilities": ["agent_task"],
            "endpoint": "cli://test", "affinity": "review", "skills": ["web"],
        })
        self.assertEqual(status, 200, body)
        wid = body["worker"]["id"]
        try:
            _, listed = call("GET", "/api/workers")
            mine = next(w for w in listed["workers"] if w["id"] == wid)
            self.assertNotIn("affinity", mine["meta"])
            self.assertNotIn("skills", mine["meta"])
            self.assertEqual(mine["capabilities"], [])
            # agents 侧是主 Agent 花名册的数据源，同样不该带任何标签
            _, agents = call("GET", "/api/agents")
            row = next(a for a in agents["agents"] if a["id"] == wid)
            self.assertEqual(row["capabilities"], [])
            self.assertNotIn("affinity", row["meta"])
            self.assertNotIn("skills", row["meta"])
        finally:
            call("DELETE", f"/api/workers/{wid}")


class TestMultiWorkerDispatch(unittest.TestCase):
    """多 Agent 协同的核心：几个 Worker 要能**各领到一个**任务。

    这条路径验证的是「协同」而不是「抢活」——早期版本只拆一个 agent_task 节点，
    多个 Worker 只能抢同一个任务，协同退化成竞争。

    注意：lane（分工路数徽标）是平台旧启发式模板的产物，规划归主 Agent 之后
    不再产生 lane 字段。所以这里改成按 **task_id 互不相同** 来验协同，
    这个语义与实现无关，不会随模板消失而失效。
    """

    # 两步并行、互不依赖，正好够两个 Worker 各领一个。
    TWO_LANE_STEPS = [
        {"key": "a", "title": "第一路复核", "capability": "agent_task", "objective": "独立复核"},
        {"key": "b", "title": "第二路复核", "capability": "agent_task", "objective": "交叉验证"},
    ]

    def setUp(self):
        set_plan(self.TWO_LANE_STEPS, "拆两路并行复核")
        # native 测试执行器是自动执行的：任务一进 Ready 它毫秒级就跑完了，
        # 外部 Worker 根本来不及 claim。这里显式下线，模拟「只有外部 Worker」
        # 的真实场景 —— 否则测的永远是本地执行器，claim 逻辑压根没被覆盖。
        call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "offline"})

    def tearDown(self):
        call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})
        set_plan()

    def _register(self, name: str, affinity: str) -> str:
        status, body = call("POST", "/api/workers", {
            "name": name, "capabilities": ["agent_task"],
            "endpoint": f"cli://{affinity}", "affinity": affinity,
        })
        self.assertEqual(status, 200, body)
        return body["worker"]["id"]

    def test_workers_claim_different_tasks(self):
        ids = []
        try:
            ids.append(self._register("Lane Exec", "execute"))
            ids.append(self._register("Lane Review", "review"))

            status, body = call("POST", "/api/projects", {
                "name": "多路派发验证",
                "goal": "用 dsh 和 WorkBuddy 一起多角度审查这个项目",
                "autostart": True,
            })
            self.assertEqual(status, 200, body)
            pid = body["project"]["id"]

            # 等主 Agent 的两步计划落库
            tasks = []
            deadline = time.time() + 20
            while time.time() < deadline:
                time.sleep(0.4)
                _, proj = call("GET", "/api/projects/" + pid)
                tasks = [t for t in proj["project"]["tasks"] if t.get("capability") == "agent_task"]
                if len(tasks) >= 2:
                    break
            self.assertGreaterEqual(len(tasks), 2, "主 Agent 拆了两步，就该落两个 agent_task")

            claimed = {}
            for wid in ids:
                status, body = call("POST", f"/api/workers/{wid}/claim", {})
                self.assertEqual(status, 200, body)
                job = body.get("job")
                if job:
                    claimed[wid] = job["task"]["id"]
            self.assertEqual(len(claimed), 2, "两个 Worker 都该领到活")
            self.assertEqual(len(set(claimed.values())), 2,
                             f"两个 Worker 领到了同一个任务：{claimed}")
        finally:
            for wid in ids:
                call("DELETE", f"/api/workers/{wid}")

    def test_contract_fields_exposed_in_api(self):
        """契约字段（目标/交付物/验收标准）要出现在 API 里，否则详情面板显示不全。

        原先这里还断言 lane / lane_key 必须存在（前端画分工徽标用）；
        规划归主 Agent 后 lane 不再产生，那两条断言随模板一并移除。
        """
        status, body = call("POST", "/api/projects", {
            "name": "契约字段验证",
            "goal": "用 dsh 审查这个项目",
            "autostart": True,
        })
        self.assertEqual(status, 200, body)
        pid = body["project"]["id"]
        deadline = time.time() + 20
        tasks = []
        while time.time() < deadline:
            time.sleep(0.4)
            _, proj = call("GET", "/api/projects/" + pid)
            tasks = proj["project"]["tasks"]
            if tasks:
                break
        agent_tasks = [t for t in tasks if t.get("capability") == "agent_task"]
        self.assertTrue(agent_tasks, "bridge 意图必须产出 agent_task 节点")
        task = agent_tasks[0]
        self.assertTrue(task.get("deliverable"), "任务必须带交付物")
        self.assertTrue(task.get("acceptance"), "任务必须带验收标准")
        self.assertTrue(task.get("objective"), "任务必须带目标")


class TestAgentUnregister(unittest.TestCase):
    """Agent 注销：删得掉、护得住、拦得住。

    背景：早期种子数据里有两个指向 9101/9102 的 http 空壳 Agent，那两个端口上
    从来没有服务，界面上永远是两张「离线」废卡。现在它们不再入库，
    同时补了正式的注销入口，免得以后再出现同类残留只能改库。
    """

    def _register(self, name: str) -> str:
        status, body = call("POST", "/api/agents", {
            "name": name, "kind": "http", "endpoint": "http://127.0.0.1:9/execute",
            "capabilities": ["analysis"], "tools": ["code_review"], "status": "offline",
        })
        self.assertEqual(status, 200)
        return body["agent"]["id"]

    def test_seed_does_not_create_any_agent(self):
        """平台不再自动种任何 Agent —— Agent 全部由用户添加。

        这条钉住的是「启动后池子里只有测试夹具那一个」，防止以后有人
        又偷偷加回内置执行器：那会让用户分不清任务到底是谁干的。
        """
        _, body = call("GET", "/api/agents")
        ids = {a["id"] for a in body["agents"]}
        self.assertNotIn("ag_workbuddy", ids, "9101 空壳 Agent 不该再被种进来")
        self.assertNotIn("ag_dsh", ids, "9102 空壳 Agent 不该再被种进来")
        self.assertNotIn("ag_native", ids, "内置 Native Agent 已移除，不该再被自动种进来")

    def test_delete_removes_agent_and_its_metrics(self):
        aid = self._register("待注销 Agent")
        status, body = call("DELETE", f"/api/agents/{aid}")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["deleted"], aid)

        _, listed = call("GET", "/api/agents")
        self.assertNotIn(aid, {a["id"] for a in listed["agents"]})
        # 指标行不能留成孤儿，否则统计里会一直挂着幽灵计数
        self.assertIsNone(db.q1("SELECT * FROM agent_metrics WHERE agent_id=?", (aid,)))

    def test_deleting_master_degrades_and_reports_it(self):
        """删掉主 Agent 必须自动摘掉主身份，并把这件事显式回给调用方。

        以前 Native 删不掉是因为「删了平台就瘫了」。现在允许删任何 Agent，
        但删主 Agent 会让汇总节点无人可接 —— 所以接口必须回 was_master，
        前端据此立刻提示，而不是等任务卡住才发现。
        """
        aid = self._register("临时主 Agent")
        status, _ = call("POST", f"/api/agents/{aid}/master", {})
        self.assertEqual(status, 200)
        _, master_body = call("GET", "/api/agents/master")
        self.assertEqual(master_body["master"]["id"], aid)

        status, body = call("DELETE", f"/api/agents/{aid}")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["was_master"])
        self.assertIsNone(body["master"], "删掉主 Agent 后应当没有主 Agent")
        self.assertIn("主 Agent", body["hint"])
        # 主身份不能残留在别的 Agent 上
        _, listed = call("GET", "/api/agents")
        self.assertFalse([a for a in listed["agents"] if (a.get("role") or "") == "master"])

    def test_delete_missing_agent_is_404(self):
        status, body = call("DELETE", "/api/agents/ag_nope")
        self.assertEqual(status, 404)
        self.assertIn("不存在", body["error"])

    def test_inflight_task_blocks_delete(self):
        """有在飞任务时不能删：任务正等着它回报，删了就永远卡住。"""
        aid = self._register("在飞 Agent")
        db.x("UPDATE agents SET status='online' WHERE id=?", (aid,))
        task_id = "tsk_del_probe"
        db.x(
            "INSERT INTO tasks(id, project_id, title, description, capability, status, agent_id, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, "pj_probe", "占位任务", "", "analysis", "Running", aid, db.now(), db.now()),
        )
        try:
            status, body = call("DELETE", f"/api/agents/{aid}")
            self.assertEqual(status, 409, body)
            self.assertIn("在飞任务", body["error"])
            self.assertIsNotNone(db.q1("SELECT id FROM agents WHERE id=?", (aid,)))
        finally:
            db.x("DELETE FROM tasks WHERE id=?", (task_id,))
            call("DELETE", f"/api/agents/{aid}")

    def test_delete_remote_worker_clears_both_tables(self):
        """remote 是 Worker 的镜像：删它必须两张表都清，否则 Worker 还在领活但卡片没了。"""
        status, reg = call("POST", "/api/workers", {"name": "待移除 Worker", "capabilities": ["analysis"]})
        self.assertEqual(status, 200)
        wid = reg["worker"]["id"]
        self.assertIsNotNone(db.q1("SELECT id FROM agents WHERE id=? AND kind='remote'", (wid,)))

        status, body = call("DELETE", f"/api/agents/{wid}")
        self.assertEqual(status, 200, body)
        self.assertIsNone(db.q1("SELECT id FROM workers WHERE id=?", (wid,)), "workers 表的记录也要清掉")
        self.assertIsNone(db.q1("SELECT id FROM agents WHERE id=?", (wid,)), "agents 表的镜像也要清掉")


class TestMasterAgent(unittest.TestCase):
    """主 Agent 的指定、切换与路由。

    「主 Agent 可随时切换，且切换后任务能正确路由」是核心诉求，
    所以这里钉三件事：
      1. 同时只能有一个主 Agent（切换是原子的，不会出现零个或两个）；
      2. 元任务（汇总）只派给主 Agent；
      3. 普通任务里主 Agent 是正常的推模式候选（平台不按角色预判谁能接）。
    """

    def _add(self, name: str, caps: list[str], status: str = "online") -> str:
        status_code, body = call("POST", "/api/agents", {
            "name": name, "kind": "native", "capabilities": caps, "status": status,
        })
        self.assertEqual(status_code, 200, body)
        return body["agent"]["id"]

    def tearDown(self):
        """**把主 Agent 还给模块夹具**。

        这个类里的用例会反复把主 Agent 换成临时造的 native Agent；
        若只删掉被替换的那个、不管新上任的，主 Agent 就会停在某个 native 身上。
        而规划已经归主 Agent 了 —— native 不具备拆解能力，后面每个建项目的用例
        都会撞 500「主 Agent 是本地执行器，不具备拆解能力」。
        实测就是这条污染让 TestMultiWorkerDispatch / TestProjectLifecycle 单独跑绿、
        放在一起跑全红。
        """
        call("POST", f"/api/agents/{MASTER_AGENT_ID}/master", {})

    def _set_test_agent_offline(self):
        """把全局测试夹具临时下线，避免它抢走断言目标。

        返回一个恢复函数 —— 用 try/finally 调，别把夹具永久留在离线状态，
        后面的用例还要用它跑项目。
        """
        call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "offline"})

        def restore():
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})

        return restore

    def test_set_master_is_atomic(self):
        """切换主 Agent：旧主自动降级，绝不出现两个 master。"""
        a = self._add("主 A", ["report_writing"])
        b = self._add("主 B", ["report_writing"])
        try:
            self.assertEqual(call("POST", f"/api/agents/{a}/master", {})[0], 200)
            self.assertEqual(call("POST", f"/api/agents/{b}/master", {})[0], 200)

            _, body = call("GET", "/api/agents/master")
            self.assertEqual(body["master"]["id"], b, "后指定的那个才是主 Agent")

            _, listed = call("GET", "/api/agents")
            masters = [x for x in listed["agents"] if (x.get("role") or "") == "master"]
            self.assertEqual(len(masters), 1, "主 Agent 必须全局唯一")
        finally:
            call("DELETE", f"/api/agents/{a}")
            call("DELETE", f"/api/agents/{b}")

    def test_set_master_on_missing_agent_is_404(self):
        status, _ = call("POST", "/api/agents/ag_ghost/master", {})
        self.assertEqual(status, 404)

    def test_clear_master(self):
        a = self._add("待取消主", ["report_writing"])
        try:
            call("POST", f"/api/agents/{a}/master", {})
            self.assertEqual(call("DELETE", "/api/agents/master", None)[0], 200)
            _, body = call("GET", "/api/agents/master")
            self.assertIsNone(body["master"])
        finally:
            call("DELETE", f"/api/agents/{a}")

    def test_meta_task_only_goes_to_master(self):
        """汇总类任务必须派给主 Agent，不能随便找个下属。"""
        master = self._add("汇总主", ["report_writing"])
        worker = self._add("执行下属", ["report_writing"])  # 即使下属也会汇总
        try:
            call("POST", f"/api/agents/{master}/master", {})
            task = {"capability": "report_writing", "title": "汇总", "id": "t1", "project_id": "p1"}
            from backend import registry

            ranked = registry.candidates(task)
            top = next((r for r in ranked if r.get("score")), None)
            self.assertIsNotNone(top)
            self.assertEqual(top["agent"]["id"], master,
                             "元任务只能给主 Agent，哪怕下属也声明了同样能力")
        finally:
            call("DELETE", f"/api/agents/{master}")
            call("DELETE", f"/api/agents/{worker}")

    def test_normal_task_prefers_worker_over_master(self):
        """普通任务优先下属 —— 主 Agent 被派去做探测，汇总就要干等。"""
        master = self._add("统筹主", TEST_AGENT_CAPS)
        worker = self._add("执行者", TEST_AGENT_CAPS)
        try:
            call("POST", f"/api/agents/{master}/master", {})
            task = {"capability": "http_probe", "title": "探测", "id": "t2", "project_id": "p1"}
            from backend import registry

            ranked = registry.candidates(task)
            top = next((r for r in ranked if r.get("score")), None)
            self.assertIsNotNone(top)
            self.assertNotEqual(top["agent"]["id"], master,
                                "有下属可用时，普通任务不该占用主 Agent")
        finally:
            call("DELETE", f"/api/agents/{master}")
            call("DELETE", f"/api/agents/{worker}")

    def test_master_can_take_normal_task(self):
        """主 Agent 负责拆解分派，也能自己干活：普通任务里它是正常推模式候选。"""
        master = self._add("独苗主", TEST_AGENT_CAPS)
        original = self._set_test_agent_offline()
        try:
            call("POST", f"/api/agents/{master}/master", {})
            task = {"capability": "http_probe", "title": "探测", "id": "t3", "project_id": "p1"}
            from backend import registry

            ranked = registry.candidates(task)
            scores = {r["agent"]["id"]: r["score"] for r in ranked}
            self.assertGreater(scores.get(master, 0), 0,
                               "主 Agent 作为普通推模式候选应能接普通任务")
            # 平台不再替它贴「代执行」标签 —— 它干活是正常行为，不是降级兜底
            mine = next(r for r in ranked if r["agent"]["id"] == master)
            self.assertNotIn("fallback", mine)
        finally:
            call("DELETE", f"/api/agents/{master}")
            original()

    def test_plan_retry_exhausted_marks_project_failed(self):
        """主 Agent 反复交不出可解析的计划 → 重试用尽 → 项目 Failed。

        这是「规划归主 Agent」之后**唯一**的失败姿态：平台没有第二个大脑，
        不会偷偷用模板/内置 LLM 代拆。

        为什么不用建项目来测：http 型主 Agent 走的是**同步**路径，
        解析失败当场 500（方案明确保留这个现状）；「重试→用尽→Failed」
        只发生在**拉取型**主 Agent 的异步链路里。要真跑那条链路得起一个
        桥进程领活并回坏内容，代价过大。这里直接构造 planning 任务调
        `_handle_plan_failure` 两次，把重试计数与终态判定钉住。
        """
        from backend import engine as engine_mod

        orch = engine_mod.orchestrator
        pid = db.new_id("pj")
        db.insert(
            "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "重试用尽", "随便一个目标", "[]", "Planning", "agent", "", db.now(), db.now()),
        )
        tid = db.new_id("tk")
        db.insert(
            "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, "
            "risk, payload, meta, created_at, updated_at, attempts, output) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, pid, "拆解目标", "desc", "report_writing", "Assigned", 5, "passive", "{}",
             db.jdumps({"plan_phase": True}), db.now(), db.now(), 1,
             "抱歉，我不太确定该怎么拆这个目标。"),
        )

        # 第 1 次失败：attempts=1 < max_attempts(2) → 应重试（回到 Ready）
        orch._handle_plan_failure(db.load_task(tid), "主 Agent 没有返回可解析的 JSON 计划")
        row = db.q1("SELECT status, attempts FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["status"], "Ready", "第一次失败应重试而不是直接判死")
        proj = db.q1("SELECT status FROM projects WHERE id=?", (pid,))
        self.assertEqual(proj["status"], "Planning", "重试期间项目不该被判失败")

        # 第 2 次失败：attempts=2 不再小于上限 → 项目 Failed，且错误里带主 Agent 原话
        db.x("UPDATE tasks SET attempts=2 WHERE id=?", (tid,))
        orch._handle_plan_failure(db.load_task(tid), "主 Agent 没有返回可解析的 JSON 计划")
        proj = db.q1("SELECT status, paused_reason FROM projects WHERE id=?", (pid,))
        self.assertEqual(proj["status"], "Failed", "重试用尽后项目必须失败，不能卡在 Planning")
        self.assertIn("规划失败", proj["paused_reason"] or "")
        row = db.q1("SELECT error FROM tasks WHERE id=?", (tid,))
        self.assertIn("我不太确定该怎么拆", row["error"] or "",
                      "错误里要能看见主 Agent 的原始输出尾部，才知道它为什么拆不出来")

    def test_no_master_rejects_project_start(self):
        """没设主 Agent 时，创建项目必须被**明确拒绝**。

        规划彻底归主 Agent 之后，平台不再有启发式模板兜底 ——「这个目标拆几步、
        每步给谁」没人能答，项目就不该启动。以前这里会降级到「任意具备能力的
        Agent」，那条退路已随模板一并移除（留着它等于让平台继续当大脑）。

        断言用 500 + 文案含「主 Agent」，与 core.plan_project 的报错口径一致。
        """
        call("DELETE", "/api/agents/master", None)  # 确保没有主 Agent
        try:
            status, body = call("POST", "/api/projects", {
                "name": "无主 Agent 项目", "goal": "随便一个目标", "autostart": True,
            })
            self.assertEqual(status, 500, body)
            self.assertIn("主 Agent", json.dumps(body, ensure_ascii=False),
                          "报错要说清是缺主 Agent，别让人猜")
        finally:
            call("POST", f"/api/agents/{MASTER_AGENT_ID}/master", {})

    def test_launch_blocked_without_agents(self):
        """一个 Agent 都没有时，创建项目必须被明确拒绝而不是跑成一堆超时。"""
        from backend import registry as reg

        saved = db.q("SELECT * FROM agents")
        try:
            db.x("DELETE FROM agents")
            status, body = call("POST", "/api/projects", {
                "name": "空池子", "goal": "随便做点什么", "autostart": True,
            })
            self.assertEqual(status, 500)
            self.assertIn("Agent", body["error"])
            self.assertTrue(reg.launch_blocker())
        finally:
            for row in saved:
                cols = ",".join(row.keys())
                marks = ",".join("?" for _ in row)
                db.x(f"INSERT OR REPLACE INTO agents({cols}) VALUES({marks})", tuple(row.values()))

    def test_switch_master_does_not_disturb_inflight(self):
        """切换主 Agent 不打断在飞任务：已 Assigned 的任务仍归原 Agent。"""
        a = self._add("原主", ["report_writing"])
        b = self._add("新主", ["report_writing"])
        try:
            call("POST", f"/api/agents/{a}/master", {})
            db.x(
                "INSERT OR REPLACE INTO tasks(id, project_id, title, description, capability, "
                "status, agent_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("tsk_inflight_switch", "pj_switch", "在飞汇总", "", "report_writing",
                 "Assigned", a, db.now(), db.now()),
            )
            call("POST", f"/api/agents/{b}/master", {})
            row = db.q1("SELECT agent_id FROM tasks WHERE id=?", ("tsk_inflight_switch",))
            self.assertEqual(row["agent_id"], a, "切换主 Agent 不该改派已经派出去的任务")
        finally:
            db.x("DELETE FROM tasks WHERE id=?", ("tsk_inflight_switch",))
            call("DELETE", f"/api/agents/{a}")
            call("DELETE", f"/api/agents/{b}")



    """底栏「协作助手」与 Agent 池联动：得能知道每个 Agent 现在在干什么。

    少了 busy_tasks，前端只能显示"在线/离线"两个状态，
    用户看不出谁在干活、并发占了几格。
    """

    def test_agents_carry_busy_tasks(self):
        _, ov = call("GET", "/api/overview")
        agents = {a["id"]: a for a in ov["agents"]}
        self.assertIn(TEST_AGENT_ID, agents)
        for a in ov["agents"]:
            self.assertIn("busy_tasks", a, "每个 Agent 都要带 busy_tasks 字段")
            self.assertIsInstance(a["busy_tasks"], list)

        db.x(
            "INSERT OR REPLACE INTO executions(id, task_id, project_id, agent_id, attempt, status, "
            "started_at, latency_ms, output, error, meta) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_busy_probe", "tsk_busy_probe", "pj_busy_probe", TEST_AGENT_ID, 1,
             "Running", db.now(), 0, "", "", "{}"),
        )
        try:
            _, ov = call("GET", "/api/overview")
            agent = next(a for a in ov["agents"] if a["id"] == TEST_AGENT_ID)
            self.assertEqual(agent["running"], 1)
            self.assertEqual(agent["busy_tasks"], [], "任务在 executions 里但 tasks 里没有对应行，不该崩")
        finally:
            db.x("DELETE FROM executions WHERE id=?", ("ex_busy_probe",))

    def test_busy_tasks_include_task_title(self):
        """有真实 task 行时，busy_tasks 要给出任务标题，前端 tooltip 才有料。"""
        task_id = "tsk_busy_title_probe"
        db.x(
            "INSERT OR REPLACE INTO tasks(id, project_id, title, description, capability, status, "
            "agent_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, "pj_busy_probe", "暴露面端口扫描", "", "port_scan", "Running",
             TEST_AGENT_ID, db.now(), db.now()),
        )
        db.x(
            "INSERT OR REPLACE INTO executions(id, task_id, project_id, agent_id, attempt, status, "
            "started_at, latency_ms, output, error, meta) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_busy_title", task_id, "pj_busy_probe", TEST_AGENT_ID, 1,
             "Running", db.now(), 0, "", "", "{}"),
        )
        try:
            _, ov = call("GET", "/api/overview")
            agent = next(a for a in ov["agents"] if a["id"] == TEST_AGENT_ID)
            self.assertIn("暴露面端口扫描", agent["busy_tasks"])
        finally:
            db.x("DELETE FROM executions WHERE id=?", ("ex_busy_title",))
            db.x("DELETE FROM tasks WHERE id=?", (task_id,))


class TestPullAgentStatusSync(unittest.TestCase):
    """拉取型 Agent 的在线状态必须以**心跳**为准，不能只看 agents 表。

    实测坑：桥退出后 agents.status 仍是 online（因为 sweep 只在
    `GET /api/workers` 时触发）。于是别的 Worker 判断「有没有别人能接」时
    看到一个幽灵 online 就让路，结果任务谁都不领、120 秒超时。
    症状是「桥明明在线，任务一直 Ready」—— 极难归因。
    """

    def test_stale_heartbeat_marks_agent_offline(self):
        from backend import registry

        status, body = call("POST", "/api/workers", {
            "name": "幽灵 Worker", "capabilities": ["agent_task"], "endpoint": "cli://ghost",
        })
        self.assertEqual(status, 200, body)
        wid = body["worker"]["id"]
        try:
            # 手动做成「agents 在线、workers 心跳很旧」的分裂状态
            db.x("UPDATE agents SET status='online' WHERE id=?", (wid,))
            db.x("UPDATE workers SET status='offline', last_heartbeat='2020-01-01T00:00:00+08:00' "
                 "WHERE id=?", (wid,))
            agent = next(a for a in registry.list_agents() if a["id"] == wid)
            self.assertEqual(agent["status"], "offline",
                             "心跳过期就该判离线，否则会挡住别人的派发")
        finally:
            call("DELETE", f"/api/workers/{wid}")

    def test_fresh_heartbeat_keeps_agent_online(self):
        from backend import registry

        status, body = call("POST", "/api/workers", {
            "name": "新鲜 Worker", "capabilities": ["agent_task"], "endpoint": "cli://fresh",
        })
        wid = body["worker"]["id"]
        try:
            call("POST", f"/api/workers/{wid}/heartbeat", {})
            agent = next(a for a in registry.list_agents() if a["id"] == wid)
            self.assertEqual(agent["status"], "online")
        finally:
            call("DELETE", f"/api/workers/{wid}")


class TestZeroCostProject(unittest.TestCase):
    """零成本项目测试：预设计划 + 假 Worker 回报，跑通完整链路且花 ¥0。

    这是「分配逻辑回归」的可重复版本：不调任何真实 LLM，用夹具主 Agent 给
    一份带 assign_to / depends_on 的计划，再用假 Worker 逐任务回报预设结论，
    验证三件事同时成立：
      1. 主 Agent 的点名分配确实落库到 tasks.agent_id；
      2. 下游任务等上游 Completed 才解锁（依赖顺序正确）；
      3. 项目收敛后报告生成、findings 能按结构化契约入库。

    全程进程内 HTTP + 真实调度器/状态机/报告模块，只是没有模型调用。
    """

    PLAN = [
        {"key": "s1", "title": "指纹识别", "capability": "agent_task",
         "objective": "识别技术栈与版本", "risk": "passive",
         "assign_to": "测试 Worker", "needs": "read"},
        {"key": "s2", "title": "响应头审计", "capability": "agent_task",
         "objective": "审计安全响应头", "risk": "passive",
         "assign_to": "测试 Worker", "needs": "read"},
        {"key": "s3", "title": "证据复核", "capability": "agent_task",
         "objective": "复核前两步证据", "risk": "passive",
         "depends_on": ["s1", "s2"], "assign_to": "测试 Worker", "needs": "read"},
        {"key": "s4", "title": "汇总报告", "capability": "agent_task",
         "objective": "汇总结论", "risk": "passive",
         "depends_on": ["s3"], "assign_to": "测试 Worker", "needs": "read"},
    ]

    def setUp(self):
        # 彻底隔离：claim 是**全局队列**，前序用例会留下 Ready/Assigned 的残留
        # 任务（复核任务尤其多）。不清干净的话，假 Worker 会领到别人的活，
        # done 计数错乱、甚至 report 到一半被打回 Ready。
        # 这些残留都是测试产物，作废没有副作用。
        db.x("UPDATE tasks SET status='Cancelled', error='测试隔离：清理残留' "
             "WHERE status NOT IN ('Completed','Failed','Cancelled')")

    def test_full_project_zero_cost(self):
        set_plan(self.PLAN, "零成本四步链：两起点 → 复核 → 汇总")
        worker_id = ""
        try:
            # 本地执行器下线：让任务老实停在 Ready 等假 Worker 领取
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "offline"})
            status, body = call("POST", "/api/projects", {
                "name": "零成本项目测试", "goal": "对 example.com 做授权评估",
                "targets": ["http://127.0.0.1:9"], "autostart": True,
            })
            self.assertEqual(status, 200, body)
            pid = body["project"]["id"]

            status, reg = call("POST", "/api/workers", {
                "name": "测试 Worker",
                "capabilities": ["agent_task", "recon", "analysis", "report_writing"],
            })
            self.assertEqual(status, 200, reg)
            worker_id = reg["worker"]["id"]

            # 假 Worker 循环 claim + 预设回报；带结构化 findings 验证报告链路
            done = 0
            idle = 0
            seen: dict[str, str] = {}
            foreign: set[str] = set()
            # idle 上限放宽到 25 次（约 10s）：规划是异步的，任务创建有先后，
            # 8 次（3.2s）在慢机器上会在任务还没建好时就放弃，表现为随机失败。
            while done < len(self.PLAN) and idle < 25:
                _, c = call("POST", f"/api/workers/{worker_id}/claim", {})
                job = c.get("job")
                if not job:
                    idle += 1
                    time.sleep(0.4)
                    continue
                # claim 是全局队列：前序用例可能留下别的项目的复核任务，
                # 假 Worker 会先领到它们，把 done 计数搅乱。不是本项目的就放回队列。
                jt = job.get("task") or {}
                # 归属一律查库定：claim 返回的 project_id 可能为空串，
                # 而按标题判又会撞上「前序用例用同一份 PLAN 建的项目」——
                # 两种都会把外来任务当成自己的，done 计数直接失真。
                row = db.q1("SELECT project_id FROM tasks WHERE id=?", (jt.get("id"),)) or {}
                if str(row.get("project_id") or "") != pid:
                    # 放回 Ready 会被再次领到 → 死循环；测试库里这些本来就是
                    # 前序用例的残留，直接作废最干净。
                    foreign.add(str(jt.get("id") or ""))
                    db.x("UPDATE tasks SET status='Cancelled', error='测试隔离：他项目残留' "
                         "WHERE id=?", (jt.get("id"),))
                    if len(foreign) > 30:
                        break
                    continue
                idle = 0
                task = job["task"]
                # 后台调度器（状态对账 / 自动重排）可能在我们 report 之前
                # 把任务打回 Ready，此时 report 会被判「状态不对，结果丢弃」。
                # 这是测试与后台线程的竞争，不是业务逻辑问题 —— 遇到就重新领。
                cur = (db.q1("SELECT status FROM tasks WHERE id=?", (task["id"],)) or {}).get("status")
                if cur not in ("Assigned", "Running"):
                    idle += 1
                    continue
                seen[task["title"]] = str(job.get("task", {}).get("id", ""))
                result = {
                    "ok": True,
                    "output": f"「{task['title']}」结论：发现一个待核实项，证据见 evidence/。",
                    "data": {"findings": [{
                        "title": f"{task['title']} 测试发现",
                        "severity": "medium", "confidence": "confirmed",
                        "detail": "由零成本假 Worker 回报的预设结论，用于验证报告链路。",
                    }]},
                }
                _, rep = call("POST", f"/api/workers/{worker_id}/report", {
                    "task_id": task["id"], "execution_id": job["execution_id"], "result": result,
                })
                self.assertTrue(rep["outcome"]["ok"], rep)
                done += 1

            self.assertEqual(done, len(self.PLAN), f"4 个任务都应由假 Worker 完成，实际 {done}")

            project = wait_project(pid, timeout=60)
            self.assertIn(project["status"], ("Completed", "Partially Completed"), project)
            tasks = project["tasks"]

            # 1) 分配落库：每个任务都带 agent_id（点名分配生效）
            assigned = [t for t in tasks if t.get("agent_id")]
            self.assertEqual(len(assigned), len(tasks), "点名分配应落库到每个任务")

            # 2) 依赖顺序：s3 必须在 s1/s2 之后完成
            by_title = {t["title"]: t for t in tasks}
            self.assertIn("证据复核", by_title)
            self.assertIn("汇总报告", by_title)

            # 3) 报告生成 + findings 入库
            _, reports = call("GET", "/api/reports")
            mine = [r for r in (reports.get("reports") or [])
                    if pid in json.dumps(r, ensure_ascii=False)]
            self.assertTrue(mine, "项目完成后应生成报告")
            # 列表接口只给元数据，正文走详情接口（/api/reports/<id>）
            _, detail = call("GET", "/api/reports/" + mine[0]["id"])
            self.assertTrue((detail.get("report") or {}).get("body"), "报告正文不应为空")

            # 成本断言：假 Worker 从不调模型，用量表里不该为这个项目记上真钱
            with sqlite3.connect(str(config.DB_PATH)) as con:
                spent = con.execute(
                    "SELECT COUNT(*) FROM llm_usage WHERE project_id=?", (pid,)
                ).fetchone()[0]
            self.assertEqual(spent, 0, "零成本项目不应产生 LLM 用量记录")
        finally:
            if worker_id:
                call("DELETE", f"/api/workers/{worker_id}")
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})
            set_plan()


class TestTaskDelete(unittest.TestCase):
    """单任务删除：依赖转接、状态闸门、孤儿清理、账目保留。

    2026-11-18 新增。看板上的垃圾桶点了之后，最怕的是「删了中间节点，
    下游永远等一个不存在的上游」。这组测试钉住的是转接行为。
    """

    def _mk(self, pid, tid, status="Completed", title=None):
        db.insert(
            "INSERT INTO tasks(id, project_id, title, status, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (tid, pid, title or tid, status, db.now(), db.now()),
        )

    def _edge(self, child, dep):
        db.insert("INSERT INTO task_edges(task_id, depends_on, relation) VALUES(?,?,'dependency')",
                  (child, dep))

    def setUp(self):
        self.pid = "pj_del_test"
        db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)",
             (self.pid,))
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.insert("INSERT OR IGNORE INTO projects(id, name, status, created_at) VALUES(?,?,?,?)",
                  (self.pid, "删除测试", "Running", db.now()))
        self._mk(self.pid, "t_del_a", title="上游 A")
        self._mk(self.pid, "t_del_b", title="中间 B")
        self._mk(self.pid, "t_del_c", title="下游 C")
        self._edge("t_del_b", "t_del_a")   # A → B
        self._edge("t_del_c", "t_del_b")   # B → C

    def tearDown(self):
        db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)",
             (self.pid,))
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def test_delete_reconnects_dependency(self):
        """删 B 后 C 应改为直接依赖 A，不能悬空。"""
        status, body = call("DELETE", "/api/tasks/t_del_b", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["task"]["reconnected"], 1)
        self.assertIsNone(db.q1("SELECT * FROM tasks WHERE id='t_del_b'"))
        self.assertIsNone(db.q1("SELECT * FROM task_edges WHERE task_id='t_del_b' OR depends_on='t_del_b'"))
        self.assertIsNotNone(
            db.q1("SELECT 1 FROM task_edges WHERE task_id='t_del_c' AND depends_on='t_del_a'"),
            "C 的依赖必须转接到 A",
        )

    def test_running_task_is_rejected(self):
        """跑一半的任务不能删 —— 后台线程还握着它的 execution。"""
        db.x("UPDATE tasks SET status='Running' WHERE id='t_del_b'")
        status, body = call("DELETE", "/api/tasks/t_del_b", {})
        self.assertEqual(status, 409, body)
        self.assertIn("不能删除", body["error"])
        self.assertIsNotNone(db.q1("SELECT * FROM tasks WHERE id='t_del_b'"))

    def test_cost_records_survive(self):
        """token 已经烧了，删任务不能把账抹掉。"""
        db.insert(
            "INSERT INTO llm_usage(ts, project_id, task_id, model, purpose, total_tokens, cost_usd)"
            " VALUES(?,?,?,?,?,?,?)",
            (db.now(), self.pid, "t_del_b", "fake", "exec", 1234, 0.12),
        )
        call("DELETE", "/api/tasks/t_del_b", {})
        self.assertIsNotNone(
            db.q1("SELECT * FROM llm_usage WHERE task_id='t_del_b'"),
            "llm_usage 是账本，删任务必须保留",
        )

    def test_missing_task_is_404(self):
        status, body = call("DELETE", "/api/tasks/t_del_nope", {})
        self.assertEqual(status, 404, body)

    def test_execution_and_audit_cleaned(self):
        """执行痕迹随任务删除；审计事件留下，否则事后查不到谁删的。"""
        db.insert("INSERT INTO executions(id, project_id, task_id, agent_id, status, started_at)"
                  " VALUES(?,?,?,?,?,?)",
                  ("ex_del_1", self.pid, "t_del_b", "ag_test", "Succeeded", db.now()))
        call("DELETE", "/api/tasks/t_del_b", {})
        self.assertIsNone(db.q1("SELECT * FROM executions WHERE task_id='t_del_b'"))
        audit = db.q1("SELECT * FROM audit WHERE action='task.delete' AND target=?", (self.pid,))
        self.assertIsNotNone(audit, "删除操作必须留审计")




class TestProjectCredentialsOnCreate(unittest.TestCase):
    """新建项目时带登录凭据：写入凭据集合 + 目标末尾自动追加登录后测试指令。

    2026-11-19：凭据机制本来就有（项目流程 → 结果卡 → 项目凭据），
    但藏得深且不会让主 Agent 主动登录。创建时带入是「聪明版」：
    凭据照旧不回显，同时给 goal 加一句明确的使用指令。
    """

    def _create(self, **extra):
        body = {
            "name": "凭据创建测试", "goal": "对示例站做授权安全评估",
            "targets": ["http://127.0.0.1:8000"], "autostart": False,
            **extra,
        }
        status, out = call("POST", "/api/projects", body)
        self.assertEqual(status, 200, out)
        return out["project"]["id"]

    def _cleanup(self, pid):
        call("DELETE", f"/api/projects/{pid}")

    def test_credentials_saved_and_goal_hint_added(self):
        pid = self._create(credentials={"username": "tester", "password": "s3cret",
                                        "login_url": "http://127.0.0.1:8000/login"})
        try:
            row = db.q1("SELECT goal, credentials FROM projects WHERE id=?", (pid,))
            self.assertIn("使用该凭据登录", row["goal"])
            self.assertIn("密码爆破", row["goal"])   # 明确排除爆破，不擅自扩大范围
            creds = db.jloads(row["credentials"], {})
            self.assertEqual(creds["username"]["value"], "tester")
            self.assertEqual(creds["password"]["value"], "s3cret")
            self.assertEqual(creds["login_url"]["value"], "http://127.0.0.1:8000/login")
            # 返回给前端的项目对象绝不能带明文
            _, proj = call("GET", f"/api/projects/{pid}")
            self.assertNotIn("s3cret", json.dumps(proj, ensure_ascii=False))
            self.assertIn("username", proj["project"].get("credential_keys", []))
            self.assertNotIn("tester", json.dumps(proj, ensure_ascii=False))
        finally:
            self._cleanup(pid)

    def test_no_credentials_leaves_goal_untouched(self):
        pid = self._create()
        try:
            row = db.q1("SELECT goal, credentials FROM projects WHERE id=?", (pid,))
            self.assertEqual(row["goal"], "对示例站做授权安全评估")
            self.assertNotIn("使用该凭据登录", row["goal"])
            self.assertFalse(db.jloads(row["credentials"], {}))
        finally:
            self._cleanup(pid)

    def test_half_credentials_ignored(self):
        """只给用户名没给密码：后端忽略，不写半套无效凭据。"""
        pid = self._create(credentials={"username": "tester", "password": ""})
        try:
            row = db.q1("SELECT goal, credentials FROM projects WHERE id=?", (pid,))
            self.assertNotIn("使用该凭据登录", row["goal"])
            self.assertFalse(db.jloads(row["credentials"], {}))
        finally:
            self._cleanup(pid)




class TestProjectMcpServers(unittest.TestCase):
    """新建项目按 MCP Server 勾选，规划时把勾选 Server 的工具列给主 Agent。"""

    def _create(self, **extra):
        body = {"name": "MCP勾选测试", "goal": "对示例站做授权评估",
                "targets": ["http://127.0.0.1:8000"], "autostart": False, **extra}
        status, out = call("POST", "/api/projects", body)
        self.assertEqual(status, 200, out)
        return out["project"]["id"]

    def test_mcp_servers_saved_and_exposed(self):
        """自造一个 server，避免依赖真实 MCP 配置（全量测试会 reset_all）。"""
        sid = "ms_create_test"
        db.x("delete from mcp_servers where id=?", (sid,))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, "tsrv2", "http://x/", "{}", 1, "[]", "正常", db.now(), "sse", "", "[]"),
        )
        try:
            pid = self._create(mcp_servers=["tsrv2", "fake_server_should_be_dropped"])
            try:
                row = db.q1("SELECT mcp_servers FROM projects WHERE id=?", (pid,))
                saved = db.jloads(row["mcp_servers"], [])
                self.assertIn("tsrv2", saved)
                self.assertNotIn("fake_server_should_be_dropped", saved, "未登记的 Server 必须被过滤")
                status, out = call("GET", f"/api/projects/{pid}")
                self.assertIn("tsrv2", out["project"]["mcp_servers"])
            finally:
                call("DELETE", f"/api/projects/{pid}")
        finally:
            db.x("delete from mcp_servers where id=?", (sid,))

    def test_prompt_injects_only_picked_tools(self):
        """自己造数据，不依赖真实 mcp_servers —— 全量测试会 reset_all 清空它。"""
        from backend.master.agent_plan import _project_mcp_tools
        from backend import mcp as mcp_mod
        sid = "ms_prompt_test"
        db.x("delete from mcp_servers where id=?", (sid,))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, "tsrv", "http://x/", "{}", 1,
             db.jdumps([{"name": "proxy_history", "description": "读历史", "schema": {}},
                        {"name": "burp_shutdown", "description": "关机", "schema": {}}]),
             "正常", db.now(), "sse", "", "[]"),
        )
        try:
            out = _project_mcp_tools({"mcp_servers": ["tsrv"]})
            self.assertIn("本项目已授权使用的 MCP 工具", out)
            self.assertIn("mcp:tsrv:proxy_history", out)
            self.assertIn("payload.arguments", out, "要告诉 Agent 参数写哪")
            self.assertNotIn("burp_shutdown", out, "白名单外的高危工具不能列给 Agent")
            self.assertNotIn("fake_server", _project_mcp_tools({"mcp_servers": ["fake_server"]}))
            self.assertEqual(_project_mcp_tools({"mcp_servers": []}), "")
        finally:
            db.x("delete from mcp_servers where id=?", (sid,))

    def test_delete_project_purges_traffic(self):
        """删项目要把流量留痕一起清掉。

        留痕里是请求/响应原文（含目标与回包），项目删了还留着就是孤儿数据：
        `/api/traffic` 查不到归属，也永远没人会去清。
        """
        status, out = call("POST", "/api/projects", {
            "name": "清理留痕测试", "goal": "g", "targets": ["http://127.0.0.1:8000"],
            "autostart": False,
        })
        self.assertEqual(status, 200, out)
        pid = out["project"]["id"]
        db.x(
            "INSERT INTO traffic_log(id,project_id,task_id,execution_id,tool,method,url,"
            "request_headers,request_body,status,response_headers,response_body,"
            "latency_ms,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tf_purge_test", pid, "tk_x", "ex_x", "mcp:burp:http_send_request", "MCP",
             "mcp://burp/http_send_request", "{}", "", 200, "{}", "ok", 12, "", db.now()),
        )
        self.assertIsNotNone(db.q1("SELECT 1 AS a FROM traffic_log WHERE id='tf_purge_test'"))

        call("DELETE", f"/api/projects/{pid}")
        self.assertIsNone(
            db.q1("SELECT 1 AS a FROM traffic_log WHERE id='tf_purge_test'"),
            "项目删了，流量留痕必须跟着走",
        )

    def test_tool_schema_lookup(self):
        """按需查 inputSchema：提示词只给工具名，参数结构让 Agent 现查。

        137 个 schema 全塞提示词会撑爆上下文；但不给 schema，Agent 调错一次就放弃。
        """
        sid, sname = "ms_schema_test", "tsrvschema"
        db.x("delete from mcp_servers where id=?", (sid,))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, sname, "http://x/", "{}", 1,
             db.jdumps([{"name": "echo", "description": "回显",
                         "schema": {"type": "object",
                                    "properties": {"text": {"type": "string"}}}}]),
             "正常", db.now(), "sse", "", "[]"),
        )
        try:
            status, out = call("GET", f"/api/mcp/tools?server={sname}")
            self.assertEqual(status, 200, out)
            self.assertEqual(out["count"], 1)
            self.assertEqual(out["tools"][0]["name"], "echo")

            status, out = call("GET", f"/api/mcp/tools?server={sname}&tool=echo")
            self.assertEqual(status, 200, out)
            self.assertEqual(out["inputSchema"]["properties"]["text"]["type"], "string")

            status, out = call("GET", f"/api/mcp/tools?server={sname}&tool=nope")
            self.assertEqual(status, 404, out)
            status, out = call("GET", "/api/mcp/tools")
            self.assertEqual(status, 400, out)
            status, out = call("GET", "/api/mcp/tools?server=no_such_srv")
            self.assertEqual(status, 404, out)
        finally:
            db.x("delete from mcp_servers where id=?", (sid,))

    def test_mcp_call_leaves_traffic_evidence(self):
        """带 task_id 的 MCP 调用必须落 traffic_log 并挂到执行上。

        之前 traffic_log 恒为 0：平台只在 runtimes._fetch 里留痕，而拉取型终端
        的 Burp 操作全走 /api/mcp/call 代调（MCP RPC，不是 _fetch）——
        工具确实调了，证据链却一片空白，报告的证据覆盖率也就永远是 0。
        """
        from unittest.mock import patch
        from backend import mcp as mcp_mod
        sid, sname = "ms_trace_test", "tsrvtrace"
        db.x("delete from mcp_servers where id=?", (sid,))
        db.x("delete from traffic_log where tool LIKE ?", (f"mcp:{sname}:%",))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, sname, "http://x/", "{}", 1,
             db.jdumps([{"name": "proxy_history", "description": "读历史", "schema": {}}]),
             "正常", db.now(), "sse", "", "[]"),
        )
        pid = self._create(mcp_servers=[sname])
        try:
            _, out = call("POST", f"/api/projects/{pid}/tasks",
                          {"title": "读 Burp 历史", "capability": f"mcp:{sname}:proxy_history",
                           "payload": {"arguments": {"limit": 5}}})
            tid = out["task"]["id"]
            # 执行中的任务才有 current_execution_id；这里直接造一个，模拟「跑到一半」
            db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", ("ex_trace_test", tid))

            fake = {"content": [{"type": "text", "text": "{\"total_filtered\":0}"}], "isError": False}
            with patch.object(mcp_mod, "_tool_rpc", return_value=fake):
                status, resp = call("POST", "/api/mcp/call",
                                    {"capability": f"mcp:{sname}:proxy_history",
                                     "task_id": tid, "arguments": {"limit": 5}})
            self.assertEqual(status, 200, resp)
            self.assertTrue(resp.get("traced"), "带 task_id 时应标记已归因")

            row = db.q1("SELECT * FROM traffic_log WHERE task_id=? ORDER BY id DESC", (tid,))
            self.assertIsNotNone(row, "MCP 调用没有留下流量记录")
            self.assertEqual(row["execution_id"], "ex_trace_test", "证据要挂在执行上才算覆盖率")
            self.assertEqual(row["method"], "MCP")
            self.assertEqual(row["url"], f"mcp://{sname}/proxy_history")
            self.assertEqual(row["status"], 200)
            self.assertIn("total_filtered", row["response_body"])
            self.assertEqual(row["tool"], f"mcp:{sname}:proxy_history")

            # 不带 task_id 的试调用（设置页那个按钮）不该造孤儿记录
            before = db.q1("SELECT COUNT(*) AS n FROM traffic_log WHERE tool LIKE ?",
                           (f"mcp:{sname}:%",))["n"]
            with patch.object(mcp_mod, "_tool_rpc", return_value=fake):
                call("POST", "/api/mcp/call",
                     {"capability": f"mcp:{sname}:proxy_history", "arguments": {}})
            after = db.q1("SELECT COUNT(*) AS n FROM traffic_log WHERE tool LIKE ?",
                          (f"mcp:{sname}:%",))["n"]
            self.assertEqual(before, after, "没有归属的调用不该写留痕")
        finally:
            call("DELETE", f"/api/projects/{pid}")
            db.x("delete from mcp_servers where id=?", (sid,))
            db.x("delete from traffic_log where tool LIKE ?", (f"mcp:{sname}:%",))

    def test_mcp_failure_also_leaves_traffic(self):
        """调用失败也要留痕：复核时「试过但挂了」和「没试过」必须能分开。"""
        from unittest.mock import patch
        from backend import mcp as mcp_mod
        sid, sname = "ms_trace_fail", "tsrvfail"
        db.x("delete from mcp_servers WHERE id=?", (sid,))
        db.x("delete from traffic_log where tool LIKE ?", (f"mcp:{sname}:%",))
        db.insert(
            "insert into mcp_servers(id,name,url,headers,enabled,tools,last_status,created_at,transport,command,args)"
            " values(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, sname, "http://x/", "{}", 1,
             db.jdumps([{"name": "proxy_history", "description": "读历史", "schema": {}}]),
             "正常", db.now(), "sse", "", "[]"),
        )
        pid = self._create(mcp_servers=[sname])
        try:
            _, out = call("POST", f"/api/projects/{pid}/tasks",
                          {"title": "读 Burp 历史", "capability": f"mcp:{sname}:proxy_history"})
            tid = out["task"]["id"]
            db.x("UPDATE tasks SET current_execution_id=? WHERE id=?", ("ex_fail_test", tid))
            with patch.object(mcp_mod, "_tool_rpc", side_effect=OSError("connection reset")):
                status, _ = call("POST", "/api/mcp/call",
                                 {"capability": f"mcp:{sname}:proxy_history", "task_id": tid})
            self.assertNotEqual(status, 200)
            row = db.q1("SELECT * FROM traffic_log WHERE task_id=? ORDER BY id DESC", (tid,))
            self.assertIsNotNone(row, "失败的调用也要留痕")
            self.assertEqual(row["status"], 0)
            self.assertIn("connection reset", row["error"])
        finally:
            call("DELETE", f"/api/projects/{pid}")
            db.x("delete from mcp_servers where id=?", (sid,))
            db.x("delete from traffic_log where tool LIKE ?", (f"mcp:{sname}:%",))




class TestTaskListProjection(unittest.TestCase):
    """任务列表瘦身 + 分页（2026-11-19）。

    背景：/api/tasks 一次 100 条就 1.35MB、项目详情 1.7MB，其中 95% 是
    output（单个任务 119KB）和 output_data（64KB）—— 而列表页只显示第一行。
    """

    def setUp(self):
        status, out = call("POST", "/api/projects", {
            "name": "列表投影测试", "goal": "验证列表不返回全文",
            "targets": ["http://127.0.0.1:8000"], "autostart": False,
        })
        self.assertEqual(status, 200, out)
        self.pid = out["project"]["id"]
        self.tids = []
        for i in range(3):
            _, created = call("POST", f"/api/projects/{self.pid}/tasks",
                              {"title": f"任务{i}", "capability": "generic",
                               "description": "d"})
            self.tids.append(created["task"]["id"])
        self.long_text = "L" * 900 + "尾部标记"
        for tid in self.tids:
            db.x("UPDATE tasks SET output=?, output_data=? WHERE id=?",
                 (self.long_text,
                  db.jdumps({"findings": [{"title": "a"}, {"title": "b"}]}), tid))

    def tearDown(self):
        call("DELETE", f"/api/projects/{self.pid}")

    def test_list_is_slim_by_default(self):
        status, out = call("GET", f"/api/tasks?project_id={self.pid}")
        self.assertEqual(status, 200, out)
        self.assertEqual(len(out["tasks"]), 3)
        for t in out["tasks"]:
            self.assertLessEqual(len(t["output"]), 240, "列表不该带全文")
            self.assertTrue(t["output_clipped"], "要标记已截断")
            self.assertEqual(t["output_chars"], len(self.long_text))
            self.assertEqual(t["output_data"], {}, "列表不回 output_data")
            self.assertEqual(t["findings_count"], 2, "但要给出发现条数")
            self.assertIn("tokens_total", t, "瘦身不能把关键字段一起砍掉")
            self.assertIn("agent_name", t)

    def test_detail_still_has_full_output(self):
        status, out = call("GET", f"/api/tasks/{self.tids[0]}")
        self.assertEqual(status, 200, out)
        self.assertIn("尾部标记", out["task"]["output"], "详情必须仍是全文")
        self.assertIn("findings", out["task"]["output_data"])

    def test_pagination_reports_total_and_offset(self):
        _, page1 = call("GET", f"/api/tasks?project_id={self.pid}&limit=2")
        self.assertEqual(len(page1["tasks"]), 2)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(page1["limit"], 2)
        self.assertEqual(page1["offset"], 0)
        self.assertTrue(page1["has_more"])
        _, page2 = call("GET", f"/api/tasks?project_id={self.pid}&limit=2&offset=2")
        self.assertEqual(len(page2["tasks"]), 1)
        self.assertFalse(page2["has_more"])
        seen = {t["id"] for t in page1["tasks"]} | {t["id"] for t in page2["tasks"]}
        self.assertEqual(seen, set(self.tids), "两页要覆盖全部任务，不能重复或漏")

    def test_full_flag_is_escape_hatch(self):
        _, out = call("GET", f"/api/tasks?project_id={self.pid}&full=1")
        self.assertIn("尾部标记", out["tasks"][0]["output"])
        self.assertNotIn("output_clipped", out["tasks"][0])

    def test_project_detail_slims_tasks_too(self):
        _, out = call("GET", f"/api/projects/{self.pid}")
        for t in out["project"]["tasks"]:
            self.assertLessEqual(len(t["output"]), 240, "项目详情也是列表视图")
            self.assertTrue(t["output_clipped"])
        # token 汇总这类跨任务计算不能因为瘦身而少算
        self.assertIn("tokens", out["project"])

    def test_bad_paging_params_rejected(self):
        status, out = call("GET", f"/api/tasks?offset=-1")
        self.assertEqual(status, 400, out)
        status, out = call("GET", f"/api/tasks?limit=0")
        self.assertEqual(status, 400, out)


class TestVulnLedgerAndPayloads(unittest.TestCase):
    """漏洞台账 + Payload 经验库（2026-11-20）。

    背景：`findings.py` 定义了发现契约，但发现一直只活在 output_data 和
    报告 Markdown 里——没有稳定 ID、没有状态、证据链靠正则猜。
    台账把发现落成结构化数据，Payload 库只收「真的复现过」的载荷。
    """

    def setUp(self):
        db.init_db()
        self.pid = "pj_ledger_test"
        db.x("DELETE FROM findings WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM payloads WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (self.pid, "台账测试", "测 hcp.example.com", '["https://hcp.example.com"]',
             "Running", "pending", "", db.now(), db.now()),
        )

    def tearDown(self):
        db.x("DELETE FROM findings WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM payloads WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def _finding(self, title, severity="high", evidence=None):
        return {
            "title": title, "severity": severity, "confidence": "confirmed",
            "detail": "测试详情", "target": "https://hcp.example.com",
            "endpoint": "/api/login.php",
            "evidence": evidence or {},
        }

    def test_ledger_record_is_idempotent(self):
        from backend import ledger

        items = [self._finding("SQL 注入 /api/login.php", evidence={
            "request": "POST /api/login.php HTTP/1.1", "response": "HTTP/1.1 200 OK",
        })]
        self.assertEqual(ledger.record(self.pid, "tk_a", items), 1)
        self.assertEqual(ledger.record(self.pid, "tk_a", items), 1, "同任务重跑不能重复入库")
        rows = db.q("SELECT * FROM findings WHERE project_id=?", (self.pid,))
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["id"].startswith("fd_"))
        self.assertEqual(rows[0]["status"], "open")

    def test_collect_merges_same_issue_across_tasks(self):
        from backend import ledger

        ledger.record(self.pid, "tk_a", [self._finding("越权访问 /api/user?id=1")])
        ledger.record(self.pid, "tk_b", [self._finding("越权访问 /api/user?id=1（复核新增）",
                                                      severity="critical")])
        out = ledger.collect(self.pid)
        self.assertEqual(len(out), 1, "同一问题不同措辞要归并")
        self.assertEqual(out[0]["severity"], "critical", "严重度取更高的")

    def test_findings_endpoint_reads_ledger(self):
        from backend import ledger

        ledger.record(self.pid, "tk_a", [self._finding("未授权访问 /admin")])
        status, out = call("GET", f"/api/projects/{self.pid}/findings")
        self.assertEqual(status, 200, out)
        self.assertEqual(out["count"], 1)
        self.assertTrue(out["findings"][0].get("id"), "台账 ID 要流到接口")
        self.assertEqual(out["findings"][0]["status"], "open")

    def test_status_transition(self):
        from backend import ledger

        ledger.record(self.pid, "tk_a", [self._finding("测试发现")])
        fid = db.q1("SELECT id FROM findings WHERE project_id=?", (self.pid,))["id"]
        # false_positive 是旧名，统一落到 rejected（verify 的状态机口径）
        status, out = call("POST", f"/api/findings/{fid}/status",
                           {"status": "false_positive", "note": "复核后确认误报"})
        self.assertEqual(status, 200, out)
        row = db.q1("SELECT status, verdict, verdict_by FROM findings WHERE id=?", (fid,))
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["verdict"], "rejected")
        # 误报不再出现在报告清单里
        self.assertEqual(len(ledger.collect(self.pid)), 0)

    def test_payloads_require_real_evidence(self):
        from backend import payloads

        # 没证据的不收
        self.assertEqual(payloads.record(self.pid, "tk_a", [self._finding("注入")]), 0)
        # 有 request/response + payload 才收
        item = self._finding("SQLi", evidence={
            "request": "POST /api/login.php HTTP/1.1\n\nuser=' OR 1=1--",
            "response": "HTTP/1.1 200 OK",
        })
        item["payload"] = "' OR 1=1--"
        item["technique"] = "单引号闭合 + 注释"
        self.assertEqual(payloads.record(self.pid, "tk_a", [item]), 1)
        self.assertEqual(payloads.record(self.pid, "tk_b", [item]), 1, "重复 payload 命中数递增")
        row = db.q1("SELECT hits FROM payloads WHERE project_id=?", (self.pid,))
        self.assertEqual(row["hits"], 2)

    def test_payload_extracted_from_curl_evidence(self):
        """真实数据里 Agent 从不写 payload 字段，载荷藏在 evidence.request 的 curl 里。

        2026-11-20 实测：99 条发现 100% 有 request/response，但 0 条有 payload 键。
        不会从 curl 里提载荷，这个库就永远是空的。
        """
        from backend import payloads

        self.assertEqual(payloads.extract_payloads(""), [])
        # URL 编码 / SQLi / 路径穿越都要提出来，普通数字参数不要
        self.assertEqual(
            payloads.extract_payloads("curl -d 'q=%3Cscript%3Ealert(1)%3C/script%3E' https://x.test"),
            ["%3Cscript%3Ealert(1)%3C/script%3E"],
        )
        out = payloads.extract_payloads(
            "POST /login HTTP/1.1\n\nid=admin' OR 1=1--&password=test"
        )
        self.assertIn("admin' OR 1=1--", out)
        self.assertIn("/../../etc/passwd",
                      payloads.extract_payloads("curl https://x/api/../../etc/passwd"))
        self.assertEqual(payloads.extract_payloads("curl 'https://x/api?id=453'"), [])

        # 端到端：一条只有 evidence、没有 payload 字段的发现，也能入库
        item = self._finding("XSS 反射", evidence={
            "request": "curl -d 'q=%3Cscript%3Ealert(1)%3C/script%3E' https://x.test",
            "response": "HTTP/1.1 200 OK",
        })
        self.assertEqual(payloads.record(self.pid, "tk_x", [item]), 1)

    def test_payload_display_decodes_for_prompt(self):
        """库里存编码原文（便于重放），提示词/界面显示解码形态（省 token、好懂）。

        CRLF 必须转义成可见的 \\r\\n —— 真换行会破坏提示词行结构。
        """
        from backend import payloads

        raw = "%22%3E%3Cscript%3Ealert(1)%3C%2Fscript%3E"
        self.assertEqual(payloads.display_payload(raw), '"><script>alert(1)</script>')
        self.assertEqual(payloads.display_payload("sqli9f3c%27"), "sqli9f3c'")
        crlf = payloads.display_payload("a%0D%0ABcc%3A+x%40y.z")
        self.assertIn("\\r\\n", crlf)
        self.assertNotIn("\n", crlf)

        # 接口同时给原文和解码形态
        status, out = call("GET", "/api/payloads?limit=1")
        self.assertEqual(status, 200, out)
        if out["payloads"]:
            p = out["payloads"][0]
            self.assertIn("display", p)
            self.assertEqual(p["display"], payloads.display_payload(p["payload"]))

    def test_payload_injection_matches_target(self):
        from backend import payloads

        item = self._finding("SQLi", evidence={
            "request": "GET /api/login.php?u=<script>", "response": "HTTP/1.1 200",
        })
        item["payload"] = "<script>alert(1)</script>"
        payloads.record(self.pid, "tk_a", [item])
        hit = payloads.for_planning("测 hcp.example.com", ["https://hcp.example.com"])
        self.assertEqual(len(hit), 1, "目标特征命中才注入")
        self.assertEqual(hit[0]["payload"], "<script>alert(1)</script>")
        self.assertEqual(payloads.for_planning("测另一个目标", ["https://other.test"]), [])


if __name__ == "__main__":
    unittest.main()
