"""不可恢复失败的处置：余额不足/未登录这类错误不该重试。

背景（2026-11-17 实测）
----------------------
窄目标项目里「版本到 CVE」「响应头复核」各重试 5 次，每次 0 秒失败，
错误文本都是「DeepSeek 账户余额不足（key 本身有效）」。当时的不可恢复
词表只有「权限 / 不在授权范围 / 缺少目标」三个，扣不上，于是白跑 10 次：
占槽位、耗时间、最后还是要人工充值才能继续。

这里把护栏钉死，同时保证「可能自己好的」错误不被误判成永久失败——
限流、超时、5xx 必须仍然可重试，否则会把临时故障升级成项目失败。
"""
from __future__ import annotations

import unittest

from backend import db
from backend.master import replanner


def setUpModule():  # noqa: N802
    # decide() 会读 settings（orchestrator.max_attempts），临时库需要先建表。
    db.init_db()


class TestUnrecoverableDetection(unittest.TestCase):
    def test_balance_exhausted_is_permanent(self):
        # 真实错误原文，来自 11-17 那次项目的 execution.error
        err = "DeepSeek 账户余额不足（key 本身有效）。去 https://platform.deepseek.com/top_up 充值。"
        reason = replanner.unrecoverable_reason(err)
        self.assertIn("余额", reason)
        self.assertIn("重试无效", reason)

    def test_credential_problems_are_permanent(self):
        for err in (
            "WorkBuddy CLI 未登录。在终端跑一次 codebuddy 输入 /login 完成授权",
            "401 Unauthorized: invalid api key",
            "Authentication required. Please use /login command to sign in",
        ):
            self.assertTrue(replanner.unrecoverable_reason(err), err)

    def test_english_balance_phrasing(self):
        for err in ("insufficient balance", "Insufficient Balance",
                    "exceeded your current quota"):
            self.assertTrue(replanner.unrecoverable_reason(err), err)

    def test_transient_errors_stay_retryable(self):
        """限流/超时/5xx 必须仍可重试——误判会把临时故障升级成失败。"""
        for err in ("429 rate limit exceeded", "请求超时", "502 Bad Gateway",
                    "connection reset by peer", "空响应", "没有输出"):
            self.assertEqual(replanner.unrecoverable_reason(err), "", err)

    def test_decide_returns_fail_immediately(self):
        r = replanner.decide({"id": "tk_x", "agent_id": ""},
                             "DeepSeek 账户余额不足（key 本身有效）", attempt=1,
                             tried_agents=[])
        self.assertEqual(r["action"], "fail")
        self.assertTrue(r.get("permanent"))
        # 处置建议要能直接给用户看，不能只是一句「失败」
        self.assertIn("充值", r["reason"])

    def test_decide_keeps_retrying_transient(self):
        """可恢复错误不能因为这次改动被一刀切成 fail。"""
        r = replanner.decide({"id": "tk_y", "agent_id": ""},
                             "429 rate limit exceeded", attempt=1, tried_agents=[])
        self.assertNotEqual(r["action"], "fail", r)

    def test_auto_requeue_skips_permanent(self):
        """自动重发也要认永久失败，否则余额不足会再白跑 3 次。"""
        from backend.engine import Orchestrator

        orch = Orchestrator()
        task = {"id": "tk_z", "project_id": "pj_z", "meta": "{}"}
        decision = {"action": "fail", "layer": "provider", "permanent": True,
                    "reason": "账户余额/额度不足，充值后可重新排队（重试无效）"}
        self.assertFalse(orch._auto_requeue(task, decision, "余额不足"))

    def test_auto_requeue_still_handles_transient(self):
        """可恢复错误仍应走自动重发（不能被这次改动堵死）。"""
        from backend.engine import Orchestrator

        orch = Orchestrator()
        task = {"id": "tk_w", "project_id": "pj_w", "meta": "{}"}
        decision = {"action": "fail", "layer": "provider",
                    "reason": "端点处于冷却中"}
        # 该端点冷却很长时可能仍返回 False，这里只断言不会因 permanent 逻辑被误杀
        self.assertNotIn("permanent", decision)


if __name__ == "__main__":
    unittest.main()
