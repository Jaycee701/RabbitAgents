"""Wave 1（P0 阻断项）回归测试。

守住四类真事故：
1. 交叉验证闭环自我锁死（ledger 覆盖发现者 → mark_verdict 永远拒绝）；
2. 复核把「还有 Failed 任务」的项目提回 Completed（把失败洗成成功）；
3. 渗透报告里的 401 Unauthorized 被当成 CLI 未登录，整份产出被丢弃；
4. 探测模块为了拆 .cmd 而拖进整个桥模块（打包成 exe 后缺标准库直接崩）。

再加两条前端/接口层的输入被静默丢弃：演示按钮不清凭据、MCP 参数不按空格拆。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from backend import db, events, ledger, verify
from tools import bridge_agent as ba

ROOT = Path(__file__).resolve().parent.parent


class TestVerificationLoop(unittest.TestCase):
    """发现者不能被后来的上报覆盖，否则交叉验证永远过不去。"""

    PID = "pj_wave1"
    TK = "tk_wave1"
    TK2 = "tk_wave1_verify"

    def setUp(self):
        db.init_db()
        db.reset_all()
        db.x("INSERT INTO projects(id,name,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
             (self.PID, "Wave1", "验证", "Running", db.now(), db.now()))
        db.x("INSERT INTO tasks(id,project_id,title,status,agent_id,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)",
             (self.TK, self.PID, "发现任务", "Completed", "ag_finder", db.now(), db.now()))

    def _finding(self) -> dict:
        ledger.record(self.PID, self.TK, [{
            "title": "控制台未授权访问", "severity": "high", "confidence": "suspected",
            "detail": "细节", "endpoint": "http://127.0.0.1:8000/api/settings",
        }], execution_id="ex_1", agent_id="ag_finder")
        return dict(db.q1("SELECT * FROM findings WHERE project_id=?", (self.PID,)) or {})

    def test_later_report_keeps_original_finder(self):
        first = self._finding()
        # 复核任务再报同一条：这条路以前会把 agent_id 改成验证者
        ledger.record(self.PID, self.TK2, [{
            "title": "控制台未授权访问", "severity": "high", "confidence": "confirmed",
            "detail": "复现成功", "endpoint": "http://127.0.0.1:8000/api/settings",
        }], execution_id="ex_2", agent_id="ag_verifier")
        row = dict(db.q1("SELECT * FROM findings WHERE id=?", (first["id"],)) or {})
        self.assertEqual(row["agent_id"], "ag_finder", "发现者被后来的上报覆盖了")
        ev = json.loads(row["evidence"])
        self.assertIn("ag_finder", ev.get("agent_ids") or [])
        self.assertIn("ag_verifier", ev.get("agent_ids") or [])

    def test_cross_verification_completes_and_publishes_event(self):
        f = self._finding()
        # 进入 verifying（复核任务派出去时的状态）
        db.x("UPDATE findings SET status='verifying' WHERE id=?", (f["id"],))
        ledger.record(self.PID, self.TK2, [{
            "title": "控制台未授权访问", "severity": "high", "confidence": "confirmed",
            "detail": "复现成功", "endpoint": "http://127.0.0.1:8000/api/settings",
        }], execution_id="ex_2", agent_id="ag_verifier")
        published: list[tuple] = []
        with mock.patch.object(events.bus, "publish",
                               side_effect=lambda *a, **k: published.append(a)):
            out = verify.mark_verdict(f["id"], "verified", by="Verifier",
                                      verifier_id="ag_verifier")
        self.assertEqual(out["status"], "verified")
        self.assertTrue(any(str(args[0]).startswith("finding.verified") for args in published),
                        f"验证事件没发出来：{published}")

    def test_self_verification_is_still_rejected(self):
        f = self._finding()
        db.x("UPDATE findings SET status='verifying' WHERE id=?", (f["id"],))
        with self.assertRaises(ValueError):
            verify.mark_verdict(f["id"], "verified", by="Finder", verifier_id="ag_finder")


class TestRefinalize(unittest.TestCase):
    """有失败任务时不能把 Partially Completed 提回 Completed。"""

    def setUp(self):
        from backend.engine import Orchestrator

        db.init_db()
        db.reset_all()
        self.orch = Orchestrator()
        db.x("INSERT INTO projects(id,name,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
             ("pj_rf", "Refinalize", "验证", "Partially Completed", db.now(), db.now()))

    def _task(self, tid: str, status: str):
        db.x("INSERT INTO tasks(id,project_id,title,status,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?)", (tid, "pj_rf", tid, status, db.now(), db.now()))

    def test_failed_task_blocks_promotion(self):
        self._task("tk_ok", "Completed")
        self._task("tk_bad", "Failed")
        self.assertFalse(self.orch._refinalize_after_verify("pj_rf"))
        row = db.q1("SELECT status FROM projects WHERE id='pj_rf'")
        self.assertEqual(row["status"], "Partially Completed")

    def test_clean_project_is_promoted(self):
        self._task("tk_ok", "Completed")
        with mock.patch("backend.engine.master.report", return_value={}):
            self.assertTrue(self.orch._refinalize_after_verify("pj_rf"))
        row = db.q1("SELECT status FROM projects WHERE id='pj_rf'")
        self.assertEqual(row["status"], "Completed")


class TestCliFailureFalsePositives(unittest.TestCase):
    """渗透报告里的 401 / 未授权字样是证据，不是 CLI 未登录。"""

    REPORT = (
        "## 未授权访问\n"
        "请求：GET /api/settings\n"
        "响应：HTTP/1.1 401 Unauthorized\n"
        "正文：{\"error\":\"authentication required\"}\n\n"
        "## 结论\n该接口需要登录，未发现越权。\n" + ("细节" * 200)
    )

    def test_pentest_report_is_not_a_cli_failure(self):
        for provider in ("claude", "codex", "gemini", "dsh", "codebuddy", "generic"):
            with self.subTest(provider=provider):
                got = ba.detect_cli_failure_for(
                    provider, self.REPORT, "", self.REPORT,
                    returncode=0, used_json=(provider == "dsh"), is_error=False)
                self.assertIsNone(got, f"{provider} 把报告里的 401 判成失败了：{got}")

    def test_curl_output_without_markdown_is_not_a_cli_failure(self):
        body = "HTTP/2 401\nwww-authenticate: Bearer realm=\"x\"\n"
        for provider in ("claude", "dsh", "codebuddy"):
            with self.subTest(provider=provider):
                self.assertIsNone(ba.detect_cli_failure_for(
                    provider, body, "", body, returncode=0,
                    used_json=(provider == "dsh")))

    def test_real_short_auth_banner_is_still_detected(self):
        banner = "Authentication required. Please use /login command to sign in to your account"
        for provider in ("claude", "codex", "gemini", "dsh", "codebuddy", "generic"):
            with self.subTest(provider=provider):
                got = ba.detect_cli_failure_for(
                    provider, banner, "", banner, returncode=0, used_json=False)
                self.assertIsNotNone(got, f"{provider} 漏掉了真实的未登录提示")
                self.assertEqual(got["kind"], "auth")

    def test_dsh_json_structured_error_is_detected(self):
        stream = "\n".join([
            json.dumps({"type": "result", "text": "正文"}),
            json.dumps({"type": "error", "message": "QUOTA: Insufficient Balance"}),
        ])
        got = ba.detect_cli_failure_for("dsh", stream, "", "正文",
                                       returncode=0, used_json=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["kind"], "quota")

    def test_nonzero_exit_scans_full_output(self):
        # 真失败时把工具输出一起扫（这里用模式表里的固定错误文案）。
        out = "dsh: QUOTA: Insufficient Balance (request_id: abc)"
        got = ba.detect_cli_failure_for("codebuddy", out, "", out, returncode=1)
        self.assertIsNotNone(got)
        self.assertEqual(got["kind"], "quota")


class TestProbeIsolation(unittest.TestCase):
    """探针不该把 3000+ 行的桥模块拖进打包产物。"""

    def test_probe_does_not_import_bridge_agent(self):
        import importlib
        import sys

        for name in ("tools.bridge_agent", "tools.probe_protocol"):
            sys.modules.pop(name, None)
        importlib.import_module("tools.probe_protocol")
        self.assertNotIn("tools.bridge_agent", sys.modules,
                         "probe_protocol 又把 bridge_agent 拖进来了（exe 里会缺标准库）")

    def test_runtime_is_self_contained(self):
        from tools import _runtime as rt

        self.assertEqual(rt.cli_argv("plain.exe"), ["plain.exe"])
        self.assertTrue(rt.platform_url("").startswith("http"))

    def test_flag_only_cli_gets_high_confidence(self):
        import sys
        import tempfile

        from tools import probe_protocol as pp

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            script = root / "flagcli.py"
            script.write_text(
                "import sys\n"
                "if '--help' in sys.argv:\n"
                "    print('Usage: flagcli [OPTIONS] [PROMPT]')\n"
                "    print('  -p, --single   Single-turn prompt. Prints the response')\n"
                "else:\n"
                "    print('就绪')\n", encoding="utf-8")
            cmd = root / "flagcli.cmd"
            cmd.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
            r = pp.probe(str(cmd), timeout=20)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["config"]["args"], ["--single"])
        self.assertEqual(r["confidence"], "high",
                         "命中单轮标志 + 拿到正文应当是 high 置信度")


class TestMcpArgsParsing(unittest.TestCase):
    """MCP 表单说「空格分隔」，后端就必须按空格拆。"""

    def _parse(self, args):
        from backend import api

        class _Ctx:
            body = {"name": "demo", "command": "demo", "args": args}

            def error(self, msg, code=400):  # pragma: no cover - 不该走到
                raise AssertionError(msg)

        with mock.patch("backend.mcp.add_server") as add, \
                mock.patch("backend.mcp.refresh", side_effect=lambda sid: {"id": sid}), \
                mock.patch("backend.events.bus.publish"):
            add.return_value = {"id": "s1", "name": "demo", "last_status": "ok", "tools": []}
            api.api_mcp_add(_Ctx())
        return add.call_args.kwargs.get("args") or add.call_args[0][4]

    def test_space_separated(self):
        self.assertEqual(self._parse("--root D:/data"), ["--root", "D:/data"])

    def test_quoted_value_kept_together(self):
        self.assertEqual(self._parse('-c "a b" --verbose'), ["-c", "a b", "--verbose"])

    def test_newline_separated(self):
        self.assertEqual(self._parse("--root\nD:/data"), ["--root", "D:/data"])


class TestFrontendStaticGuards(unittest.TestCase):
    def _js(self, name: str) -> str:
        return (ROOT / "frontend" / name).read_text(encoding="utf-8")

    def test_fill_demo_uses_array_literal(self):
        js = self._js("app-modals.js")
        self.assertIn('for (const id of ["np-user", "np-pass", "np-login-url", "np-roe"])', js,
                      "逗号表达式会让四个输入框一个都清不掉")
        self.assertNotIn('for (const id of ("np-user"', js)
        self.assertIn('.np-mcp-check', js)

    def test_template_market_targets_are_carried(self):
        js = self._js("app-modals.js")
        self.assertIn("__NP_PRESET_TARGETS__", js)
        self.assertIn('actAttr("applySelectedTemplate")', js)
        self.assertIn("applySelectedTemplate,", self._js("app-core.js"))
        self.assertIn('id="tplTargets"', self._js("app-analytics.js"))

    def test_mcp_args_are_split_on_client(self):
        js = self._js("app-ops.js")
        self.assertIn("function splitCliArgs", js)
        self.assertIn("body.args = splitCliArgs(args)", js)
        self.assertIn("mcpServerCard(s, allow)", js)
        self.assertIn("/api/mcp/allowlist", js)


if __name__ == "__main__":
    unittest.main()
