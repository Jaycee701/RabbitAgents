"""发现验证闭环：open → verifying → verified / rejected。

为什么要有这层（用户反馈「这个项目闭环都没做好」）
----------------------------------------------
实测那个项目跑完后：92 条发现 **全部 open**、`finding.verified` 事件 0 次、
项目最终停在 Cancelled 且没有取消理由。也就是说——发现了、写报告了、
交付了，但**没有任何一条被发现被复现过**。

这一层补的就是这个断点：
1. 自报 confirmed ≠ 验证通过，两者必须分开记；
2. 验证者不能是发现者本人（自证不算）；
3. 状态机拦住「已驳回变回已验证」这类账实不符；
4. 报告首页必须显式声明还有多少条没复现；
5. 项目不能把「跑完了」冒充「做完了」。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from backend import db, ledger, verify

ROOT = Path(__file__).resolve().parent.parent


class _Base(unittest.TestCase):
    PID = "pj_verify"
    TK = "tk_src"

    def setUp(self):
        db.init_db()
        for a, n in (("ag_find", "Finder"), ("ag_ver", "Verifier")):
            if not db.q1("SELECT id FROM agents WHERE id=?", (a,)):
                db.x(
                    "INSERT INTO agents(id,name,kind,status,role,max_concurrency,registered_at,meta) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (a, n, "native", "online", "worker", 2, db.now(), db.jdumps({"accept": ["不限"]})),
                )
        if not db.q1("SELECT id FROM projects WHERE id=?", (self.PID,)):
            db.x("INSERT INTO projects(id,name,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                 (self.PID, "验证闭环测试", "验证", "Running", db.now(), db.now()))
        if not db.q1("SELECT id FROM tasks WHERE id=?", (self.TK,)):
            db.x("INSERT INTO tasks(id,project_id,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                 (self.TK, self.PID, "来源任务", "Completed", db.now(), db.now()))
        # 各用例共用同一个测试库，必须清掉上一个用例留下的发现，否则统计会叠加
        db.x("DELETE FROM findings WHERE project_id=?", (self.PID,))

    def _add(self, title: str, sev: str, conf: str, ev: dict | None = None) -> dict:
        ledger.record(self.PID, self.TK, [{
            "title": title, "severity": sev, "confidence": conf,
            "detail": "细节", "endpoint": f"https://t/{abs(hash(title)) % 999}",
            "evidence": ev or {},
        }], execution_id="ex_v", agent_id="ag_find")
        return dict(db.q1("SELECT * FROM findings WHERE project_id=? AND dedup_key=?",
                          (self.PID, ledger.dedup_key(title))) or {})


class TestNeedsVerification(_Base):
    def test_high_without_evidence_needs_verification(self):
        f = self._add("高危无证据", "high", "suspected")
        self.assertTrue(verify.needs_verification(f))
        # 有证据 + 自报 confirmed = 证据可复核，不占任务预算（口径见 needs_verification）
        f2 = self._add("高危有证据", "high", "confirmed",
                       {"request": "GET /x HTTP/1.1", "response": "200"})
        self.assertFalse(verify.needs_verification(f2))

    def test_medium_needs_verification_only_without_evidence(self):
        no_ev = self._add("中危没证据", "medium", "confirmed")
        self.assertTrue(verify.needs_verification(no_ev), "没证据的 medium 最可疑")
        has_ev = self._add("中危有证据", "medium", "confirmed",
                           {"request": "POST /a", "response": "500"})
        self.assertFalse(verify.needs_verification(has_ev))

    def test_low_never_queued(self):
        f = self._add("低危", "low", "confirmed", {"raw": "x"})
        self.assertFalse(verify.needs_verification(f), "low 不占验证预算")


class TestVerdictStateMachine(_Base):
    def test_cross_verification_rejected(self):
        """验证者不能是发现者本人 —— 自证不算验证。"""
        f = self._add("自证测试", "high", "suspected")
        with self.assertRaises(ValueError) as ctx:
            verify.mark_verdict(f["id"], "verified", by="ag_find")
        self.assertIn("自证", str(ctx.exception))

    def test_other_agent_can_verify(self):
        f = self._add("他人验证", "high", "suspected")
        out = verify.mark_verdict(f["id"], "verified", by="ag_ver", note="已复现")
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["verdict"], "verified")
        self.assertEqual(out["verdict_by"], "ag_ver")
        self.assertTrue(out["verdict_at"])

    def test_terminal_state_is_final(self):
        f = self._add("终态测试", "high", "suspected")
        verify.mark_verdict(f["id"], "verified", by="ag_ver")
        with self.assertRaises(ValueError):
            verify.mark_verdict(f["id"], "rejected", by="ag_ver")

    def test_reset_allows_reopen(self):
        f = self._add("重置测试", "high", "suspected")
        verify.mark_verdict(f["id"], "rejected", by="ag_ver")
        verify.reset(f["id"])
        row = db.q1("SELECT status, verdict FROM findings WHERE id=?", (f["id"],))
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["verdict"], "")

    def test_false_positive_alias(self):
        """旧状态名 false_positive 要落到 rejected，前端才不会显示英文原文。"""
        f = self._add("别名测试", "high", "suspected")
        ledger.set_status(f["id"], "false_positive", "误报", by="ag_ver")
        row = db.q1("SELECT status FROM findings WHERE id=?", (f["id"],))
        self.assertEqual(row["status"], "rejected")


class TestStatsAndReport(_Base):
    def test_stats_coverage(self):
        a = self._add("统计A", "high", "suspected")
        self._add("统计B", "high", "suspected")
        verify.mark_verdict(a["id"], "verified", by="ag_ver")
        s = verify.stats(self.PID)
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["verified"], 1)
        self.assertEqual(s["unsettled"], 1)
        self.assertAlmostEqual(s["coverage"], 0.5, places=2)

    def test_report_banner_declares_unverified(self):
        from backend.master.reporter import _verify_banner
        b = _verify_banner({"total": 92, "unsettled": 87, "verified": 4, "rejected": 1})
        self.assertIn("验证覆盖度", b)
        self.assertIn("87 条未复现", b.replace("**", ""))
        done = _verify_banner({"total": 10, "unsettled": 0, "verified": 9, "rejected": 1})
        self.assertIn("均已独立复现", done)


class TestClosedLoopGaps(_Base):
    """本轮自审出的 6 个洞，逐个钉住。"""

    def test_high_confirmed_without_evidence_still_queued(self):
        """空口 confirmed 必须验：没证据的"我已复现"就是一句话。"""
        f = self._add("高危空口已复现", "high", "confirmed")
        self.assertTrue(verify.needs_verification(f), "无证据的 confirmed 最该验")

    def test_high_confirmed_with_evidence_not_queued(self):
        """有证据的 confirmed 不占验证预算 —— 证据本身可复核。"""
        f = self._add("高危有证据已复现", "high", "confirmed",
                      {"request": "GET /x", "response": "200"})
        self.assertFalse(verify.needs_verification(f))

    def test_high_suspected_with_evidence_still_queued(self):
        """有证据但自报 suspected：自己都不确定，不能直接交付。"""
        f = self._add("高危有证据但不确定", "high", "suspected",
                      {"request": "GET /y", "response": "error"})
        self.assertTrue(verify.needs_verification(f))

    def test_single_source_of_truth(self):
        """判定口径只能有一处：engine 必须调 verify，不能自己写条件。"""
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        block = src[src.index("def _auto_verify_findings"):]
        block = block[:block.index("def ", 10)]
        self.assertIn("verify_mod.needs_verification", block)
        self.assertNotIn('!= "confirmed"', block, "不要再自己判断置信度")

    def test_verifier_is_id_not_name(self):
        """assigned_agent 必须给 id —— claim 里是 id 比较，给名字永远匹配不上。"""
        src = (ROOT / "backend" / "verify.py").read_text(encoding="utf-8")
        block = src[src.index("def assignable_verifier"):]
        block = block[:block.index("def ", 10)] if "def " in block[10:] else block
        self.assertIn('return str(a.get("id")', block)
        self.assertIn("verify_mod.assignable_verifier", (ROOT / "backend" / "engine.py").read_text(encoding="utf-8"))

    def test_stale_verifying_reclaimed(self):
        """卡在 verifying 超时会被打回 open —— 否则死锁。"""
        f = self._add("卡住的验证", "high", "suspected")
        verify.attach_task(f["id"], "tk_verify_x")
        self.assertEqual(db.q1("SELECT status FROM findings WHERE id=?", (f["id"],))["status"], "verifying")
        # 手动把更新时间改到 48 小时前
        db.x("UPDATE findings SET updated_at=datetime('now','-48 hours') WHERE id=?", (f["id"],))
        n = verify.reclaim_stale(hours=24)
        self.assertGreaterEqual(n, 1)
        row = db.q1("SELECT status, verify_task_id FROM findings WHERE id=?", (f["id"],))
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["verify_task_id"], "")

    def test_cancel_reason_sinks_to_engine(self):
        """内部取消也要留理由，不能只卡 API 层。"""
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        block = src[src.index("def cancel_project"):]
        block = block[:block.index("def ", 10)]
        self.assertIn("reason", block)
        self.assertIn("paused_reason", block)
        self.assertIn("未说明理由", block)

    def test_backfill_and_refinalize_exist(self):
        api = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        eng = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("verify-backfill", api)
        self.assertIn("_refinalize_after_verify", eng)
        self.assertIn("project.refinalized", eng)


class TestEvidenceSplit(_Base):
    """「有证据待复核」和「无证据待复现」工作量不同，不能混成一个数。"""

    def test_pending_marks_evidence(self):
        a = self._add("有证据的", "high", "suspected",
                      {"request": "GET /x", "response": "200"})
        b = self._add("没证据的", "high", "suspected")
        items = {x["id"]: x for x in verify.pending(self.PID)}
        self.assertTrue(items[a["id"]]["has_evidence"])
        self.assertFalse(items[a["id"]]["needs_reproduce"])
        self.assertFalse(items[b["id"]]["has_evidence"])
        self.assertTrue(items[b["id"]]["needs_reproduce"])

    def test_stats_splits_counts(self):
        self._add("有证据统计", "high", "suspected", {"request": "GET /a", "response": "1"})
        self._add("无证据统计", "high", "suspected")
        st = verify.stats(self.PID)
        self.assertEqual(st["need_review"], 1)
        self.assertEqual(st["need_reproduce"], 1)

    def test_dispatch_only_skips_medium(self):
        """中危只展示不派任务，否则验证会挤占正常作业。"""
        f = self._add("中危无证据", "medium", "suspected")
        self.assertTrue(verify.needs_verification(f))
        self.assertFalse(verify.needs_verification(f, dispatch_only=True))


class TestDeliveryGate(unittest.TestCase):
    """交付门禁与取消理由：静态断言，避免拉起完整引擎。"""

    def test_gate_downgrades_completed(self):
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("project.verify_gate", src)
        self.assertIn('status = "Partially Completed"', src)
        self.assertIn("unsettled_high", src)

    def test_cancel_requires_reason(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        block = src[src.index("def api_cancel"):src.index("def api_project_retry_failed")]
        self.assertIn("reason", block)
        self.assertIn("至少 4 个字", block)
        self.assertIn("paused_reason", block)

    def test_no_duplicate_spawn_implementation(self):
        """复核任务只由 _auto_verify_findings 派发，verify 不再另造一套。"""
        vsrc = (ROOT / "backend" / "verify.py").read_text(encoding="utf-8")
        self.assertNotIn("def spawn_tasks", vsrc, "不要再造一套派发，会双倍生成复核任务")
        esrc = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("def _auto_verify_findings", esrc)
        self.assertIn("verify_mod.attach_task", esrc, "复核任务创建后要把发现推到 verifying")

    def test_terminal_project_not_revived(self):
        """已交付的项目不能因为一条旧发现被拉回 Running。"""
        src = (ROOT / "backend" / "engine.py").read_text(encoding="utf-8")
        block = src[src.index("def _auto_verify_findings"):]
        block = block[:block.index("def ", 10)]
        # 自动路径不许复活；人工补派（force=True）是显式要求，允许拉回 Running。
        self.assertIn("if not force:", block)
        self.assertIn('"Planning", "Running", "Reviewing", "Paused"', block)
        auto_part = block[:block.index("if not force:")]
        self.assertNotIn("status='Running'", auto_part)


if __name__ == "__main__":
    unittest.main()
