"""报告模板：内置三套、占位符替换、未知模板回落、自定义模板。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from backend import db, templates


class TemplateDirMixin:
    """把自定义模板目录指到临时目录。

    以前 setUp 直接 rmtree(config.ROOT / "templates") —— 那是仓库里真实的自定义
    模板目录，跑一次测试就会把用户的模板删光。
    """

    def _isolate(self) -> None:
        self._old_dir = templates.CUSTOM_DIR
        self._tmp = Path(tempfile.mkdtemp(prefix="rabbit_tpl_"))
        templates.CUSTOM_DIR = self._tmp

    def _restore(self) -> None:
        templates.CUSTOM_DIR = self._old_dir
        shutil.rmtree(self._tmp, ignore_errors=True)


def ctx(**over):
    base = {
        "project": {"name": "演示项目", "goal": "做一件授权范围内的事", "targets": ["127.0.0.1"], "mode": "heuristic"},
        "tasks": [
            {"title": "指纹识别", "capability": "http_probe", "status": "Completed",
             "agent_id": "ag_native", "attempts": 1, "output": "Server: RabbitAgents\n状态码 200", "error": ""},
            {"title": "端口扫描", "capability": "port_scan", "status": "Failed",
             "agent_id": "ag_native", "attempts": 2, "output": "", "error": "连接超时"},
        ],
        "executions": [],
        "findings": [
            {"severity": "high", "title": "缺少 HSTS", "detail": "未返回 Strict-Transport-Security", "task": "安全响应头审计"},
            {"severity": "low", "title": "Server 头暴露", "detail": "返回了版本号", "task": "安全响应头审计"},
        ],
        "risk": {"risk_level": "中", "risk_score": 45},
        "risk_level": "中",
        "risk_score": 45,
        "generated_at": "2026-01-01T10:00:00+08:00",
        "stats": {"total": 2, "completed": 1, "failed": 1, "executions": 2,
                  "avg_latency": 120, "agents": "Native Agent", "mode": "heuristic", "tokens": 0},
    }
    base.update(over)
    return base


class TestBuiltin(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        shutil.rmtree(templates.CUSTOM_DIR, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(templates.CUSTOM_DIR, ignore_errors=True)

    def test_list_has_four_builtins(self):
        """2026-11-17 新增 vuln（漏洞精要）：只讲漏洞+危害+复现，不带任务流水账。"""
        items = templates.list_templates()
        ids = {t["id"] for t in items if not t["custom"]}
        self.assertEqual(ids, {"security", "executive", "evidence", "vuln"})

    def test_security_contains_core_sections(self):
        body, used = templates.render("security", ctx())
        self.assertEqual(used, "security")
        for section in ("执行摘要", "关键发现", "任务执行明细", "证据摘要", "执行统计"):
            self.assertIn(section, body)
        self.assertIn("演示项目", body)

    def test_findings_sorted_by_severity(self):
        body, _ = templates.render("security", ctx())
        self.assertLess(body.index("缺少 HSTS"), body.index("Server 头暴露"))

    def test_executive_is_shorter_and_keeps_decision(self):
        full, _ = templates.render("security", ctx())
        brief, used = templates.render("executive", ctx())
        self.assertEqual(used, "executive")
        self.assertLess(len(brief), len(full))
        self.assertIn("需要决策的事项", brief)
        self.assertIn("缺少 HSTS", brief)

    def test_evidence_only_includes_completed_output(self):
        body, used = templates.render("evidence", ctx())
        self.assertEqual(used, "evidence")
        self.assertIn("Server: RabbitAgents", body)
        # 失败任务不产生证据小节（执行明细表里仍会列出失败原因，那是应该保留的）
        self.assertNotIn("### 端口扫描", body)
        self.assertIn("| 端口扫描 | port_scan | Failed |", body)

    def test_unknown_template_falls_back(self):
        body, used = templates.render("does_not_exist", ctx())
        self.assertEqual(used, "security")
        self.assertIn("执行摘要", body)

    def test_no_findings_message(self):
        body, _ = templates.render("security", ctx(findings=[]))
        self.assertIn("未发现确定性问题", body)

    def test_empty_tasks_do_not_crash(self):
        body, _ = templates.render("security", ctx(tasks=[], stats={
            "total": 0, "completed": 0, "failed": 0, "executions": 0,
            "avg_latency": 0, "agents": "-", "mode": "heuristic", "tokens": 0}))
        self.assertIn("无可用证据", body)


class TestCustom(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        shutil.rmtree(templates.CUSTOM_DIR, ignore_errors=True)
        templates.CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
        (templates.CUSTOM_DIR / "daily.md").write_text(
            "<!-- desc: 每日简报 -->\n# {{project.name}} 日报\n风险 {{risk_level}} / {{risk_score}}\n\n{{findings_table}}\n",
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(templates.CUSTOM_DIR, ignore_errors=True)

    def test_listed_as_custom(self):
        items = {t["id"]: t for t in templates.list_templates()}
        self.assertIn("daily", items)
        self.assertTrue(items["daily"]["custom"])
        self.assertEqual(items["daily"]["description"], "每日简报")

    def test_placeholders_replaced(self):
        body, used = templates.render("daily", ctx())
        self.assertEqual(used, "daily")
        self.assertIn("# 演示项目 日报", body)
        self.assertIn("风险 中 / 45", body)
        self.assertNotIn("{{", body)

    def test_findings_injected(self):
        body, _ = templates.render("daily", ctx())
        self.assertIn("缺少 HSTS", body)


class TestVulnTemplate(unittest.TestCase):
    """漏洞精要模板：每条漏洞必须有危害 + 复现过程，且同源重复要合并。"""

    def _ctx(self, findings):
        from collections import Counter
        sev = Counter(f.get("severity") for f in findings)
        return {
            "project": {"name": "P", "goal": "G", "targets": ["http://x"]},
            "stats": {"total": 3, "completed": 3, "failed": 0},
            "findings": findings,
            "finding_stats": dict(sev, total=len(findings)),
            "risk_level": "高（High）", "risk_score": 80, "risk": {},
            "tasks": [], "executions": [], "generated_at": "",
        }

    def test_each_finding_has_impact_and_repro(self):
        f = {"title": "A 漏洞", "severity": "high", "confidence": "confirmed",
             "location": "/a.php", "detail": "影响说明正文",
             "repro": "curl -s http://x/a.php",
             "evidence": [{"request": "GET /a.php", "response": "200 OK"}]}
        md, tid = templates.render("vuln", self._ctx([f]))
        self.assertEqual(tid, "vuln")
        self.assertIn("**危害**", md)
        self.assertIn("影响说明正文", md)
        self.assertIn("**复现过程**", md)
        self.assertIn("curl -s http://x/a.php", md)
        self.assertIn("**证据**", md)

    def test_risk_line_shows_severity_counts(self):
        findings = ([{"severity": "high", "title": "h"}] * 24
                    + [{"severity": "medium", "title": "m"}] * 44
                    + [{"severity": "low", "title": "l"}] * 20)
        md, _ = templates.render("vuln", self._ctx(findings))
        self.assertIn("高危 24", md)
        self.assertIn("中危 44", md)
        self.assertIn("低危 20", md)

    def test_duplicates_merged(self):
        """同义变体应合并，并标注同源数量。"""
        findings = [
            {"title": "公告附件目录匿名索引，167 份文档可下载", "severity": "medium"},
            {"title": "公告附件目录可匿名索引并批量枚举", "severity": "medium"},
        ]
        md, _ = templates.render("vuln", self._ctx(findings))
        self.assertIn("同源合并", md)

    def test_low_severity_goes_to_list_not_expanded(self):
        findings = [{"title": "低危项", "severity": "low", "detail": "说明"}]
        md, _ = templates.render("vuln", self._ctx(findings))
        self.assertIn("## 低危与信息", md)
        self.assertNotIn("### 1. [LOW]", md, "低危不该逐条展开，会淹掉高危")


if __name__ == "__main__":
    unittest.main()


class TestCustomTemplateCrud(unittest.TestCase):
    """自定义报告模板：存 templates/<id>.md，内置不可覆盖、id 不可穿越。"""

    def setUp(self):
        from backend import templates

        self.t = templates

    def tearDown(self):
        self.t.delete_template("crud-demo")

    def test_save_list_delete_roundtrip(self):
        self.t.save_template("crud-demo", "演示", "# {{project.name}}")
        ids = [x["id"] for x in self.t.list_templates() if x["custom"]]
        self.assertIn("crud-demo", ids)
        self.assertTrue(self.t.delete_template("crud-demo"))
        self.assertNotIn("crud-demo", [x["id"] for x in self.t.list_templates()])

    def test_builtin_cannot_be_overwritten_or_deleted(self):
        with self.assertRaises(ValueError):
            self.t.save_template("security", "x", "body")
        with self.assertRaises(ValueError):
            self.t.delete_template("security")

    def test_id_is_sanitized_against_path_traversal(self):
        got = self.t.save_template("../../etc/passwd", "x", "body")
        self.assertNotIn("/", got["id"])
        self.assertNotIn("..", got["id"])
        self.t.delete_template(got["id"])

    def test_empty_body_rejected(self):
        with self.assertRaises(ValueError):
            self.t.save_template("crud-demo", "x", "   ")
