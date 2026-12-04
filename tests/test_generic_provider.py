"""通用 CLI provider：配置校验、命令拼装、正文抽取、与目录/桥的接线。

设计前提（也是本文件主要守住的东西）：
- 配置错了要在**写入时**就拒绝，不能等到跑任务才报错；
- 正文永远不交空字符串 —— 解析不出来就回传原文，让人能看出发生了什么；
- 没有非交互执行入口的条目不能被通用通道"假装接上"（用临时条目验护栏，
  不依赖目录里是否还留着 GUI 占位卡）。

全程用临时配置与临时 bridges.json，不碰项目真实文件。
"""
from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import catalog
from tools import bridge_agent, generic_provider, start_bridges


class _TmpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.providers_path = self.dir / "generic_providers.json"
        self.bridges_path = self.dir / "bridges.json"
        self.patches = [
            mock.patch.object(generic_provider, "PROVIDERS_PATH", self.providers_path),
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges_path),
            mock.patch.object(catalog._generic(), "PROVIDERS_PATH", self.providers_path),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class TestConfig(_TmpBase):
    def test_save_load_roundtrip(self):
        generic_provider.save("demo", {
            "name": "Demo CLI", "bin": "demo", "args": ["run", "--json"],
            "prompt_via": "stdin", "output": "ndjson", "text_path": "result.text",
            "env": {"FOO": 1},
        })
        cfg = generic_provider.load("demo")
        self.assertEqual(cfg["name"], "Demo CLI")
        self.assertEqual(cfg["args"], ["run", "--json"])
        self.assertEqual(cfg["prompt_via"], "stdin")
        self.assertEqual(cfg["output"], "ndjson")
        self.assertEqual(cfg["text_path"], "result.text")
        # env 值统一成字符串：子进程环境只认字符串
        self.assertEqual(cfg["env"], {"FOO": "1"})

    def test_defaults_are_conservative(self):
        cfg = generic_provider.validate("x", {"bin": "x"})
        self.assertEqual(cfg["prompt_via"], "argv")
        self.assertEqual(cfg["output"], "text")
        self.assertEqual(cfg["args"], [])
        self.assertEqual(cfg["name"], "x")

    def test_reject_empty_bin(self):
        with self.assertRaisesRegex(ValueError, "缺 bin"):
            generic_provider.validate("x", {"bin": "   "})

    def test_reject_unknown_prompt_via(self):
        with self.assertRaisesRegex(ValueError, "prompt_via"):
            generic_provider.validate("x", {"bin": "x", "prompt_via": "file"})

    def test_reject_unknown_output(self):
        with self.assertRaisesRegex(ValueError, "output"):
            generic_provider.validate("x", {"bin": "x", "output": "yaml"})

    def test_reject_non_string_args(self):
        with self.assertRaisesRegex(ValueError, "字符串数组"):
            generic_provider.validate("x", {"bin": "x", "args": ["--ok", 3]})

    def test_reject_non_dict_env(self):
        with self.assertRaisesRegex(ValueError, "env"):
            generic_provider.validate("x", {"bin": "x", "env": ["A=1"]})

    def test_load_unknown_lists_known(self):
        generic_provider.save("known", {"bin": "a"})
        with self.assertRaisesRegex(ValueError, "已注册：known"):
            generic_provider.load("missing")

    def test_broken_json_reports_file(self):
        self.providers_path.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不是合法 JSON"):
            generic_provider.list_all()

    def test_remove(self):
        generic_provider.save("gone", {"bin": "a"})
        self.assertTrue(generic_provider.remove("gone"))
        self.assertFalse(generic_provider.remove("gone"))

    def test_list_all_flags_invalid_entry(self):
        # 直接写盘：绕过 save 的校验，模拟手改配置写坏的情况
        self.providers_path.write_text(json.dumps(
            {"version": 1, "providers": {"bad": {"args": []}}}), encoding="utf-8")
        row = generic_provider.list_all()["providers"][0]
        self.assertFalse(row["valid"])
        self.assertIn("bin", row["error"])


