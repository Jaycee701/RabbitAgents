"""五层重试策略（retry_policy）：失败分类、熔断、冷却、间隔。

守的核心：不同失败原因要有不同处置。
- Agent 挂了 → 换人
- 计划不对 → 重规划（换人没用）
- 端点坏了 → 冷却 / 熔断，别硬打
"""
from __future__ import annotations

import unittest

from backend import db, retry_policy


class TestClassify(unittest.TestCase):
    """失败分类 —— 按症状而非组件。"""

    def test_connect(self):
        self.assertEqual(retry_policy.classify("URLError: 目标不可达"), retry_policy.CONNECT)
        self.assertEqual(retry_policy.classify("ConnectionRefusedError"), retry_policy.CONNECT)
        self.assertEqual(retry_policy.classify("请求超时"), retry_policy.CONNECT)

    def test_empty(self):
        self.assertEqual(retry_policy.classify("空响应"), retry_policy.EMPTY)
        self.assertEqual(retry_policy.classify("empty output"), retry_policy.EMPTY)

    def test_provider(self):
        self.assertEqual(retry_policy.classify("HTTP 503"), retry_policy.PROVIDER)
        self.assertEqual(retry_policy.classify("触发限流 429"), retry_policy.PROVIDER)

    def test_intent(self):
        self.assertEqual(retry_policy.classify("主 Agent 给的计划无法使用"), retry_policy.INTENT)
        self.assertEqual(retry_policy.classify("依赖不存在的节点"), retry_policy.INTENT)

    def test_default_is_provider(self):
        """说不清的按端点侧问题处理（最保守的那一层）。"""
        self.assertEqual(retry_policy.classify("某种没见过的错误"), retry_policy.PROVIDER)


class TestAttemptsAndInterval(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.saved = {
            k: db.get_setting(k, None)
            for k in (
                "retry.connect.max_attempts", "retry.connect.interval",
                "retry.empty.max_attempts", "retry.empty.interval",
            )
        }

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                db.x("DELETE FROM settings WHERE key=?", (k,))
            else:
                db.x("UPDATE settings SET value=? WHERE key=?", (v, k))

    def test_default_attempts(self):
        """没配置时用内置默认。"""
        db.x("DELETE FROM settings WHERE key='retry.connect.max_attempts'")
        self.assertEqual(retry_policy.attempts_for(retry_policy.CONNECT), 2)

    def test_configured_attempts(self):
        db.x("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("retry.connect.max_attempts", "5", db.now()))
        self.assertEqual(retry_policy.attempts_for(retry_policy.CONNECT), 5)

    def test_minus_one_disables_layer(self):
        db.x("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("retry.connect.max_attempts", "-1", db.now()))
        self.assertEqual(retry_policy.attempts_for(retry_policy.CONNECT), -1)
        self.assertFalse(retry_policy.should_retry(retry_policy.CONNECT, 0))

    def test_should_retry_respects_limit(self):
        db.x("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("retry.connect.max_attempts", "2", db.now()))
        self.assertTrue(retry_policy.should_retry(retry_policy.CONNECT, 1))
        self.assertFalse(retry_policy.should_retry(retry_policy.CONNECT, 2))

    def test_fixed_interval(self):
        db.x("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("retry.connect.interval", "30", db.now()))
        self.assertEqual(retry_policy.next_delay(retry_policy.CONNECT, 1), 30.0)

    def test_backoff_when_no_fixed_interval(self):
        db.x("DELETE FROM settings WHERE key='retry.connect.interval'")
        d1 = retry_policy.next_delay(retry_policy.CONNECT, 1)
        d2 = retry_policy.next_delay(retry_policy.CONNECT, 2)
        self.assertGreater(d2, d1)


class TestCircuitBreaker(unittest.TestCase):
    def setUp(self):
        db.init_db()
        retry_policy.reset()
        self.saved = db.get_setting("retry.circuit.threshold", None)
        db.x("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("retry.circuit.threshold", "3", db.now()))

    def tearDown(self):
        retry_policy.reset()
        if self.saved is None:
            db.x("DELETE FROM settings WHERE key='retry.circuit.threshold'")
        else:
            db.x("UPDATE settings SET value=? WHERE key=?", (self.saved, "retry.circuit.threshold"))

    def test_trips_after_threshold(self):
        ep = "http://ep-t1"
        for _ in range(2):
            retry_policy.note_failure(ep)
        self.assertFalse(retry_policy.circuit_open(ep))
        retry_policy.note_failure(ep)
        self.assertTrue(retry_policy.trip_circuit(ep))
        self.assertTrue(retry_policy.circuit_open(ep))

    def test_success_clears_count(self):
        ep = "http://ep-t2"
        retry_policy.note_failure(ep)
        retry_policy.note_failure(ep)
        retry_policy.note_success(ep)
        retry_policy.note_failure(ep)
        self.assertFalse(retry_policy.trip_circuit(ep))

    def test_empty_endpoint_safe(self):
        self.assertFalse(retry_policy.circuit_open(""))
        self.assertFalse(retry_policy.trip_circuit(""))


class TestDescribe(unittest.TestCase):
    def test_describe_shape(self):
        got = retry_policy.describe()
        self.assertIn("layers", got)
        self.assertIn("circuit", got)
        for layer in retry_policy.LAYERS:
            self.assertIn(layer, got["layers"])
            self.assertIn("max_attempts", got["layers"][layer])


if __name__ == "__main__":
    unittest.main()
