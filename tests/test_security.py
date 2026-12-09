"""安全层：范围判定、风险分级、审批生命周期、时效。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from backend import db, policy, runtimes, security


def task(capability="port_scan", risk="active", target="http://127.0.0.1:8000", **payload):
    return {
        "id": "tk_test",
        "project_id": "pj_test",
        "capability": capability,
        "risk": risk,
        "payload": {"target": target, **payload},
    }


def project(targets=None):
    return {"id": "pj_test", "targets": targets if targets is not None else ["127.0.0.1"]}


class SecurityTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        db.set_setting("security.allow_active_scan_in_scope", "true")
        db.set_setting("security.require_approval_out_of_scope", "true")
        policy.limiter.reset()

    def tearDown(self):
        db.set_setting("security.policy", "")
        policy.limiter.reset()


class TestNormalize(SecurityTestBase):
    def test_adds_scheme_and_keeps_port(self):
        self.assertEqual(security.normalize_target("127.0.0.1:8000"), "127.0.0.1:8000")
        self.assertEqual(security.normalize_target("https://a.example.com/x"), "a.example.com")
        self.assertEqual(security.normalize_target("http://a.example.com:8443/y"), "a.example.com:8443")

    def test_empty(self):
        self.assertEqual(security.normalize_target("   "), "")


class TestInScope(SecurityTestBase):
    def test_exact_host_and_port(self):
        self.assertTrue(security.in_scope("127.0.0.1:8000", ["http://127.0.0.1:8000"]))

    def test_host_matches_regardless_of_port(self):
        # 只在条目**没写端口**时忽略端口："127.0.0.1" 表示这台主机的任意端口。
        self.assertTrue(security.in_scope("127.0.0.1:9999", ["127.0.0.1"]))

    def test_explicit_port_is_enforced(self):
        # 写了端口就是只授权这个端口：声明 8000 不能去打 6379。
        self.assertTrue(security.in_scope("127.0.0.1:8000", ["http://127.0.0.1:8000"]))
        self.assertFalse(security.in_scope("127.0.0.1:9999", ["http://127.0.0.1:8000"]))

    def test_subdomain_of_listed_domain(self):
        self.assertTrue(security.in_scope("api.example.com", ["example.com"]))

    def test_wildcard_entry(self):
        self.assertTrue(security.in_scope("x.example.com", ["*.example.com"]))

    def test_other_host_out_of_scope(self):
        self.assertFalse(security.in_scope("evil.example.net", ["example.com"]))

    def test_empty_target_never_in_scope(self):
        self.assertFalse(security.in_scope("", ["example.com"]))


class TestFetchSchemeGuard(SecurityTestBase):
    """_fetch 只放行 http/https：file:// 曾被实测读出 C:/Windows/win.ini 全文。"""
    def test_file_scheme_rejected(self):
        with self.assertRaises(runtimes.ToolError):
            runtimes._fetch("file:///C:/Windows/win.ini", timeout=2)

    def test_gopher_scheme_rejected(self):
        with self.assertRaises(runtimes.ToolError):
            runtimes._fetch("gopher://127.0.0.1:6379/_INFO", timeout=2)


