"""Agent API 写本地配置的原子性加固（2026-12-03）。

四雷回归：
1. .env 值含换行 → 白名单之外的键被注入；
2. PATCH 同步失败 → DB 已改、bridges.json 半残，返回 400 却实已生效；
3. register 回滚只删 DB，bridges.json 残留 → 桥重启后 Agent 复活；
4. DELETE 只从 endpoint 取 provider，旧数据 endpoint 为空时终端删不掉。

全程临时 bridges.json / .env，不碰项目真实配置。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import api_config, catalog, db, registry
from tests import _api_helpers as h


class AgentApiHardeningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        h.start_test_server()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bridges = Path(self.tmp.name) / "bridges.json"
        self.bridges.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [],
        }, ensure_ascii=False), encoding="utf-8")
        self.env_file = Path(self.tmp.name) / ".env"
        self.patches = [
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(api_config, "ENV_PATH", self.env_file),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _cfg(self):
        return json.loads(self.bridges.read_text(encoding="utf-8"))

    def _terminals(self):
        return self._cfg()["terminals"]

    def _register_remote(self, name: str, endpoint="cli://pi", **extra):
        body = {
            "name": name, "kind": "remote", "endpoint": endpoint,
            "capabilities": ["analysis"], "status": "offline",
        }
        body.update(extra)
        status, data = h.call("POST", "/api/agents", body)
        self.assertEqual(status, 200, data)
        return data["agent"]["id"]

    def _agent(self, aid):
        return registry.get_agent(aid) or {}

    # ── 雷 1 ──────────────────────────────────────────────────────────────
    def test_update_rejects_newline_injection(self):
        status, body = h.call("POST", "/api/api-config", {
            "values": {"DEEPSEEK_MODEL": "model-x\nPI_API_KEY=attacker-controlled"},
        })
        self.assertEqual(status, 400, body)
        text = self.env_file.read_text(encoding="utf-8") if self.env_file.exists() else ""
        self.assertNotIn("PI_API_KEY", text)
        self.assertNotIn("attacker-controlled", text)

    def test_update_rejects_carriage_return_injection(self):
        status, body = h.call("POST", "/api/api-config", {
            "values": {"ANTHROPIC_MODEL": "x\rDEEPSEEK_API_KEY=evil"},
        })
        self.assertEqual(status, 400, body)

    # ── 雷 2 ──────────────────────────────────────────────────────────────
    def test_patch_failure_rolls_back_db_and_bridges(self):
        aid = self._register_remote("patch-rollback-agent")
        before_agent = dict(self._agent(aid))
        before_terms = self._terminals()

        with mock.patch.object(catalog, "upsert_terminal_for_worker",
                               side_effect=OSError("disk full")):
            status, body = h.call("PATCH", f"/api/agents/{aid}", {
                "name": "patch-renamed", "endpoint": "cli://codex",
            })
        self.assertEqual(status, 400, body)

        after = self._agent(aid)
        self.assertEqual(after["name"], before_agent["name"], "DB 必须回滚到旧名字")
        self.assertEqual(after["endpoint"], before_agent["endpoint"], "DB 必须回滚到旧端点")
        self.assertEqual(self._terminals(), before_terms, "bridges.json 必须完整回滚")
        h.call("DELETE", f"/api/agents/{aid}")

    # ── 雷 3 ──────────────────────────────────────────────────────────────
    def test_register_rollback_removes_terminal_from_bridges(self):
        with mock.patch.object(api_config, "update", side_effect=OSError("disk full")):
            status, body = h.call("POST", "/api/agents", {
                "name": "register-rollback-agent", "kind": "remote",
                "endpoint": "cli://pi", "provider": "pi",
                "cli_path": "C:/fake/pi.exe", "status": "offline",
            })
        self.assertEqual(status, 400, body)
        ids = {a["id"] for a in h.call("GET", "/api/agents")[1]["agents"]}
        self.assertNotIn(body.get("agent", {}).get("id"), ids)
        self.assertEqual(self._terminals(), [], "bridges.json 不能有残留终端")

    # ── 雷 4 ──────────────────────────────────────────────────────────────
    def test_delete_with_empty_endpoint_uses_meta_provider(self):
        # 模拟老数据：endpoint 为空，provider 只在 meta 里
        aid = self._register_remote("legacy-meta-agent", endpoint="",
                                    meta={"provider": "pi"})
        self.bridges.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [{"id": "legacy-pi", "provider": "pi",
                           "name": "legacy-meta-agent"}],
        }, ensure_ascii=False), encoding="utf-8")

        status, body = h.call("DELETE", f"/api/agents/{aid}")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("terminal_removed"), body)
        self.assertEqual(self._terminals(), [], "旧数据也必须删掉对应终端")


if __name__ == "__main__":
    unittest.main()
