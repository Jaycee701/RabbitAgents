"""真并发护栏：idem 键「查后插」竞态（2026-12-02 优化）。

评审指出 GIL 让多数并发缺陷在测试里不可见；这里用线程 + 屏障把
「SELECT 没查到 → INSERT」的窗口真实撞开：N 个线程同时发布同一个
idem 键，修复前会一路 IntegrityError 上抛（把成功执行打成 Failed），
修复后回查兜底、全部拿到事件、库里恰好一条。
"""
from __future__ import annotations

import threading
import unittest

from backend import db
from backend.events import bus


class TestIdempotencyRace(unittest.TestCase):
    def test_concurrent_same_idem_single_row(self):
        db.init_db()
        db.reset_all()
        key = "idem-race-test:1"
        n = 8
        barrier = threading.Barrier(n)
        results: list[dict | Exception] = []
        lock = threading.Lock()

        def fire():
            barrier.wait(timeout=10)  # 全部同时越过「查后插」窗口
            try:
                evt = bus.publish("task.completed", "并发上报", idempotency_key=key)
                with lock:
                    results.append(evt)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    results.append(exc)

        threads = [threading.Thread(target=fire) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(len(results), n, "有线程没回来")
        self.assertFalse(any(isinstance(r, Exception) for r in results),
                         f"并发发布不应抛异常（修复前会 IntegrityError 上抛）：{results}")
        primaries = [r for r in results if not isinstance(r, dict) or not r.get("deduplicated")]
        self.assertEqual(len(primaries), 1,
                         f"应当恰好一个主事件，其余按重复返回：{[r.get('deduplicated') for r in results if isinstance(r, dict)]}")
        rows = db.q("SELECT COUNT(*) AS n FROM events WHERE idem=?", (key,))
        self.assertEqual(rows[0]["n"], 1, f"idem 键在库里必须恰好一条：{rows}")

    def test_distinct_idem_all_persist(self):
        """对照组：不同键互不干扰，各落一条。"""
        db.init_db()
        db.reset_all()
        for i in range(5):
            bus.publish("task.completed", f"事件 {i}", idempotency_key=f"idem-race-distinct:{i}")
        rows = db.q("SELECT COUNT(*) AS n FROM events WHERE idem LIKE 'idem-race-distinct:%'")
        self.assertEqual(rows[0]["n"], 5)


if __name__ == "__main__":
    unittest.main()
