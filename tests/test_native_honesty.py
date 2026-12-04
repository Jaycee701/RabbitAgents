"""内置执行器诚实性：没有实现的 capability 绝不能报「完成」。

背景（真实渗透的底线）
--------------------
`vuln_probe` / `exploit` / `code_review` 等能力在 registry 与 security 表里
**登记了动作类与风险级**，但 `NATIVE_TOOLS` 里并没有对应实现。
早先 `NativeRuntime.execute` 对未注册能力返回
`ok=True` + 「由 Native Agent 完成（无专用工具，执行通用流程）」，
而审查网关只对 analysis / report_writing 检查占位输出 ——
结果就是任务一路绿灯判 Completed，报告写着「已验证」，实际一个 payload 都没发。

这组测试守两条：
1. 执行器对未实现能力必须 `ok=False`；
2. 审查网关对占位整句必须判不通过（给外部 Agent 兜底）。
"""
from __future__ import annotations

import unittest

from backend import db, runtimes
from backend.master import reviewer


class TestNativeHonesty(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.rt = runtimes.NativeRuntime()

    def _run(self, cap: str) -> dict:
        return self.rt.execute(
            {"capability": cap, "title": "验证SQL注入", "payload": {}, "id": "tk_x"},
            {"id": "ag_x", "name": "本地"},
            {"upstream": []},
        )

    def test_unimplemented_capability_fails(self):
        """没有实现的能力必须失败 —— 假成功是本组测试的核心防线。"""
        r = self._run("code_review")
        self.assertFalse(r["ok"], "没有实现的能力绝不能报完成")
        self.assertTrue(r["data"].get("not_implemented"))
        self.assertIn("code_review", r["output"])

    def test_all_registered_but_missing_capabilities_fail(self):
        for cap in ("exploit", "code_review", "data_analysis",
                    "reasoning", "planning", "container_exec", "generic"):
            with self.subTest(cap=cap):
                self.assertFalse(self._run(cap)["ok"])

    def test_vuln_probe_is_implemented(self):
        """vuln_probe 现在有真实实现：缺目标要报「缺少目标地址」而不是「未实现」。"""
        self.assertIn("vuln_probe", runtimes.NATIVE_TOOLS)
        r = self._run("vuln_probe")
        self.assertFalse(r["ok"])  # 没有目标 → 失败，但不是假成功
        self.assertNotIn("not_implemented", r["data"])

    def test_implemented_capability_still_works(self):
        """已实现的工具不受影响 —— 不能为了堵假成功把正常能力也毙了。"""
        r = self.rt.execute(
            {"capability": "recon", "title": "解析", "payload": {"target": "http://127.0.0.1"}},
            {"id": "ag_x", "name": "本地"}, {"upstream": []},
        )
        self.assertTrue(r["ok"])
        self.assertIn("addresses", r.get("data") or {})

    def test_mcp_capability_not_swallowed(self):
        """mcp: 前缀走网关，不落到「未实现」分支。"""
        # 未配置 MCP Server 时网关会抛错，但结果必须是 ok=False 而不是假成功
        r = self._run("mcp:nonexistent:tool")
        self.assertFalse(r["ok"])


class TestReviewerPlaceholder(unittest.TestCase):
    def test_placeholder_sentence_rejected_for_any_capability(self):
        """外部 Agent 也可能回占位句；不管什么能力都不能算完成。"""
        text = "[验证SQL注入] 由 Native Agent 完成（无专用工具，执行通用流程）"
        for cap in ("vuln_probe", "exploit", "code_review", "http_probe", "agent_task"):
            with self.subTest(cap=cap):
                got = reviewer.review({"capability": cap}, {"ok": True, "output": text, "data": {}})
                self.assertFalse(got["passed"], got["verdict"])

    def test_summary_quoting_placeholder_is_not_rejected(self):
        """汇总节点引用上游占位句属正常，不能被通用规则误杀。"""
        text = ("汇总 3 个上游结论：\n"
                "- 侦察：目标解析地址 127.0.0.1\n"
                "- 探测：[验证] 由 Native Agent 完成（无专用工具，执行通用流程）\n"
                "- 审计：安全评分 83/100")
        got = reviewer.review({"capability": "report_writing"},
                              {"ok": True, "output": text, "data": {}})
        self.assertTrue(got["passed"], got["verdict"])

    def test_real_output_still_passes(self):
        got = reviewer.review(
            {"capability": "http_probe"},
            {"ok": True,
             "output": "GET /api/health -> HTTP 200，12ms，Server=RabbitAgents",
             "data": {"status": 200, "url": "http://127.0.0.1/api/health"}},
        )
        self.assertTrue(got["passed"], got["verdict"])


if __name__ == "__main__":
    unittest.main()
