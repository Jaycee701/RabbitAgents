"""技能注入：同一 capability 命中多个 playbook 时全部注入。

守两条边界：
1. jiejieskill 纳入后必须真的进入 `agent_task` 任务上下文
   （早先只返回第一个匹配，加进来的技能看得见却用不上）；
2. 只有一个匹配的能力，返回值与旧版逐字节一致 ——
   不能因为改了拼接逻辑就影响其余六个技能的注入内容。
"""
from __future__ import annotations

import unittest

from backend import skills


class TestMultiPlaybookInjection(unittest.TestCase):
    def test_agent_task_includes_both_playbooks(self):
        body = skills.for_capability("agent_task")
        self.assertIn("外部 Agent 执行守则", body, "通用守则不能丢")
        self.assertIn("PTES", body, "jiejieskill 全流程方法论必须注入")
        self.assertIn("流程纪律", body)
        self.assertIn("清单完成度", body)

    def test_playbook_sources_are_marked(self):
        body = skills.for_capability("agent_task")
        self.assertIn("<!-- playbook: agent-task-playbook -->", body)
        self.assertIn("<!-- playbook: jiejieskill -->", body)
        self.assertIn("\n\n---\n\n", body)

    def test_pack_body_has_reference_index(self):
        """技能包注入的是「SKILL.md + 参考文件索引」，不是 references 全文。"""
        body = skills.for_capability("agent_task")
        self.assertIn("skills/jiejieskill/references/checklist.md", body)
        self.assertIn("skills/jiejieskill/scripts/xss_scan.py", body)
        # 参考文件正文不能被展开（否则一次注入几十万字符）
        ref = skills.SKILLS_DIR / "jiejieskill" / "references" / "web-vulns.md"
        if ref.exists():
            first_heading = next(
                (ln.strip() for ln in ref.read_text(encoding="utf-8").splitlines()
                 if ln.strip().startswith("#")), "")
            if first_heading:
                self.assertNotIn(first_heading, body)

    def test_references_are_not_registered_as_skills(self):
        """references/*.md 不是技能：没有 frontmatter，注册进来只会刷列表。"""
        names = {s["name"] for s in skills.list_skills()}
        self.assertIn("jiejieskill", names)
        self.assertNotIn("checklist", names)
        self.assertNotIn("web-vulns", names)
        files = {s["file"] for s in skills.list_skills()}
        self.assertIn("jiejieskill/SKILL.md", files)

    def test_single_match_unchanged(self):
        """单命中能力：返回值就是该技能正文，不加分隔、不加注释。"""
        for cap, name in (
            ("port_scan", "recon-playbook"),
            ("vuln_probe", "web-vuln-playbook"),
            ("code_review", "code-audit-playbook"),
            ("data_analysis", "data-analysis-playbook"),
            ("report_writing", "report-writing-playbook"),
        ):
            with self.subTest(cap=cap):
                body = skills.for_capability(cap)
                exact = next(s["body"] for s in skills.list_skills() if s["name"] == name)
                self.assertEqual(body, exact)

    def test_no_match_returns_empty(self):
        self.assertEqual(skills.for_capability("no-such-cap"), "")
        self.assertEqual(skills.for_capability(""), "")

    def test_custom_override_still_wins(self):
        """custom 同名覆盖 builtin 的机制不受拼接影响。"""
        custom = skills.SKILLS_DIR / skills.CUSTOM_SUBDIR
        custom.mkdir(parents=True, exist_ok=True)
        path = custom / "recon.md"
        path.write_text(
            "---\nname: recon-playbook\ndescription: custom\ncapabilities: port_scan\n---\n\n自定义打法\n",
            encoding="utf-8",
        )
        try:
            self.assertEqual(skills.for_capability("port_scan"), "自定义打法")
        finally:
            path.unlink(missing_ok=True)

    def test_all_capabilities_still_resolve(self):
        """全部已登记能力都能解析到非空正文。"""
        for cap in ("agent_task", "orchestrate", "code_review", "data_analysis",
                    "text_summarize", "recon", "http_probe", "header_audit",
                    "port_scan", "path_discover", "file_inventory", "analysis",
                    "risk_assess", "report_writing", "report", "vuln_probe"):
            with self.subTest(cap=cap):
                self.assertTrue(skills.for_capability(cap))


if __name__ == "__main__":
    unittest.main()