class TestArgv(_TmpBase):
    def test_argv_mode_appends_prompt(self):
        cfg = generic_provider.validate("x", {"bin": "cli", "args": ["run", "--json"]})
        argv, stdin_text = generic_provider.argv_for(cfg, "do it")
        self.assertEqual(argv, ["cli", "run", "--json", "do it"])
        self.assertIsNone(stdin_text)

    def test_stdin_mode_keeps_argv_clean(self):
        cfg = generic_provider.validate("x", {"bin": "cli", "args": ["run"],
                                              "prompt_via": "stdin"})
        argv, stdin_text = generic_provider.argv_for(cfg, "do it")
        self.assertEqual(argv, ["cli", "run"])
        self.assertEqual(stdin_text, "do it")

    def test_resolve_bin_absolute_missing(self):
        self.assertEqual(generic_provider.resolve_bin({"bin": str(self.dir / "nope")}), "")

    def test_resolve_bin_on_path(self):
        with mock.patch.object(generic_provider.shutil, "which", return_value="/usr/bin/cli"):
            self.assertEqual(generic_provider.resolve_bin({"bin": "cli"}), "/usr/bin/cli")


class TestExtractBody(_TmpBase):
    def _cfg(self, **kw):
        return generic_provider.validate("x", {"bin": "x", **kw})

    def test_text_mode_returns_raw(self):
        body, extra = generic_provider.extract_body(self._cfg(), "  结果在这  \n")
        self.assertEqual(body, "结果在这")
        self.assertEqual(extra, {})

    def test_json_auto_finds_body(self):
        body, extra = generic_provider.extract_body(
            self._cfg(output="json"), '{"meta": 1, "result": {"text": "hello"}}')
        self.assertEqual(body, "hello")
        self.assertTrue(extra["generic_json"])

    def test_json_text_path_wins(self):
        body, _ = generic_provider.extract_body(
            self._cfg(output="json", text_path="data.answer"),
            '{"text": "外层干扰", "data": {"answer": "对的这个"}}')
        self.assertEqual(body, "对的这个")

    def test_json_invalid_falls_back_to_raw(self):
        body, extra = generic_provider.extract_body(self._cfg(output="json"), "这不是 JSON")
        self.assertEqual(body, "这不是 JSON")
        self.assertIn("generic_fallback", extra)

    def test_json_without_body_falls_back(self):
        body, extra = generic_provider.extract_body(self._cfg(output="json"), '{"meta": 1}')
        self.assertEqual(body, '{"meta": 1}')
        self.assertIn("generic_fallback", extra)

    def test_ndjson_takes_last_body(self):
        raw = 'log line\n{"type":"start"}\n{"result":"第一版"}\n{"result":"最终版"}'
        body, extra = generic_provider.extract_body(self._cfg(output="ndjson"), raw)
        self.assertEqual(body, "最终版")
        self.assertEqual(extra["generic_ndjson_events"], 3)

    def test_ndjson_carries_session_id(self):
        body, extra = generic_provider.extract_body(
            self._cfg(output="ndjson"), '{"result":"ok","session_id":"s-1"}')
        self.assertEqual(body, "ok")
        self.assertEqual(extra["session_id"], "s-1")

    def test_ndjson_without_body_falls_back(self):
        body, extra = generic_provider.extract_body(
            self._cfg(output="ndjson"), '{"type":"start"}\n{"type":"progress"}')
        self.assertIn('{"type":"start"}', body)
        self.assertIn("generic_fallback", extra)

    def test_empty_stdout_never_raises(self):
        body, extra = generic_provider.extract_body(self._cfg(output="ndjson"), "")
        self.assertEqual(body, "")
        self.assertIn("generic_fallback", extra)


class TestBridgeWiring(_TmpBase):
    def _args(self, gid):
        return argparse.Namespace(provider="generic", generic_id=gid)

    def test_provider_argv_uses_config(self):
        generic_provider.save("demo", {"bin": "python", "args": ["-m", "x"],
                                       "prompt_via": "argv"})
        argv = bridge_agent.provider_argv("generic", "hi", self._args("demo"))
        self.assertEqual(argv, ["python", "-m", "x", "hi"])

    def test_provider_argv_stdin_mode_has_no_prompt(self):
        generic_provider.save("demo", {"bin": "python", "prompt_via": "stdin"})
        argv = bridge_agent.provider_argv("generic", "hi", self._args("demo"))
        self.assertEqual(argv, ["python"])

    def test_provider_argv_unknown_id_raises(self):
        with self.assertRaisesRegex(ValueError, "没有 missing"):
            bridge_agent.provider_argv("generic", "hi", self._args("missing"))

    def test_parse_output_needs_cfg(self):
        cfg = generic_provider.validate("x", {"bin": "x", "output": "json"})
        body, _ = bridge_agent.parse_output("generic", '{"result":"ok"}', False, cfg=cfg)
        self.assertEqual(body, "ok")
        # 没给配置时退化成原文，不能抛
        body, _ = bridge_agent.parse_output("generic", '{"result":"ok"}')
        self.assertIn("result", body)

    def test_state_key_separates_generic(self):
        self.assertEqual(bridge_agent._state_key(self._args("opencode")), "generic-opencode")
        self.assertEqual(
            bridge_agent._state_key(argparse.Namespace(provider="claude")), "claude")


