"""事件日志：幂等键与断线续传。

为什么单独一个文件
==================
事件是前端时间线的唯一数据源。它错一次，用户看到的就是一条**有空洞但看不出来**
的历史 —— 比报错更糟，因为没人知道缺了什么。这两条契约必须钉死：

1. 幂等键：同一业务动作重复发布（Worker 重复上报、恢复流程重放）只落一条。
2. 断线续传：客户端回传 Last-Event-ID 后，服务端必须把**所有**缺口补齐，
   不能只补固定条数。

第 2 条是真实踩过的坑：早期 SSE 写 `recent(30)`，断线期间产生 50 条事件时
最早的 20 条被静默丢弃，时间线出现看不见的空洞。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db  # noqa: E402
from backend.events import bus  # noqa: E402

TEST_TYPES = ("t.idem", "t.gap", "t.page")


class TestIdempotency(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()

    def tearDown(self):
        db.x("DELETE FROM events WHERE type IN (?,?,?)", TEST_TYPES)

    def test_same_key_publishes_once(self):
        e1 = bus.publish("t.idem", "第一次", idempotency_key="k1")
        e2 = bus.publish("t.idem", "第二次", idempotency_key="k1")
        self.assertEqual(e1["id"], e2["id"], "同键必须返回同一条")
        self.assertTrue(e2.get("deduplicated"), "应标记为去重命中")
        n = (db.q1("SELECT COUNT(*) c FROM events WHERE idem='k1'") or {})["c"]
        self.assertEqual(n, 1)

    def test_different_keys_both_land(self):
        a = bus.publish("t.idem", "A", idempotency_key="ka")
        b = bus.publish("t.idem", "B", idempotency_key="kb")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual((db.q1("SELECT COUNT(*) c FROM events WHERE type='t.idem'") or {})["c"], 2)

    def test_no_key_always_lands(self):
        """不带键的发布必须每次都落 —— 大多数事件本来就是「每次都要记」的。"""
        a = bus.publish("t.idem", "x")
        b = bus.publish("t.idem", "x")
        self.assertNotEqual(a["id"], b["id"])

    def test_dedup_does_not_rebroadcast(self):
        """去重命中时不该再推给订阅者，否则前端还是看到两条。"""
        q = bus.subscribe()
        try:
            bus.publish("t.idem", "第一次", idempotency_key="k2")
            self.assertIsNotNone(q.get(timeout=2))
            bus.publish("t.idem", "重复", idempotency_key="k2")
            with self.assertRaises(Exception):
                q.get(timeout=0.4)
        finally:
            bus.unsubscribe(q)

    def test_unique_index_exists(self):
        """代码层去重之外，数据库也得兜住并发（部分索引，只约束非空）。"""
        idx = {r["name"] for r in db.q("PRAGMA index_list(events)")}
        self.assertIn("idx_events_idem", idx)


class TestReplayNoGap(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.base = int((db.q1("SELECT MAX(id) m FROM events") or {})["m"] or 0)

    def tearDown(self):
        db.x("DELETE FROM events WHERE type IN (?,?,?)", TEST_TYPES)

    def _burst(self, n: int) -> None:
        for i in range(n):
            bus.publish("t.gap", f"事件 {i}")

    def test_small_gap_fully_replayed(self):
        self._burst(50)
        events, truncated = bus.replay(self.base)
        self.assertFalse(truncated)
        self.assertEqual(len(events), 50, "断线期间的 50 条必须全部补齐")
        ids = [int(e["id"]) for e in events]
        self.assertEqual(ids, list(range(ids[0], ids[-1] + 1)), "id 必须连续无空洞")

    def test_replay_crosses_page_boundary(self):
        """跨越分页边界仍要连续 —— 这是老实现 recent(30) 丢掉数据的地方。"""
        self._burst(250)
        events, truncated = bus.replay(self.base, page=100)
        self.assertFalse(truncated)
        self.assertEqual(len(events), 250)
        ids = [int(e["id"]) for e in events]
        self.assertEqual(ids, list(range(ids[0], ids[-1] + 1)))

    def test_replay_from_latest_returns_nothing(self):
        self._burst(10)
        latest = int((db.q1("SELECT MAX(id) m FROM events") or {})["m"])
        events, truncated = bus.replay(latest)
        self.assertEqual(events, [])
        self.assertFalse(truncated)

    def test_truncation_is_explicit_not_silent(self):
        """超上限时必须显式告知被截断，而不是假装完整。"""
        self._burst(60)
        events, truncated = bus.replay(self.base, max_events=20, page=10)
        self.assertTrue(truncated, "触顶必须返回 truncated=True")
        self.assertEqual(len(events), 20)
        # 截断也必须是「从前往后连续的一段」，不能跳着取
        ids = [int(e["id"]) for e in events]
        self.assertEqual(ids, list(range(ids[0], ids[-1] + 1)))

    def test_project_filter_keeps_only_that_project(self):
        bus.publish("t.page", "P1 的事件", project_id="pj_a")
        bus.publish("t.page", "别处的", project_id="pj_b")
        bus.publish("t.page", "P1 再来一条", project_id="pj_a")
        events, _ = bus.replay(self.base, project_id="pj_a")
        self.assertEqual(len(events), 2)
        self.assertTrue(all(e["project_id"] == "pj_a" for e in events))


if __name__ == "__main__":
    unittest.main()
