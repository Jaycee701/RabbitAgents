"""API 配置 → 桥注入（2026-12-03）：.env 加载与模型参数映射。"""
from __future__ import annotations

import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import bridge_agent as ba
from tools import start_bridges as sb


def args_for_provider(provider: str) -> argparse.Namespace:
    return argparse.Namespace(
        cwd=None, accept="", provider=provider,
        dsh_mode="path", dsh_exe="", dsh_cli_js="", dsh_bin="dsh",
        dsh_profile="headless", dsh_json="", dsh_permission="",
        claude_bin="", claude_tools="", claude_model="", max_turns=0,
        claude_session="", claude_dont_ask=True,
        pi_bin="", pi_no_session=True, pi_tools="", pi_model="",
        codex_bin="", codex_sandbox="read-only", codex_session="",
        cb_bin="", cb_tools="", cb_port=29978,
        gemini_bin="", gemini_model="", gemini_approval="", gemini_session="",
        generic_id="", generic="",
    )


class TestApiConfigBridge(unittest.TestCase):
    def test_dotenv_loads_new_keys_without_overriding_explicit_env(self):
        tmp = Path(tempfile.mkdtemp(prefix="rabbit_dotenv_")) / ".env"
        tmp.write_text("NEW_KEY=new\nEXISTING_KEY=from-file\n# comment\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"EXISTING_KEY": "explicit"}, clear=False):
            os.environ.pop("NEW_KEY", None)
            ba._load_project_dotenv(tmp)
            self.assertEqual(os.environ["NEW_KEY"], "new")
            self.assertEqual(os.environ["EXISTING_KEY"], "explicit")

    def test_dsh_model_env_writes_patch_and_adds_flag(self):
        state = Path(tempfile.mkdtemp(prefix="rabbit_dsh_patch_"))
        with mock.patch.object(ba, "STATE_DIR", state), \
             mock.patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-v4-flash"}, clear=False):
            inv = ba.dsh_invocation(args_for_provider("dsh"))
        self.assertIn("--patch", inv["argv"])
        patch_path = Path(inv["argv"][inv["argv"].index("--patch") + 1])
        self.assertEqual(patch_path, state / "dsh-model.patch.yml")
        self.assertIn("deepseek-v4-flash", patch_path.read_text(encoding="utf-8"))

    def test_claude_model_env_adds_model_flag(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_MODEL": "claude-sonnet-4"}, clear=False):
            argv = ba.provider_argv("claude", "ping", args_for_provider("claude"), no_tools=True)
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-4")

    def test_codex_model_env_adds_config_override_before_exec(self):
        with mock.patch.dict(os.environ, {"CODEX_MODEL": "gpt-5.2"}, clear=False):
            argv = ba.provider_argv("codex", "ping", args_for_provider("codex"), no_tools=True)
        self.assertIn("-c", argv)
        self.assertEqual(argv[argv.index("-c") + 1], "model=gpt-5.2")
        self.assertLess(argv.index("-c"), argv.index("exec"))

    def test_configured_cli_path_is_used_by_bridge_and_preflight(self):
        fake = Path(tempfile.mkdtemp(prefix="rabbit_cli_")) / "pi.cmd"
        fake.write_text("@echo off\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"RABBIT_CLI_PI": str(fake)}, clear=False):
            self.assertEqual(ba._find_cli("pi"), str(fake))
            with mock.patch.object(sb, "_http", return_value=(200, '{"ok": true}')):
                rows = sb.preflight({}, [
                    {"id": "pi-res", "provider": "pi", "name": "pi Agent"}
                ], "http://127.0.0.1:8000")
        pi_row = next(r for r in rows if r["label"] == "pi Agent")
        self.assertTrue(pi_row["ok"])
        self.assertEqual(pi_row["detail"], str(fake))

    def test_preflight_skips_duplicate_same_provider_same_name(self):
        raw = [
            {"id": "dsh-1", "provider": "dsh", "name": "DeepSeek Harness"},
            {"id": "dsh-2", "provider": "dsh", "name": "DeepSeek Harness"},
            {"id": "cc-review", "provider": "claude", "name": "Claude Review"},
            {"id": "cc-code", "provider": "claude", "name": "Claude Code"},
        ]
        kept = sb.dedupe_terms(raw)
        self.assertEqual([t["id"] for t in kept], ["dsh-1", "cc-review", "cc-code"])


if __name__ == "__main__":
    unittest.main()
