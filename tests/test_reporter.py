"""报告回填：当 Agent 没把发现/风险结构化落到 output_data 时，
从主 Agent 的 report_writing 叙述报告 §3 表 / 总体结论句抽回来，
避免顶层「综合风险：-（0/100）」「关键发现：本轮未发现确定性问题」与正文矛盾。

复现案例：pj_33735ac13b —— 正文说「总体结论：中危（Medium）」+ 10 条发现，
但顶层两处却显示默认值。

安全约定：本测试通过 tests/__init__.py 把数据目录指到临时目录，绝不碰真实 data/。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db, templates
from backend.master import reporter

# 与主 Agent 标准产出同构的精简夹具（结论句 + §3 风险分级总表）。
REPORT_TEXT = """# 测试最终报告

> **总体结论：中危（Medium）**。共 10 个去重后的可信结论：中危 1、低危 5、低/信息 2、信息 2。

## 1.2 风险分布

| 等级 | 数量 | 条目 |
|---|---:|---|
| 中 | 1 | D1 |
| 低 | 5 | D3、D4、D7、D8、D9 |
| 低/信息 | 2 | D5、D6 |
| 信息 | 2 | D2、D10 |
| **合计** | **10** | — |

## 3. 风险分级总表

> 排序：先按等级，再按 CVSS/可利用性。

| 排序 | ID | 发现 | 位置 | 等级 | CVSS 3.1 | 复核状态 | 优先级 |
|---:|---|---|---|---|---|---|---|
| 1 | D1 | `/phpinfo.php` 未鉴权公开，泄露内网/主机/路径/组件与 PHP 配置 | `https://www.example.com/phpinfo.php` | **中** | **5.3** `AV:N/AC:L/PR:N/UI:N/S:U/C:L/I:N/A:N` | 保留，证据完整 | P0 |
| 2 | D4 | `PHPSESSID` 缺 `Secure`/`HttpOnly`/`SameSite` | 登录页 `Set-Cookie` | 低 | **4.2** `AV:N/AC:H/PR:N/UI:R/S:U/C:L/I:L/A:N` | 保留 | P1 |
| 3 | D3 | `Server`/`X-Powered-By` 精确版本泄露 + EOL 组件 | 全部 HTTPS 响应 | 低 | **3.7** | 保留 | P1/P2 |
| 4 | D9 | TLS 1.0/1.1 仍被接受（结构化证据，待命令复现） | `www.example.com:443` | 低（有条件） | 参考 **4.8**（未计总分） | 已观察 | P1 |
| 5 | D7 | 登录表单无 CSRF token | `POST /user_login.php` | 低 | —（Login CSRF，利用链未验证） | 保留 | P2 |
| 6 | D8 | 预置 SID 被接受、失败登录不轮换 | `PHPSESSID` 会话处理 | 低（潜在） | —（登录后轮换未测） | 保留为潜在 | P1 |
| 7 | D6 | 无验证码已确认；账户锁定/长窗口限速未确认 | `POST /user_login.php` | 低/信息 | — | 部分确认/待确认 | P1 |
| 8 | D5 | 安全响应头整体缺失（HSTS/CSP/XFO/XCTO/Referrer-Policy） | 登录页及同源响应 | 低/信息 | —（加固项，不单独计分） | 保留 | P1 |
| 9 | D2 | `/test.php` 遗留测试页可访问 | `https://www.example.com/test.php` | 信息 | — | 保留为信息性 | P3 |
| 10 | D10 | `25/tcp` 对外 open，SMTP 身份未确认 | `203.0.113.10:25` | 信息 | — | 资产观察 | P3 |

---

