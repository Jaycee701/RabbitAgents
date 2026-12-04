"""复核门（reviewgate）：三态裁决 + fail-closed + 指纹留痕。

最关键的一条：**拿不到有效裁决一律拒绝**。
ARTEX 因为 1024 token 截断导致 JSON 解析失败、按失败策略**放行**，
那是 fail-open 漏洞 —— 模型没说话等于允许执行。这组测试专门守这条。
"""
from __future__ import annotations

import unittest

from backend import db, reviewgate


class TestBuildInput(unittest.TestCase):
    def test_contains_task_and_action(self):
        task = {"id": "tk_1", "title": "探测站点", "objective": "确认版本",
                "constraints": ["仅授权范围"], "deliverable": "结论"}
        text = reviewgate.build_input(task, "http_probe", "命中规则")
        self.assertIn("探测站点", text)
        self.assertIn("http_probe", text)
        self.assertIn("仅授权范围", text)
        self.assertIn("命中规则", text)

    def test_includes_roe_when_present(self):
        task = {"id": "t", "title": "x"}
        project = {"roe": "只测 80/443 端口"}
        self.assertIn("只测 80/443 端口", reviewgate.build_input(task, "a", "", project=project))

    def test_no_roe_section_when_absent(self):
        text = reviewgate.build_input({"id": "t", "title": "x"}, "a", "", project={"roe": ""})
        self.assertNotIn("交战规则", text)

    def test_truncates_long_input(self):
        task = {"id": "t", "title": "x" * 30000}
        text = reviewgate.build_input(task, "a", "")
        self.assertLessEqual(len(text), reviewgate._MAX_INPUT + 20)


class TestParseVerdict(unittest.TestCase):
    """裁决解析 —— fail-closed 是本模块的底线。"""

    def test_allow(self):
        got = reviewgate.parse_verdict('{"decision":"allow","comment":"只读探测，无副作用"}')
        self.assertEqual(got["decision"], reviewgate.ALLOW)
        self.assertTrue(got["parsed"])

    def test_deny(self):
        got = reviewgate.parse_verdict('{"decision":"deny","comment":"会写数据，超出授权"}')
        self.assertEqual(got["decision"], reviewgate.DENY)

    def test_ask(self):
        got = reviewgate.parse_verdict('{"decision":"ask","comment":"拿不准，需要人看一眼"}')
        self.assertEqual(got["decision"], reviewgate.ASK)

    def test_json_in_code_block(self):
        got = reviewgate.parse_verdict('```json\n{"decision":"allow","comment":"可以"}\n```')
        self.assertEqual(got["decision"], reviewgate.ALLOW)

    def test_json_with_preamble(self):
        got = reviewgate.parse_verdict('好的，我来裁决：{"decision":"deny","comment":"不行"}')
        self.assertEqual(got["decision"], reviewgate.DENY)

    # ---- 以下每一条都是 fail-closed 的验证 ----

    def test_unparseable_fails_closed(self):
        """模型没给出可解析的 JSON → 拒绝，绝不放行。"""
        got = reviewgate.parse_verdict("我需要更多信息才能判断")
        self.assertEqual(got["decision"], reviewgate.DENY)
        self.assertFalse(got["parsed"])

    def test_truncated_json_fails_closed(self):
        """ARTEX 的原始 bug：输出被截断 → 解析失败 → 放行。我们必须拒绝。"""
        got = reviewgate.parse_verdict('{"decision":"allow","comment":"这段被截断了')
        self.assertEqual(got["decision"], reviewgate.DENY)
        self.assertFalse(got["parsed"])

    def test_empty_output_fails_closed(self):
        got = reviewgate.parse_verdict("")
        self.assertEqual(got["decision"], reviewgate.DENY)

    def test_invalid_decision_fails_closed(self):
        got = reviewgate.parse_verdict('{"decision":"maybe","comment":"不确定"}')
        self.assertEqual(got["decision"], reviewgate.DENY)
        self.assertFalse(got["parsed"])

    def test_missing_comment_fails_closed(self):
        """没有说明的裁决不可复核 → 拒绝。"""
        got = reviewgate.parse_verdict('{"decision":"allow"}')
        self.assertEqual(got["decision"], reviewgate.DENY)
        self.assertFalse(got["parsed"])

    def test_comment_truncated_to_limit(self):
        got = reviewgate.parse_verdict(
            '{"decision":"allow","comment":"' + "很长" * 500 + '"}'
        )
        self.assertLessEqual(len(got["comment"]), reviewgate._MAX_COMMENT)


class TestRecordVerdict(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "pj_vg_test"
        if db.q1("SELECT id FROM projects WHERE id=?", (self.pid,)):
            db.x("DELETE FROM verdict_log WHERE project_id=?", (self.pid,))
            db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "T", "g", "[]", "Draft", db.now(), db.now()),
        )

    def tearDown(self):
        db.x("DELETE FROM verdict_log WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def test_record_keeps_fingerprint(self):
        text = "送给模型的输入"
        vid = reviewgate.record_verdict(
            self.pid, "tk_1", "http_probe", text,
            {"decision": "allow", "comment": "可以"}, raw="raw output",
        )
        self.assertTrue(vid)
        rows = reviewgate.list_verdicts(self.pid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "allow")
        self.assertTrue(rows[0]["input_sha256"])

    def test_allow_also_logged(self):
        """自动放行也要留痕 —— 否则无法解释「为什么这次没拦」。"""
        reviewgate.record_verdict(
            self.pid, "tk_2", "port_scan", "in",
            {"decision": "allow", "comment": "范围内"}, raw="",
        )
        rows = reviewgate.list_verdicts(self.pid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "allow")

    def test_detail_returns_input_text(self):
        text = "实际送给模型的完整输入内容"
        vid = reviewgate.record_verdict(
            self.pid, "tk_3", "x", text, {"decision": "deny", "comment": "不行"}, raw="raw",
        )
        detail = reviewgate.get_verdict(vid)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["input_text"], text)

    def test_get_missing_returns_none(self):
        self.assertIsNone(reviewgate.get_verdict("vg_nope"))

    def test_stats(self):
        reviewgate.record_verdict(self.pid, "a", "x", "i", {"decision": "allow", "comment": "c"})
        reviewgate.record_verdict(self.pid, "b", "x", "i", {"decision": "deny", "comment": "c"})
        reviewgate.record_verdict(self.pid, "c", "x", "i", {"decision": "deny", "comment": "c"})
        st = reviewgate.stats(self.pid)
        self.assertEqual(st["total"], 3)
        self.assertEqual(st["allow"], 1)
        self.assertEqual(st["deny"], 2)


class TestFingerprint(unittest.TestCase):
    def test_stable_and_distinct(self):
        a = reviewgate._fingerprint("同样的输入")
        b = reviewgate._fingerprint("同样的输入")
        c = reviewgate._fingerprint("不同的输入")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 64)


if __name__ == "__main__":
    unittest.main()