class TestEvaluate(SecurityTestBase):
    def test_passive_passes(self):
        verdict = security.evaluate(task("http_probe", "passive"), project())
        self.assertTrue(verdict["allowed"])

    def test_active_in_scope_allowed_by_default(self):
        verdict = security.evaluate(task("port_scan", "active"), project())
        self.assertTrue(verdict["allowed"])
        self.assertFalse(verdict["need_approval"])

    def test_active_out_of_scope_needs_approval(self):
        verdict = security.evaluate(task("port_scan", "active", target="http://10.9.9.9"), project())
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])
        self.assertIn("不在授权范围", verdict["reason"])

    def test_active_out_of_scope_auto_allow_when_policy_off(self):
        db.set_setting("security.require_approval_out_of_scope", "false")
        verdict = security.evaluate(task("port_scan", "active", target="http://10.9.9.9"), project())
        # 策略开关只影响「范围内主动探测」，越界仍必须审批 —— 这里验证不会误放行
        self.assertFalse(verdict["allowed"])

    def test_in_scope_active_can_require_per_item_approval(self):
        db.set_setting("security.allow_active_scan_in_scope", "false")
        verdict = security.evaluate(task("port_scan", "active"), project())
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])

    def test_destructive_in_scope_allowed_by_default(self):
        """2026-11-09 起默认不再强制逐项审批：范围内 + 有授权就可以做。"""
        verdict = security.evaluate(task("vuln_probe", "destructive"), project())
        self.assertTrue(verdict["allowed"], verdict["reason"])

    def test_destructive_approval_switch_still_works(self):
        policy.save_policy({"approval": {"destructive_always": True}})
        verdict = security.evaluate(task("vuln_probe", "destructive"), project())
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])
        self.assertIn("破坏性", verdict["reason"])

    def test_approved_flag_short_circuits(self):
        db.set_setting("security.allow_active_scan_in_scope", "false")
        verdict = security.evaluate(task("port_scan", "active"), project(), approved=True)
        self.assertTrue(verdict["allowed"])

    def test_denied_tool_cannot_be_saved_by_approval(self):
        verdict = security.evaluate(task("shell", "destructive"), project(), approved=True)
        self.assertFalse(verdict["allowed"])

    def test_active_without_target_blocked(self):
        verdict = security.evaluate(task("port_scan", "active", target=""), project([]))
        self.assertFalse(verdict["allowed"])

    def test_unassigned_multi_target_still_needs_destructive_approval(self):
        """多目标项目 + 任务没分配目标：不能因为「平台无从逐条校验」就跳过审批闸门。"""
        policy.save_policy({"approval": {"destructive_always": True}})
        verdict = security.evaluate(
            task("vuln_probe", "destructive", target=""),
            project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertFalse(verdict["allowed"], verdict["reason"])
        self.assertTrue(verdict["need_approval"])

    def test_unassigned_multi_target_respects_per_item_approval_switch(self):
        db.set_setting("security.allow_active_scan_in_scope", "false")
        verdict = security.evaluate(
            task("port_scan", "active", target=""),
            project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertFalse(verdict["allowed"], verdict["reason"])
        self.assertTrue(verdict["need_approval"])

    def test_unassigned_multi_target_allowed_when_policy_permits(self):
        verdict = security.evaluate(
            task("port_scan", "active", target=""),
            project(["127.0.0.1", "127.0.0.2"]),
        )
        self.assertTrue(verdict["allowed"], verdict["reason"])
        self.assertIn("未分配具体目标", verdict["reason"])


class TestApprovalLifecycle(SecurityTestBase):
    def test_request_then_approve(self):
        row = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        self.assertEqual(row["status"], "pending")
        self.assertFalse(security.has_approved("pj_test", "tk_test"))
        security.decide(row["id"], True)
        self.assertTrue(security.has_approved("pj_test", "tk_test"))

    def test_reject_does_not_grant(self):
        row = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        security.decide(row["id"], False)
        self.assertFalse(security.has_approved("pj_test", "tk_test"))

    def test_duplicate_request_reuses_pending(self):
        """调度每秒 tick 一次，重复建单会瞬间刷出几百条待审记录。"""
        first = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        second = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(security.pending()), 1)

    def test_expired_approval_not_honored(self):
        row = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        security.decide(row["id"], True)
        past = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="seconds")
        db.x("UPDATE approvals SET expires_at=? WHERE id=?", (past, row["id"]))
        self.assertFalse(security.has_approved("pj_test", "tk_test"))

    def test_approval_invalidated_when_task_target_changes(self):
        """批了 A 目标不能拿去打 B —— 审批绑定目标指纹。

        审计发现：has_approved 以前只按 task_id 查，任务"就地重规划"改掉
        payload.targets 后旧批文仍有效，等于拿 analysis 的批文授权破坏性动作。
        """
        original = task("analysis", "passive", "http://example.com")
        row = security.request_approval("pj_test", "tk_test", "analysis", "passive", "越界", task=original)
        security.decide(row["id"], True)
        self.assertTrue(security.has_approved("pj_test", "tk_test", original))
        changed = task("exploit", "destructive", "http://example.com",
                               targets=["http://internal.corp"])
        self.assertFalse(security.has_approved("pj_test", "tk_test", changed))

    def test_changed_target_creates_new_pending_instead_of_reusing(self):
        original = task("analysis", "passive", "http://example.com")
        first = security.request_approval("pj_test", "tk_test", "analysis", "passive", "x", task=original)
        changed = task("exploit", "destructive", "http://example.com",
                               targets=["http://internal.corp"])
        second = security.request_approval("pj_test", "tk_test", "exploit", "destructive", "x", task=changed)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(security.pending()), 2)

    def test_approval_valid_hours_from_policy(self):
        policy.save_policy({"approval": {"valid_hours": 1}})
        row = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        deadline = datetime.fromisoformat(row["expires_at"])
        delta = deadline - datetime.now().astimezone()
        self.assertLessEqual(delta.total_seconds(), 3600 + 5)
        self.assertGreater(delta.total_seconds(), 3000)

    def test_expire_old_marks_stale(self):
        row = security.request_approval("pj_test", "tk_test", "端口扫描", "active", "越界")
        security.decide(row["id"], True)
        past = (datetime.now().astimezone() - timedelta(hours=3)).isoformat(timespec="seconds")
        db.x("UPDATE approvals SET expires_at=? WHERE id=?", (past, row["id"]))
        self.assertEqual(security.expire_old(), 1)
        listed = security.list_approvals()
        self.assertTrue(listed[0]["expired"])

    def test_decide_missing_returns_none(self):
        self.assertIsNone(security.decide("ap_nope", True))

    def test_policy_snapshot_recorded(self):
        row = security.request_approval(
            "pj_test", "tk_test", "端口扫描", "active", "越界",
            violations=[{"rule": "scope", "detail": "10.0.0.1 越界"}],
        )
        snap = db.jloads(row["policy_snapshot"], {})
        self.assertEqual(snap["violations"][0]["rule"], "scope")


if __name__ == "__main__":
    unittest.main()