## 4. 漏洞详情
"""


class TestFallbackExtractors(unittest.TestCase):
    """纯函数级：不依赖 DB，直接喂报告正文。"""

    def test_extract_risk_level_and_score(self):
        risk = reporter._extract_risk_from_report(REPORT_TEXT)
        self.assertEqual(risk["risk_level"], "中危（Medium）")
        self.assertTrue(1 <= risk["risk_score"] <= 100)
        self.assertEqual(risk["risk_source"], "report_fallback")

    def test_no_conclusion_returns_empty(self):
        self.assertEqual(reporter._extract_risk_from_report("没有任何结论句的报告。"), {})

    def test_extract_ten_findings(self):
        fs = reporter._extract_findings_from_report(REPORT_TEXT)
        self.assertEqual(len(fs), 10)
        ids = {f["id"] for f in fs}
        self.assertEqual(ids, {f"D{i}" for i in range(1, 11)})

    def test_finding_severity_normalized(self):
        fs = reporter._extract_findings_from_report(REPORT_TEXT)
        sev = {templates.normalize_severity(f["severity_raw"]) for f in fs}
        self.assertEqual(sev, {"medium", "low", "info"})

    def test_finding_cvss_and_priority_captured(self):
        fs = {f["id"]: f for f in reporter._extract_findings_from_report(REPORT_TEXT)}
        self.assertEqual(fs["D1"]["cvss"], "5.3")
        self.assertEqual(fs["D1"]["priority"], "P0")
        self.assertEqual(fs["D7"]["cvss"], "")  # 「—（...）」无数字

    def test_extract_findings_returns_empty_without_table(self):
        self.assertEqual(reporter._extract_findings_from_report("只有结论没有 §3 表的报告。"), [])

    def test_normalize_severity_strips_parens_and_mixed(self):
        # 主 Agent 报告里常见的混合/带限定词等级
        self.assertEqual(templates.normalize_severity("低（有条件）"), "low")
        self.assertEqual(templates.normalize_severity("低（潜在）"), "low")
        self.assertEqual(templates.normalize_severity("低/信息"), "low")
        self.assertEqual(templates.normalize_severity("中等"), "medium")
        self.assertEqual(templates.normalize_severity("信息"), "info")
        self.assertEqual(templates.normalize_severity("High (Conditional)"), "high")


class TestReporterBuildContext(unittest.TestCase):
    """集成级：临时 DB 里造一个「无结构化 findings / 无 risk_assess」的项目。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("pj_rep", "渗透测试1", "授权评估", '["https://www.example.com/user_login.php"]', "agent", db.now(), db.now()),
        )
        # 5 个 agent_task（无 output_data.findings）+ 1 个 report_writing（含正文）
        self.task_ids = []
        for i, title in enumerate([
            "指纹识别与安全响应头审计", "暴露面端口扫描与敏感路径探测",
            "敏感信息泄露与前端资源审计", "登录接口弱口令与认证缺陷验证",
            "发现交叉复核与误报剔除",
        ]):
            tid = f"tk_{i}"
            self.task_ids.append(tid)
            db.insert(
                "INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,output,output_data,meta,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, "pj_rep", title, "agent_task", "Completed", "ag_a", 1,
                 "Successfully wrote to reports/x.md", "{}",
                 '{"order":%d}' % i, db.now(), db.now()),
            )
        db.insert(
            "INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,output,output_data,meta,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tk_rw", "pj_rep", "风险评估与最终报告汇总", "report_writing", "Completed", "ag_a", 1,
             REPORT_TEXT, "{}", '{"order":99}', db.now(), db.now()),
        )

    def test_collect_findings_falls_back_to_ten(self):
        fs = reporter.collect_findings("pj_rep")
        self.assertEqual(len(fs), 10)
        self.assertTrue(all(f.get("task") == "风险评估与最终报告汇总" for f in fs))

    def test_build_context_populates_risk_and_findings(self):
        ctx = reporter.build_context("pj_rep")
        self.assertEqual(ctx["risk_level"], "中危（Medium）")
        self.assertTrue(ctx["risk_score"] > 0)
        self.assertEqual(len(ctx["findings"]), 10)

    def test_rendered_security_report_no_longer_contradicts(self):
        body, used = templates.render("security", reporter.build_context("pj_rep"))
        self.assertEqual(used, "security")
        self.assertIn("中危", body)
        self.assertIn("D1", body)
        self.assertNotIn("本轮未发现确定性问题", body)
        self.assertNotIn("综合风险：**-**", body)


class TestPrimaryPathWins(unittest.TestCase):
    """当 Agent 真的结构化返回 findings 时，回填不应覆盖主路径。"""

    def setUp(self):
        db.init_db()
        db.reset_all()
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("pj_pri", "主路径优先", "goal", "[]", "agent", db.now(), db.now()),
        )
        db.insert(
            "INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,output,output_data,meta,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tk_p", "pj_pri", "结构化发现任务", "recon", "Completed", "ag_a", 1, "",
             '{"findings":[{"title":"暴露 phpinfo","severity":"high","detail":"信息泄露"}]}',
             '{"order":0}', db.now(), db.now()),
        )
        db.insert(
            "INSERT INTO tasks(id,project_id,title,capability,status,agent_id,attempts,output,output_data,meta,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tk_rw2", "pj_pri", "汇总", "report_writing", "Completed", "ag_a", 1,
             REPORT_TEXT, "{}", '{"order":99}', db.now(), db.now()),
        )

    def test_structured_findings_take_precedence(self):
        fs = reporter.collect_findings("pj_pri")
        self.assertEqual(len(fs), 1)
        self.assertEqual(fs[0]["title"], "暴露 phpinfo")


if __name__ == "__main__":
    unittest.main()
