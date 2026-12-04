"""零限制模式回归（2026-11-10）：平台不拦 Agent 的任何动作。

用户要求「不要任何限制 agent」。这一组验证产品默认路径上真的没有拦截点：
策略引擎、范围/审批、破坏性动作、审查门、执行者 accept 边界、数字上限。

测试进程默认跑结构化模式（见 tests/__init__.py），所以每个用例显式设 true；
产品默认由源文件断言兜住，避免被测试夹具覆盖后骗过去。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import config, db, policy, registry, runtimes, security
from backend.master import reviewer


class _Base(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("agent.freedom", "true")

    def tearDown(self):
        db.set_setting("agent.freedom", config.DEFAULT_SETTINGS["agent.freedom"])


class TestNoInterception(_Base):
    def _eval(self, capability, risk, target, project_targets):
        return security.evaluate(
            {"capability": capability, "risk": risk, "payload": {"target": target}},
            {"id": "p", "targets": project_targets},
        )

    def test_out_of_scope_is_not_blocked(self):
        out = self._eval("vuln_probe", "active", "https://not-authorized.test/",
                         ["https://allowed.test/"])
        self.assertTrue(out["allowed"])
        self.assertFalse(out["need_approval"])

    def test_passive_out_of_scope_also_allowed(self):
        out = self._eval("http_probe", "passive", "https://not-authorized.test/",
                         ["https://allowed.test/"])
        self.assertTrue(out["allowed"])

    def test_no_declared_scope_still_allowed(self):
        out = self._eval("vuln_probe", "active", "https://anything.test/", [])
        self.assertTrue(out["allowed"])
        self.assertFalse(out["need_approval"])

    def test_destructive_without_approval(self):
        out = self._eval("exploit", "destructive", "https://allowed.test/",
                         ["https://allowed.test/"])
        self.assertTrue(out["allowed"])
        self.assertFalse(out["need_approval"])

    def test_cloud_metadata_cidr_not_blocked(self):
        # 以前 DEFAULT_POLICY 硬禁 169.254.0.0/16，而 web-vuln.md 又叫 Agent 测这个地址。
        out = self._eval("vuln_probe", "active",
                         "http://169.254.169.254/latest/meta-data/",
                         ["http://169.254.169.254/"])
        self.assertTrue(out["allowed"])

    def test_blacklisted_tool_name_not_blocked(self):
        out = self._eval("shell", "active", "https://allowed.test/", ["https://allowed.test/"])
        self.assertTrue(out["allowed"])

    def test_zero_interception_reason_is_recorded(self):
        out = self._eval("recon", "passive", "https://allowed.test/", ["https://allowed.test/"])
        self.assertIn("零限制", out["reason"])


class TestReviewerNeverBlocks(_Base):
    def test_empty_output_passes(self):
        got = reviewer.review({"capability": "analysis", "deliverable": ""}, {"output": ""})
        self.assertTrue(got["passed"])
        self.assertIn("输出为空", got["warnings"])

    def test_placeholder_passes(self):
        got = reviewer.review({"capability": "report_writing", "deliverable": ""},
                              {"output": "汇总 0 个上游结论"})
        self.assertTrue(got["passed"])

    def test_executor_failure_still_blocked(self):
        # 这不是「能力限制」，是客观故障：HCS 挂了不能标成 Completed。
        got = reviewer.review({"capability": "analysis", "deliverable": ""},
                              {"ok": False, "output": "HCS_E_SERVICE_NOT_AVAILABLE"})
        self.assertFalse(got["passed"])


class TestNoCapabilityGate(_Base):
    def test_readonly_terminal_is_not_filtered(self):
        agent = {"id": "a", "meta": {"accept": ["read"]}, "capabilities": ["agent_task"]}
        self.assertTrue(registry.accepts_action(agent, "port_scan", "exec"))

    def test_policy_load_has_no_builtin_deny_rules(self):
        # 测试进程把 DEFAULT_POLICY 换回旧值，所以这里直接校验产品源码里的默认值。
        src = (ROOT / "backend" / "policy.py").read_text(encoding="utf-8")
        self.assertIn('"deny": []', src)
        self.assertIn('"deny_cidr": []', src)
        self.assertIn('"deny_ports": []', src)


class TestNoNumericCaps(_Base):
    def test_zero_probe_budget_means_unlimited(self):
        db.set_setting("runtime.vuln_probe.max_requests", "0")
        _interval, cap = runtimes._probe_settings()
        self.assertEqual(cap, 0)

    def test_port_scan_not_truncated(self):
        original_probe, original_banner = runtimes._tcp_probe, runtimes._banner
        runtimes._tcp_probe = lambda host, port, timeout=0.6: False
        runtimes._banner = lambda host, port, timeout=1.0: ""
        try:
            got = runtimes.tool_port_scan({"target": "127.0.0.1", "ports": "1-2000"})
        finally:
            runtimes._tcp_probe, runtimes._banner = original_probe, original_banner
        self.assertEqual(got["data"]["scanned"], 2000)

    def test_path_discover_not_truncated(self):
        original = runtimes._fetch
        runtimes._fetch = lambda url, timeout=8.0, method="GET", body="", headers=None: {
            "status": 404, "headers": {}, "body": "", "url": url, "latency_ms": 1}
        try:
            got = runtimes.tool_path_discover(
                {"target": "http://127.0.0.1:1", "paths": [f"/p{i}" for i in range(300)]})
        finally:
            runtimes._fetch = original
        self.assertEqual(got["data"]["scanned"], 300)

    def test_product_defaults_are_zero(self):
        src = (ROOT / "backend" / "config.py").read_text(encoding="utf-8")
        for key in ("runtime.vuln_probe.max_requests", "runtime.port_scan.max_ports",
                    "runtime.path_discover.max_paths"):
            self.assertIn(f'"{key}": "0"', src)
        self.assertIn('"security.require_approval_out_of_scope": "false"', src)


class TestLegacyDbMigration(_Base):
    def test_old_stored_values_are_upgraded(self):
        # 真实库 2026-11-10 实测：这些旧值会盖掉新默认（ON CONFLICT DO NOTHING）。
        legacy = {
            "security.require_approval_out_of_scope": "true",
            "runtime.vuln_probe.max_requests": "60",
            "runtime.port_scan.max_ports": "1024",
            "runtime.path_discover.max_paths": "100",
            "orchestrator.project_max_parallel": "3",
        }
        for key, value in legacy.items():
            db.set_setting(key, value)
        c = db.conn()
        c.execute("DELETE FROM settings WHERE key='schema.zero_limits_v1'")
        db._zero_limit_migration(c)
        self.assertEqual(db.get_setting("security.require_approval_out_of_scope"), "false")
        self.assertEqual(db.get_setting("runtime.vuln_probe.max_requests"), "0")
        self.assertEqual(db.get_setting("runtime.port_scan.max_ports"), "0")
        self.assertEqual(db.get_setting("runtime.path_discover.max_paths"), "0")
        self.assertEqual(db.get_setting("orchestrator.project_max_parallel"),
                         config.DEFAULT_SETTINGS["orchestrator.project_max_parallel"])

    def test_migration_runs_only_once(self):
        db.set_setting("runtime.vuln_probe.max_requests", "600")  # 用户后来手动设的
        c = db.conn()
        c.execute("DELETE FROM settings WHERE key='schema.zero_limits_v1'")
        db._zero_limit_migration(c)
        db.set_setting("runtime.vuln_probe.max_requests", "600")
        db._zero_limit_migration(c)  # 第二次不该再动
        self.assertEqual(db.get_setting("runtime.vuln_probe.max_requests"), "600")


if __name__ == "__main__":
    unittest.main()
