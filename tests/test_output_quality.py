"""产质与风险评分的两道护栏。

背景（2026-11-17 实测，项目「渗透测试2」）
------------------------------------------
1. 「被动侦察与站点指纹」输出 `"41\\nsaved"`（9 个字符），被判 Completed、
   findings 0 条。那是命令回显不是结论，下游复核节点只能对着它猜。
   根因：`_too_short` 的阈值是 8 字符，9 > 8 就放过了；自由模式又把
   「输出过短」降级成 warning，于是彻底没有拦截。
2. 报告顶层写着「综合风险：-（0/100）」，而正文有 25 条 HIGH。
   根因：既没有 risk_assess 任务，正文也没写「总体风险：X」这种结论句，
   回填链路两条都断了，最后落到默认 0。

两处都改成「有依据就推导」，而不是「拿不到就填 0 / 放行」。
"""
from __future__ import annotations

import unittest

from backend import db
from backend.master import reporter, reviewer


def setUpModule():  # noqa: N802
    db.init_db()


class TestToolResidueDetection(unittest.TestCase):
    """短英文回显不能被当成交付物。"""

    def test_real_residue_from_incident(self):
        # 真实输出原文
        self.assertTrue(reviewer._looks_like_tool_residue(
            "41\nsaved", {"title": "被动侦察与站点指纹", "acceptance": "指纹清单与证据"}))

    def test_common_command_echoes(self):
        for out in ("saved", "Done", "success", "written\nok"):
            self.assertTrue(reviewer._looks_like_tool_residue(out, {"acceptance": "报告"}),
                            out)

    def test_short_chinese_conclusion_passes(self):
        """简短但成句的中文结论是合法交付。"""
        for out in ("未发现注入点", "目标仅开放 80/443", "无可利用路径，建议复核配置"):
            self.assertFalse(reviewer._looks_like_tool_residue(out, {"acceptance": "结论"}), out)

    def test_structured_short_output_passes(self):
        """JSON / 列表这类结构化短输出是整理过的结果。"""
        for out in ('{"ok": true}', "- a: 1\n- b: 2", "1. 完成\n2. 无风险", "# 结论"):
            self.assertFalse(reviewer._looks_like_tool_residue(out, {"acceptance": "结果"}), out)

    def test_task_asking_for_short_reply_passes(self):
        """任务明确要「只回复两个字」时，短就是要求。"""
        task = {"description": "只回复两个字：ok", "acceptance": "回复 ok"}
        self.assertFalse(reviewer._looks_like_tool_residue("ok", task))

    def test_long_output_never_flagged(self):
        self.assertFalse(reviewer._looks_like_tool_residue(
            "x" * 120, {"acceptance": "报告"}))


class TestReviewKeepsResidueBlocking(unittest.TestCase):
    """自由模式下，工具残留必须保持阻断（其余形态问题照旧降级）。"""

    def test_residue_blocks_even_in_free_mode(self):
        db.set_setting("agent.freedom", "true")
        task = {"id": "tk_r", "capability": "recon",
                "acceptance": "指纹清单", "deliverable": "清单"}
        result = {"ok": True, "output": "41\nsaved", "data": {}}
        out = reviewer.review(task, result)
        self.assertFalse(out["passed"], out)
        self.assertTrue(any("工具残留" in b for b in out["blocking"]), out)

    def test_plain_short_output_still_demoted(self):
        """别的短输出（非残留）在自由模式下仍然放行，不能一刀切。"""
        db.set_setting("agent.freedom", "true")
        task = {"id": "tk_s", "capability": "recon", "acceptance": "结论"}
        result = {"ok": True, "output": "未见异常", "data": {}}
        out = reviewer.review(task, result)
        self.assertTrue(out["passed"], out)


class TestRiskFromFindings(unittest.TestCase):
    """抽不到结论句时，用 findings 推导，而不是显示 0/100。"""

    def test_high_findings_give_high_risk(self):
        findings = ([{"severity": "high"}] * 24 + [{"severity": "medium"}] * 44
                    + [{"severity": "low"}] * 20 + [{"severity": "info"}] * 4)
        r = reporter._derive_risk_from_findings(findings)
        self.assertEqual(r["risk_source"], "findings_derived")
        self.assertIn("高", r["risk_level"])
        self.assertGreaterEqual(r["risk_score"], 70)

    def test_highest_severity_wins(self):
        """一条 critical 也足以把项目定为严重，不能按条数平均。"""
        r = reporter._derive_risk_from_findings(
            [{"severity": "critical"}] + [{"severity": "low"}] * 50)
        self.assertIn("严重", r["risk_level"])

    def test_no_findings_returns_empty(self):
        """没有发现时不要编一个等级出来。"""
        self.assertEqual(reporter._derive_risk_from_findings([]), {})
        self.assertEqual(reporter._derive_risk_from_findings([{"severity": "?"}]), {})

    def test_score_is_bounded(self):
        r = reporter._derive_risk_from_findings([{"severity": "critical"}] * 200)
        self.assertLessEqual(r["risk_score"], 100)
        self.assertGreater(r["risk_score"], 0)


if __name__ == "__main__":
    unittest.main()
