"""无损省 Token 四项代码级优化的专项验证与防退化测试。

覆盖范围：
1. 执行端提示词前缀缓存友好重排（静态规则 + findings 契约 + 项目信息 + MCP 教程 + ROE/方法论前置）
2. 上游产出末尾重复 findings JSON 代码块剥离（保留普通代码块、保留结论散文、补齐置信度与位置标签）
3. 普通叶子任务（role=executor）编排块精简（保留 create_child 与同伴边界，lead/branch 保持完整）
4. 第 2+ 轮目标驱动续跑规划省略首轮大型静态参考块（外部能力情报 + 全量攻击面目录）
"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from backend import db
from backend import engine as engine_mod
from backend.master import agent_plan
from tools import bridge_agent as ba


class TestPrefixCachePromptOrdering(unittest.TestCase):
    def _make_job(self, task_id: str, title: str, desc: str, upstream_out: str) -> dict:
        return {
            "execution_id": f"ex_{task_id}",
            "project": {
                "id": "pj_cache",
                "name": "前缀缓存项目",
                "goal": "对授权 Web 服务做认证与越权评估",
                "targets": ["http://10.0.0.8:8080"],
                "mcp_servers": ["burp"],
            },
            "task": {
                "id": task_id,
                "title": title,
                "description": desc,
                "objective": f"完成 {title}",
                "deliverable": f"{title} 证据报告",
                "acceptance": "给出原始请求与响应片段",
                "capability": "vuln_probe",
                "risk": "active",
                "constraints": [f"仅测试 {title} 相关接口"],
                "payload": {"lane": 1, "lane_label": title, "hint": task_id},
            },
            "context": {
                "roe": "严禁拒绝服务与写入破坏；速率不超过 4 req/s。",
                "playbook": "PTES 方法论摘要：" + ("鉴权与会话检查要点；" * 60),
                "tool_guidelines": "所有 HTTP 探测保留最小回显。",
                "credentials": {"test_user": "alice / Pass_123"},
                "upstream": [{
                    "title": f"前置侦察-{task_id}",
                    "capability": "recon",
                    "output": upstream_out,
                    "findings": [],
                }],
            },
        }

    def test_same_project_tasks_share_long_static_and_project_prefix(self):
        fake_mcp = [{"name": "burp", "tool_names": ["proxy_history", "http_send_request", "repeater_send"]}]
        with patch.object(ba, "_mcp_project_tools", return_value=fake_mcp):
            p1 = ba.build_prompt(
                self._make_job("tk_alpha", "登录接口审计", "检查 /api/login 弱口令与枚举", "发现 /api/login"),
                "http://127.0.0.1:8890",
            )["text"]
            p2 = ba.build_prompt(
                self._make_job("tk_beta", "订单越权测试", "检查 /api/orders/{id} 水平越权", "发现 /api/orders/101"),
                "http://127.0.0.1:8890",
            )["text"]

        shared = os.path.commonprefix([p1, p2])
        # 静态规则 + findings 契约 + 项目/目标/范围 + MCP 完整教程 + ROE/playbook/准则/凭据 全部位于公共前缀内
        self.assertGreater(len(shared), 2800)
        for must_in_prefix in (
            "只做授权范围内的事",
            "## 交付格式（硬性）",
            "项目：前缀缓存项目",
            "【可用的 Burp 工具",
            "repeater_send",
            "### 交战规则",
            "### 方法论",
            "### 工具使用准则",
            "### 本项目凭据",
        ):
            self.assertIn(must_in_prefix, shared, f"公共缓存前缀缺少：{must_in_prefix}")

        # 各自任务 ID 与动态要求仍在尾部准确送达，不会串号
        self.assertIn("task_id=tk_alpha", p1)
        self.assertIn('本任务 MCP 调用 task_id："tk_alpha"', p1)
        self.assertNotIn("tk_beta", p1)
        self.assertIn("task_id=tk_beta", p2)
        self.assertIn('本任务 MCP 调用 task_id："tk_beta"', p2)
        self.assertNotIn("tk_alpha", p2)

    def test_clip_middle_preserves_head_contract_and_tail_assignment(self):
        job = self._make_job("tk_long", "超长上游压测", "验证 /api/export 注入", "上游长文" * 3000)
        text = ba.build_prompt(job)["text"]
        clipped = ba._clip_middle(text, 7000)
        self.assertIn("## 交付格式（硬性）", clipped)
        self.assertIn("只做授权范围内的事", clipped)
        self.assertIn("验证 /api/export 注入", clipped)
        self.assertIn("验收标准：给出原始请求与响应片段", clipped)


class TestUpstreamFindingsDeduplication(unittest.TestCase):
    def test_strips_duplicate_findings_fence_but_keeps_regular_code_fences_and_metadata(self):
        dup_json = json.dumps({
            "findings": [{
                "title": "订单水平越权",
                "severity": "high",
                "confidence": "confirmed",
                "target": "http://10.0.0.8:8080",
                "location": "GET /api/orders/1002",
                "detail": "使用普通用户 alice 的会话可读取 bob 的订单详情与手机号。",
                "repro": "替换路径参数 order_id=1002",
                "evidence": {"request": "GET /api/orders/1002 HTTP/1.1", "response": "HTTP/1.1 200 OK ..."},
            }]
        }, ensure_ascii=False, indent=2)
        upstream_prose = (
            "已完成订单模块鉴权核查，发现 `/api/orders/{id}` 未校验归属人。\n\n"
            "接口正常响应样例：\n"
            "```json\n"
            '{"code": 0, "schema": "order.v1"}\n'
            "```\n\n"
            f"```json\n{dup_json}\n```"
        )
        ctx = {
            "upstream": [{
                "title": "订单鉴权探测",
                "capability": "vuln_probe",
                "output": upstream_prose,
                "findings": [{
                    "title": "订单水平越权",
                    "severity": "high",
                    "confidence": "confirmed",
                    "target": "http://10.0.0.8:8080",
                    "location": "GET /api/orders/1002",
                    "detail": "使用普通用户 alice 的会话可读取 bob 的订单详情与手机号。",
                }],
            }]
        }
        rendered = ba._context_block(ctx)
        # 结构化行补齐了置信度与目标位置
        self.assertIn("- [HIGH/confirmed] 订单水平越权 (http://10.0.0.8:8080 GET /api/orders/1002)：", rendered)
        # 正文散文与普通业务 JSON 代码块完整保留
        self.assertIn("已完成订单模块鉴权核查", rendered)
        self.assertIn('"schema": "order.v1"', rendered)
        # 末尾重复的 findings JSON 块被剥离
        self.assertNotIn('"repro": "替换路径参数 order_id=1002"', rendered)
        self.assertNotIn('"findings": [', rendered)

    def test_engine_strip_preserves_unextracted_and_strips_empty_or_extracted(self):
        empty_fence = '结论：未发现异常。\n\n```json\n{"findings": []}\n```'
        self.assertEqual(engine_mod._strip_findings_fence(empty_fence, has_findings=False), "结论：未发现异常。")

        non_empty = '结论：有问题。\n\n```json\n{"findings": [{"title": "X", "severity": "low"}]}\n```'
        # 若结构化列表为空（未提取），兜底不剥离，绝不丢信息
        self.assertIn('"findings"', engine_mod._strip_findings_fence(non_empty, has_findings=False))
        # 已提取进 findings 字段时正常剥离，把 _trim_upstream 尾部预算留给真正的结论正文
        self.assertNotIn('"findings"', engine_mod._strip_findings_fence(non_empty, has_findings=True))


class TestExecutorOrchestrationCompaction(unittest.TestCase):
    def _roster(self) -> list[dict]:
        return [
            {
                "name": f"Agent-{i}",
                "kind": "cli",
                "accept": ["analysis", "review"] if i % 2 == 0 else ["不限"],
                "strengths": "擅长大规模代码审计、复杂鉴权链路推演、请求重放与多维交叉验证。" * 4,
            }
            for i in range(6)
        ]

    def _api(self) -> dict:
        return {
            "create_child": "POST /api/tasks/{task_id}/children {goal, capability?, title?, executor?}",
            "list_children": "GET /api/tasks/{task_id}/children",
            "message": "POST /api/tasks/{task_id}/message {text}",
            "gate": "POST /api/tasks/{task_id}/gate {gate: continue|stop}",
        }

    def test_leaf_executor_is_compact_while_lead_keeps_full_details(self):
        exec_block = ba._context_block({
            "orchestration": {
                "role": "executor",
                "brief": "你可以派生分支（可选）……",
                "api": self._api(),
                "roster": self._roster(),
            }
        })
        lead_block = ba._context_block({
            "orchestration": {
                "role": "lead",
                "brief": "你是这条任务树的 lead：需要并行验证/取证时用 create_child 派生。",
                "api": self._api(),
                "roster": self._roster(),
            }
        })
        # 叶子 executor 保留 create_child 与同伴可执行边界，省略 lead 管理接口与长篇自述
        self.assertIn("create_child", exec_block)
        self.assertIn("Agent-0[analysis/review]", exec_block)
        self.assertIn("Agent-1", exec_block)
        self.assertNotIn("list_children", exec_block)
        self.assertNotIn("擅长大规模代码审计", exec_block)
        self.assertLess(len(exec_block), len(lead_block) * 0.35)

        # lead 角色保持 100% 完整编排说明
        self.assertIn("你在任务树里的角色：lead", lead_block)
        self.assertIn("list_children", lead_block)
        self.assertIn("gate", lead_block)
        self.assertIn("擅长大规模代码审计", lead_block)


class TestContinuationPlanPromptSlimming(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self._old_freedom = db.get_setting("agent.freedom", "true")
        db.set_setting("agent.freedom", "true")

    def tearDown(self):
        db.set_setting("agent.freedom", self._old_freedom)

    def test_round2_omits_static_intel_and_full_checklist_but_round1_keeps_them(self):
        project = {
            "id": "pj_round_slim",
            "name": "多轮规划瘦身验证",
            "goal": "全面测试目标站点认证与文件下载接口",
            "targets": ["https://target.example.com"],
            "mode": "agent",
        }
        roster = [
            {"id": "ag_1", "name": "Claude Code", "is_master": True, "max_concurrency": 2,
             "meta": {"strengths": "代码审计与全局归纳"}},
            {"id": "ag_2", "name": "DeepSeek Harness", "is_master": False, "max_concurrency": 3,
             "meta": {"strengths": "命令行主动探测与脚本验证"}},
        ]
        p_round1 = agent_plan.build_prompt(project, roster)
        p_round2 = agent_plan.build_prompt(
            project,
            roster,
            round_note="## 目标驱动循环 · 第 2 轮\n未覆盖资产：https://target.example.com/api/download",
        )

        # 首轮完整保留外部能力情报与全量攻击面参考视图
        self.assertIn("【外部能力情报 · 各终端渗透测试能力评估", p_round1)
        self.assertIn("【攻击面参考视图 · 来自技能包漏洞目录", p_round1)

        # 第 2+ 轮省略大型静态块，保留实时花名册、续轮账本与输出 JSON 规范
        self.assertNotIn("【攻击面参考视图 · 来自技能包漏洞目录", p_round2)
        self.assertNotIn("【外部能力情报 · 各终端渗透测试能力评估", p_round2)
        self.assertIn("Claude Code（你自己）", p_round2)
        self.assertIn("DeepSeek Harness", p_round2)
        self.assertIn("目标驱动循环 · 第 2 轮", p_round2)
        self.assertIn("/api/download", p_round2)
        self.assertIn('"steps"', p_round2)
        # 续轮提示词体积显著下降（仅 2 个终端时加上 round_note 仍净省 1400+ 字符，4-6 终端省 2500+ 字符）
        self.assertGreater(len(p_round1) - len(p_round2), 1200)


if __name__ == "__main__":
    unittest.main()