class TestCatalogGeneric(_TmpBase):
    def test_six_builtin_providers_unchanged(self):
        self.assertEqual(len(catalog.SUPPORTED_PROVIDERS), 6)
        self.assertNotIn("generic", catalog.SUPPORTED_PROVIDERS)

    def test_can_generic_only_when_cli_exists(self):
        items = {x["id"]: x for x in catalog.list_all()["catalog"]}
        self.assertTrue(items["opencode"]["can_generic"])
        # 目录不再收 GUI 客户端：所有没内置协议的项都应能走通用通道，且不留拒接原因
        for key, item in items.items():
            if not item["supported"]:
                self.assertTrue(item["can_generic"], key)
                self.assertEqual(item["reason"], "", key)
        # 原生支持的项不靠通用通道
        self.assertFalse(items["claude-code"]["can_generic"])

    def test_add_generic_writes_both_files(self):
        r = catalog.add_generic("opencode", {"bin": "opencode",
                                             "args": "run --print-logs false"})
        self.assertTrue(r["created"])
        # 允许前端传字符串参数，按空白切
        self.assertEqual(r["config"]["args"], ["run", "--print-logs", "false"])
        cfg = json.loads(self.bridges_path.read_text(encoding="utf-8"))
        term = cfg["terminals"][0]
        self.assertEqual(term["provider"], "generic")
        self.assertEqual(term["generic_id"], "opencode")
        self.assertEqual(term["id"], "catalog-opencode")
        saved = json.loads(self.providers_path.read_text(encoding="utf-8"))
        self.assertIn("opencode", saved["providers"])

    def test_add_generic_is_idempotent(self):
        catalog.add_generic("opencode", {"bin": "opencode"})
        r = catalog.add_generic("opencode", {"bin": "opencode", "output": "ndjson"})
        self.assertFalse(r["created"])
        cfg = json.loads(self.bridges_path.read_text(encoding="utf-8"))
        self.assertEqual(len(cfg["terminals"]), 1)
        self.assertEqual(r["config"]["output"], "ndjson")

    def test_add_generic_rejects_entry_without_cli(self):
        """目录里已无 GUI 项，但「没有非交互入口就不能接」这条护栏仍要守住。"""
        fake = [{"id": "gui-only", "name": "GUI Only", "provider": None,
                 "cli": "gui-only", "desc": "只有图形界面",
                 "official": "https://example.test", "can_generic": False}]
        with mock.patch.object(catalog, "_CATALOG", fake):
            with self.assertRaisesRegex(ValueError, "非交互执行入口"):
                catalog.add_generic("gui-only", {"bin": "gui"})

    def test_add_generic_defaults_bin_from_catalog(self):
        # 前端把 bin 留空时用目录里的预设名，而不是报错
        r = catalog.add_generic("opencode", {"bin": ""})
        self.assertEqual(r["config"]["bin"], "opencode")

    def test_add_generic_rejects_bad_prompt_via(self):
        with self.assertRaisesRegex(ValueError, "prompt_via"):
            catalog.add_generic("opencode", {"bin": "opencode", "prompt_via": "file"})

    def test_add_on_generic_entry_points_to_generic_api(self):
        with self.assertRaisesRegex(ValueError, "通用通道"):
            catalog.add("opencode")

    def test_remove_cleans_generic_config(self):
        catalog.add_generic("opencode", {"bin": "opencode"})
        r = catalog.remove("opencode")
        self.assertTrue(r["removed"])
        self.assertTrue(r["generic_removed"])
        saved = json.loads(self.providers_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"], {})

    def test_list_reports_generic_count(self):
        catalog.add_generic("opencode", {"bin": "opencode"})
        data = catalog.list_all()
        self.assertEqual(data["generic_count"], 1)
        row = next(x for x in data["catalog"] if x["id"] == "opencode")
        self.assertTrue(row["generic_added"])


class TestStartBridgesWiring(_TmpBase):
    def test_generic_bin_resolved_from_config(self):
        generic_provider.save("demo", {"bin": "definitely-not-on-path-xyz"})
        self.assertEqual(start_bridges._generic_bin("demo"), "")
        with mock.patch.object(start_bridges.generic_provider.shutil, "which",
                               return_value="/usr/bin/demo"):
            self.assertEqual(start_bridges._generic_bin("demo"), "/usr/bin/demo")

    def test_generic_bin_blank_id(self):
        self.assertEqual(start_bridges._generic_bin(""), "")

    def test_build_command_passes_generic_id(self):
        term = {"id": "catalog-opencode", "provider": "generic",
                "generic_id": "opencode", "name": "OpenCode", "concurrency": 2}
        cmd = start_bridges.build_command(term, "python", 300)
        self.assertIn("--generic-id", cmd)
        self.assertEqual(cmd[cmd.index("--generic-id") + 1], "opencode")

    def test_preflight_hint_mentions_generic_config(self):
        rows = start_bridges.preflight(
            {"terminals": []},
            [{"id": "catalog-opencode", "provider": "generic",
              "generic_id": "opencode", "name": "OpenCode"}],
            "http://127.0.0.1:1")
        row = next(r for r in rows if r["label"] == "OpenCode")
        self.assertFalse(row["ok"])
        self.assertIn("generic_providers.json", row["hint"])


class TestGenericEditRoundtrip(_TmpBase):
    """「改参数」必须看到已填过的值，且不能把没提交的字段洗成默认值。"""

    def test_list_all_returns_saved_config_and_terminal(self):
        catalog.add_generic("opencode", {
            "bin": "opencode", "args": "run --quiet", "prompt_via": "stdin",
            "output": "ndjson", "text_path": "result.text", "cwd": "C:/work",
            "concurrency": 5, "accept": "read",
        })
        data = catalog.list_all()
        item = next(x for x in data["catalog"] if x["id"] == "opencode")
        self.assertTrue(item["generic_added"])
        g = item["generic_config"]
        self.assertEqual(g["args"], ["run", "--quiet"])
        self.assertEqual(g["prompt_via"], "stdin")
        self.assertEqual(g["output"], "ndjson")
        self.assertEqual(g["text_path"], "result.text")
        self.assertEqual(item["linked_terminal"]["concurrency"], 5)
        self.assertEqual(item["linked_terminal"]["accept"], "read")

    def test_edit_preserves_unsubmitted_fields(self):
        catalog.add_generic("opencode", {
            "bin": "opencode", "cwd": "C:/work", "env": {"K": "V"},
            "notes": "keep me", "concurrency": 5, "accept": "read",
        })
        # 模拟表单：只提交界面上有的字段
        r = catalog.add_generic("opencode", {
            "bin": "opencode", "args": "run", "prompt_via": "argv",
            "output": "text", "text_path": "", "cwd": "C:/work",
        })
        self.assertFalse(r["created"])
        self.assertEqual(r["config"]["env"], {"K": "V"})
        self.assertEqual(r["config"]["notes"], "keep me")
        cfg = json.loads(self.bridges_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["terminals"][0]["concurrency"], 5)
        self.assertEqual(cfg["terminals"][0]["accept"], "read")

    def test_remove_cleans_orphan_config(self):
        """bridges.json 里没有终端、但通用配置还在：过去会永远删不掉。"""
        generic_provider.save("opencode", {"bin": "opencode"})
        self.bridges_path.write_text(
            json.dumps({"platform": "http://127.0.0.1:8000", "terminals": []}),
            encoding="utf-8")
        out = catalog.remove("opencode")
        self.assertTrue(out["removed"])
        self.assertTrue(out["generic_removed"])
        saved = json.loads(self.providers_path.read_text(encoding="utf-8"))
        self.assertNotIn("opencode", saved["providers"])


if __name__ == "__main__":
    unittest.main()
