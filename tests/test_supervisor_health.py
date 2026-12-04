"""Supervisor 健康检查：区分「能探端口的 Agent」与「只能看心跳的拉取型 Worker」。

背景（真实故障）：Agent 池里 `DeepSeek Harness`（kind=remote，endpoint=`cli://dsh`）
被丢进 TCP 探测，`urlparse` 解析出 host=dsh、port=80，再去 DNS 解析 `dsh`，
必然 gaierror —— 心跳明明新鲜，界面却一直刷「dsh:80 不可达」。
这一组用例把「按 kind 分流」钉住，避免以后又把它塞回 TCP 分支。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from backend import db, registry, workers
from backend.master import supervisor


def setUpModule() -> None:
    """单独跑本模块时没有别的模块触发建表，这里补一次（幂等）。"""
    db.init_db()


class TestPullWorkerHealth(unittest.TestCase):
    def setUp(self):
        self.worker = workers.register("health-test-pull", ["agent_task"], "cli://dsh")
        self.worker_id = self.worker["id"]

    def tearDown(self):
        db.x("DELETE FROM workers WHERE id=?", (self.worker_id,))
        db.x("DELETE FROM agents WHERE id=?", (self.worker_id,))
        db.x("DELETE FROM agent_metrics WHERE agent_id=?", (self.worker_id,))

    def test_fresh_heartbeat_is_online_without_tcp_probe(self):
        result = supervisor.health_check(self.worker_id)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "online")
        self.assertIn("心跳", result["detail"])
        # 关键：不能再出现「dsh:80 不可达」这种假故障
        self.assertNotIn("不可达", result["detail"])

    def test_stale_heartbeat_is_offline(self):
        old = (datetime.now().astimezone() - timedelta(seconds=600)).isoformat()
        db.x("UPDATE workers SET last_heartbeat=? WHERE id=?", (old, self.worker_id))
        result = supervisor.health_check(self.worker_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "offline")
        self.assertIn("心跳中断", result["detail"])


class TestEndpointRouting(unittest.TestCase):
    def setUp(self):
        # kind=http 但端点是 cli:// 的情况同样不能探 TCP（历史数据可能是这个形状）
        registry.register_agent(
            name="health-test-cli", kind="http", endpoint="cli://dsh",
            agent_id="ag_health_test_cli",
        )

    def tearDown(self):
        db.x("DELETE FROM agents WHERE id=?", ("ag_health_test_cli",))
        db.x("DELETE FROM agent_metrics WHERE agent_id=?", ("ag_health_test_cli",))

    def test_cli_endpoint_never_dials_dns(self):
        result = supervisor.health_check("ag_health_test_cli")
        # 没有对应 Worker 记录 → 判离线，但不能是 DNS/TCP 报错
        self.assertFalse(result["ok"])
        self.assertIn("拉取型 Worker", result["detail"])
        self.assertNotIn("gaierror", result["detail"])

    def test_missing_agent_is_reported(self):
        result = supervisor.health_check("ag_not_exists")
        self.assertFalse(result["ok"])
        self.assertIn("不存在", result["detail"])


if __name__ == "__main__":
    unittest.main()
