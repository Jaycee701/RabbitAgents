"""策略引擎：工具/网段/端口/时间窗/速率。"""
from __future__ import annotations

import unittest
from datetime import datetime

from backend import db, policy


def task(capability="http_probe", risk="passive", target="http://127.0.0.1:8000", **payload):
    return {
        "capability": capability,
        "risk": risk,
        "payload": {"target": target, **payload},
    }


def project(targets=None, pid="pj_test"):
    return {"id": pid, "targets": targets if targets is not None else ["127.0.0.1"]}


class PolicyTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        policy.limiter.reset()

    def tearDown(self):
        db.set_setting("security.policy", "")
        policy.limiter.reset()


class TestDeepMerge(PolicyTestBase):
    def test_patch_keeps_siblings(self):
        policy.save_policy({"rate": {"active_per_minute": 5}})
        loaded = policy.load_policy()
        self.assertEqual(loaded["rate"]["active_per_minute"], 5)
        # 未 patch 的同级字段必须保留
        self.assertEqual(loaded["targets"]["deny_ports"], [22, 23, 3389])

    def test_broken_json_falls_back_to_default(self):
        db.set_setting("security.policy", "{not json")
        # 0 = 不限速（默认不限制 Agent 的请求节奏）
        self.assertEqual(policy.load_policy()["rate"]["active_per_minute"], 0)


class TestToolRules(PolicyTestBase):
    def test_denied_tool_is_hard_blocked(self):
        # 黑名单里留的是「授权测试里也没有正当用途」的东西（shell/反弹/DoS）；
        # exploit 与 sqlmap 已移出黑名单，改由「风险分级 + 审批」管。
        verdict = policy.check(task("shell", "destructive"), project())
        self.assertFalse(verdict["allowed"])
        self.assertFalse(verdict["need_approval"])  # 硬拒绝：连审批机会都不给
        self.assertIn("黑名单", verdict["reason"])

    def test_exploit_is_not_hard_denied(self):
        """授权范围内的漏洞利用验证是渗透核心交付，不能被默认策略一刀切死。"""
        verdict = policy.check(task("exploit", "destructive"), project())
        self.assertNotIn("黑名单", verdict["reason"])

    def test_prefix_match_blocks_subcapability(self):
        verdict = policy.check(task("shell.rce"), project())
        self.assertFalse(verdict["allowed"])

    def test_allowlist_nonempty_blocks_others(self):
        policy.save_policy({"tools": {"allow": ["http_probe"]}})
        okay = policy.check(task("http_probe"), project())
        blocked = policy.check(task("analysis", "passive"), project())
        self.assertTrue(okay["allowed"])
        self.assertTrue(blocked["need_approval"])  # 有违规但可走审批

    def test_empty_allowlist_allows_all(self):
        self.assertTrue(policy.check(task("port_scan", "active"), project())["allowed"])


class TestTargetRules(PolicyTestBase):
    def test_denied_cidr_blocks(self):
        verdict = policy.check(task(target="http://169.254.169.254/latest/meta-data"), project(["169.254.169.254"]))
        self.assertFalse(verdict["allowed"])
        self.assertIn("禁用网段", verdict["reason"])

    def test_allowed_cidr_restricts(self):
        policy.save_policy({"targets": {"allow_cidr": ["10.0.0.0/8"]}})
        inside = policy.check(task(target="http://10.1.2.3"), project(["10.1.2.3"]))
        outside = policy.check(task(target="http://192.168.1.5"), project(["192.168.1.5"]))
        self.assertTrue(inside["allowed"])
        self.assertTrue(outside["need_approval"])

    def test_denied_port_requires_approval(self):
        verdict = policy.check(task(target="http://127.0.0.1:22"), project())
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])
        self.assertIn("禁用端口", verdict["reason"])

    def test_scan_port_list_is_not_approval_gated(self):
        """扫描管理端口是「发现」动作：连一下 22/3389 看开不开，不该卡审批。"""
        verdict = policy.check(task("port_scan", "active", ports=[80, 3389]), project())
        self.assertTrue(verdict["allowed"], verdict["reason"])

    def test_direct_target_on_denied_port_still_gated(self):
        """直连管理端口（http_probe 打 :22）仍然要审批。"""
        verdict = policy.check(task("http_probe", "passive", target="http://127.0.0.1:22"), project())
        self.assertTrue(verdict["need_approval"])

    def test_denied_suffix(self):
        policy.save_policy({"targets": {"deny_suffix": ["internal.corp"]}})
        verdict = policy.check(task(target="http://db.internal.corp"), project(["db.internal.corp"]))
        self.assertTrue(verdict["need_approval"])


