"""删除 Agent 时同步清理本地终端配置（2026-12-03）。

现象：Agent 池删掉 pi Agent 后它又显示在线。根因是只删了 agents/workers 表，
bridges.json 还在，桥看护进程重启后又把终端注册回来。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import catalog
from tools import start_bridges as sb


class _FakeBridge:
    def __init__(self, term):
        self.term = term
        self.name = str(term.get("name") or term.get("id") or "?")
        self.stopped = False

    def stop(self):
        self.stopped = True


class TestAgentDeleteSync(unittest.TestCase):
    def test_remove_terminal_by_worker_matches_provider_and_name(self):
        tmp = Path(tempfile.mkdtemp(prefix="rabbit_delete_sync_")) / "bridges.json"
        tmp.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [
                {"id": "pi-res", "provider": "pi", "name": "pi Agent"},
                {"id": "cc-review", "provider": "claude", "name": "Claude Review"},
                {"id": "cc-code", "provider": "claude", "name": "Claude Code"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(catalog, "BRIDGES_PATH", tmp):
            result = catalog.remove_terminal_by_worker("pi Agent", "cli://pi")
            data = json.loads(tmp.read_text(encoding="utf-8"))
        self.assertTrue(result["removed"])
        self.assertEqual(result["ids"], ["pi-res"])
        self.assertEqual([t["id"] for t in data["terminals"]], ["cc-review", "cc-code"])

    def test_upsert_terminal_creates_then_updates_without_duplicate(self):
        tmp = Path(tempfile.mkdtemp(prefix="rabbit_delete_sync_")) / "bridges.json"
        tmp.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [
                {"id": "cc-review", "provider": "claude", "name": "Claude Review"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(catalog, "BRIDGES_PATH", tmp):
            first = catalog.upsert_terminal_for_worker("New Worker", "codex", 3, "read", "快")
            second = catalog.upsert_terminal_for_worker("New Worker", "codex", 5, "exec", "更快")
            data = json.loads(tmp.read_text(encoding="utf-8"))
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertTrue(second["updated"])
        terms = [t for t in data["terminals"] if t.get("name") == "New Worker"]
        self.assertEqual(len(terms), 1)
        self.assertEqual(terms[0]["concurrency"], 5)
        self.assertEqual(terms[0]["accept"], "exec")
        # 手工接入的终端也要能被目录页识别为「已接入」，不能只认 catalog-* 前缀
        self.assertEqual(terms[0]["catalog_id"], "codex-cli")

    def test_catalog_find_cli_reads_configured_path(self):
        fake = Path(tempfile.mkdtemp(prefix="rabbit_catalog_cli_")) / "pi.CMD"
        fake.write_text("@echo off\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"RABBIT_CLI_PI": str(fake)}, clear=False):
            found = catalog._find_cli({"cli": "pi", "provider": "pi"})
        self.assertEqual(found, str(fake))

    def test_supervisor_stops_bridge_removed_from_config(self):
        pi = _FakeBridge({"id": "pi-res", "provider": "pi", "name": "pi Agent"})
        codex = _FakeBridge({"id": "codex", "provider": "codex", "name": "Codex CLI"})
        bridges = [pi, codex]
        cfg = {"terminals": [{"id": "codex", "provider": "codex", "name": "Codex CLI"}]}
        with mock.patch.object(sb, "load_config", return_value=cfg):
            removed = sb.sync_removed_terms(bridges)
        self.assertEqual(removed, ["pi Agent"])
        self.assertTrue(pi.stopped)
        self.assertEqual(bridges, [codex])


if __name__ == "__main__":
    unittest.main()
