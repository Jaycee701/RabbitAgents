"""Agent API 配置映射（2026-12-03）：白名单写本地 .env，读接口只回掩码。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import api_config


class TestApiConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rabbit_api_config_")
        self.env_path = Path(self.tmp) / ".env"
        self.patcher = mock.patch.object(api_config, "ENV_PATH", self.env_path)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_snapshot_masks_secrets_and_keeps_plain_values(self):
        self.env_path.write_text(
            "\n".join([
                "# comment",
                "RABBIT_BASE_URL=http://127.0.0.1:8000",
                "DEEPSEEK_API_KEY=sk-abcdefghijklmnop",
                "ANTHROPIC_MODEL=claude-sonnet-4",
            ]) + "\n", encoding="utf-8")
        snap = api_config.snapshot()
        providers = {p["id"]: p for p in snap["providers"]}
        dsh = {f["key"]: f for f in providers["dsh"]["fields"]}
        key = dsh["DEEPSEEK_API_KEY"]
        self.assertTrue(key["configured"])
        self.assertNotIn("abcdefghijklmnop", key["masked"])
        self.assertTrue(key["masked"].endswith("mnop"))
        claude = {f["key"]: f for f in providers["claude"]["fields"]}
        self.assertEqual(claude["ANTHROPIC_MODEL"]["masked"], "claude-sonnet-4")

    def test_update_preserves_unknown_lines_and_removes_key(self):
        self.env_path.write_text(
            "RABBIT_BASE_URL=http://127.0.0.1:8000\n"
            "DEEPSEEK_API_KEY=old\n"
            "# keep me\n", encoding="utf-8")
        api_config.update(
            {"DEEPSEEK_API_KEY": "new-secret", "PI_MODEL": "deepseek-v4-flash"},
            remove=["ANTHROPIC_API_KEY"],
        )
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn("DEEPSEEK_API_KEY=new-secret", text)
        self.assertIn("PI_MODEL=deepseek-v4-flash", text)
        self.assertIn("RABBIT_BASE_URL=http://127.0.0.1:8000", text)
        self.assertIn("# keep me", text)
        self.assertNotIn("DEEPSEEK_API_KEY=old", text)
        snap = api_config.snapshot()
        dsh = {f["key"]: f for p in snap["providers"] for f in p["fields"]}
        self.assertTrue(dsh["DEEPSEEK_API_KEY"]["configured"])
        self.assertFalse(dsh["ANTHROPIC_API_KEY"]["configured"])

    def test_whitelist_rejects_unknown_keys(self):
        api_config.update({"RABBIT_BASE_URL": "hacked", "NOT_A_KEY": "x"})
        text = self.env_path.read_text(encoding="utf-8") if self.env_path.exists() else ""
        self.assertNotIn("hacked", text)
        self.assertNotIn("NOT_A_KEY", text)

    def test_catalog_cli_path_keys_are_whitelisted(self):
        for key in ("RABBIT_CLI_DSH", "RABBIT_CLI_CLAUDE", "RABBIT_CLI_PI",
                    "RABBIT_CLI_CODEX", "RABBIT_CLI_GEMINI", "RABBIT_CLI_CODEBUDDY"):
            self.assertIn(key, api_config.FIELDS)

    def test_file_permissions_are_owner_only(self):
        api_config.update({"DEEPSEEK_API_KEY": "sk-test"})
        if os.name == "nt":
            self.skipTest("Windows 的 chmod 语义与 POSIX 不同")
        self.assertEqual(self.env_path.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