class TestWindow(PolicyTestBase):
    def test_disabled_window_always_open(self):
        ok, _ = policy._in_window({"enabled": False}, datetime(2026, 1, 1, 3, 0))
        self.assertTrue(ok)

    def test_inside_normal_window(self):
        window = {"enabled": True, "days": [1, 2, 3, 4, 5, 6, 7], "start": "09:00", "end": "18:00"}
        ok, _ = policy._in_window(window, datetime(2026, 3, 4, 10, 30))  # 周三
        self.assertTrue(ok)

    def test_outside_normal_window(self):
        window = {"enabled": True, "days": [1, 2, 3, 4, 5, 6, 7], "start": "09:00", "end": "18:00"}
        ok, reason = policy._in_window(window, datetime(2026, 3, 4, 22, 0))
        self.assertFalse(ok)
        self.assertIn("22:00", reason)

    def test_overnight_window_before_midnight(self):
        window = {"enabled": True, "days": [1, 2, 3, 4, 5, 6, 7], "start": "22:00", "end": "06:00"}
        self.assertTrue(policy._in_window(window, datetime(2026, 3, 4, 23, 30))[0])

    def test_overnight_window_after_midnight(self):
        window = {"enabled": True, "days": [1, 2, 3, 4, 5, 6, 7], "start": "22:00", "end": "06:00"}
        self.assertTrue(policy._in_window(window, datetime(2026, 3, 4, 2, 0))[0])

    def test_overnight_window_noon_closed(self):
        window = {"enabled": True, "days": [1, 2, 3, 4, 5, 6, 7], "start": "22:00", "end": "06:00"}
        self.assertFalse(policy._in_window(window, datetime(2026, 3, 4, 12, 0))[0])

    def test_wrong_weekday_blocks(self):
        window = {"enabled": True, "days": [1], "start": "00:00", "end": "23:59"}  # 仅周一
        self.assertFalse(policy._in_window(window, datetime(2026, 3, 4, 10, 0))[0])  # 周三


class TestRateLimit(PolicyTestBase):
    def test_limiter_counts_active_only(self):
        policy.save_policy({"rate": {"active_per_minute": 2}})
        self.assertTrue(policy.check(task("port_scan", "active"), project())["allowed"])
        self.assertTrue(policy.check(task("port_scan", "active"), project())["allowed"])
        third = policy.check(task("port_scan", "active"), project())
        self.assertFalse(third["allowed"])
        self.assertTrue(third["rate_limited"])

    def test_passive_not_counted(self):
        policy.save_policy({"rate": {"active_per_minute": 1}})
        for _ in range(5):
            self.assertTrue(policy.check(task("http_probe", "passive"), project())["allowed"])

    def test_zero_means_unlimited(self):
        policy.save_policy({"rate": {"active_per_minute": 0}})
        for _ in range(10):
            self.assertTrue(policy.check(task("port_scan", "active"), project())["allowed"])

    def test_limiter_is_per_project(self):
        limiter = policy.RateLimiter()
        self.assertTrue(limiter.consume("p1", 1))
        self.assertFalse(limiter.consume("p1", 1))
        self.assertTrue(limiter.consume("p2", 1))

    def test_usage_reports_window_size(self):
        limiter = policy.RateLimiter()
        limiter.consume("p1", 5)
        limiter.consume("p1", 5)
        self.assertEqual(limiter.usage("p1"), 2)


class TestPolicySnapshot(PolicyTestBase):
    def test_snapshot_shape(self):
        snap = policy.snapshot()
        self.assertIn("policy", snap)
        self.assertIn("runtime", snap)
        self.assertIn("limit_per_minute", snap["runtime"])


class TestAllTargetsChecked(PolicyTestBase):
    """黑名单必须逐条检查 payload.targets，不能只看 payload.target。

    审计发现：执行侧 security.targets_of 优先取 targets（复数），策略侧却只读
    target（单数）—— 把禁用 IP 塞进 targets、target 留干净值即可穿透黑名单。
    """
    def test_deny_cidr_hits_secondary_target(self):
        policy.save_policy({"targets": {"deny_cidr": ["127.0.0.0/8"]}})
        # target 留空/干净，恶意目标只在 targets 里
        t = task("port_scan", "active", "", targets=["http://127.0.0.1:8000"])
        v = policy.check(t, project(pid="pj_test"))
        self.assertFalse(v["allowed"])
        self.assertIn("deny_cidr", str(v.get("violations")))

    def test_deny_suffix_hits_secondary_target(self):
        policy.save_policy({"targets": {"deny_suffix": [".internal"]}})
        t = task("port_scan", "active", "", targets=["http://evil.internal"])
        v = policy.check(t, project(pid="pj_test"))
        self.assertFalse(v["allowed"])
        self.assertIn("deny_suffix", str(v.get("violations")))


if __name__ == "__main__":
    unittest.main()
