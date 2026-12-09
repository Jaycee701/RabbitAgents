"""CLI 协议探测：子命令识别、输出形态判定、argv/stdin 自动选择。

守住的东西：
- 探测必须**只读**：不写配置、不写文件，只返回建议；
- 子命令识别不能把 `<prompt>` / `[opts]` 这类参数占位符当命令；
- 输出形态判定跟桥侧 extract_body 同一套口径（json → ndjson → text）；
- argv 拿不到正文时自动改试 stdin；
- 超时/找不到的 bin 要如实报，不瞎猜配置。

全程用临时假 CLI，不执行真实外部 Agent，不碰项目配置。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tools import probe_protocol as pp


class TestAnalyzeOutput(unittest.TestCase):
    def test_plain_text(self):
        mode, path, why = pp._analyze_output("就绪")
        self.assertEqual(mode, "text")
        self.assertEqual(path, "")
        self.assertIn("纯文本", why)

    def test_empty_output(self):
        mode, path, why = pp._analyze_output("")
        self.assertEqual((mode, path), ("text", ""))
        self.assertIn("无输出", why)

    def test_json_nested_body(self):
        mode, path, why = pp._analyze_output('{"result":{"text":"JSON就绪"}}')
        self.assertEqual(mode, "json")
        self.assertEqual(path, "result.text")
        self.assertIn("result.text", why)

    def test_json_top_level_body(self):
        mode, path, _ = pp._analyze_output('{"content":"正文"}')
        self.assertEqual((mode, path), ("json", "content"))

    def test_ndjson_events(self):
        out = '\n'.join([
            json.dumps({"type": "log", "text": "thinking"}),
            json.dumps({"type": "final", "text": "NDJSON就绪"}),
        ])
        mode, path, why = pp._analyze_output(out)
        self.assertEqual(mode, "ndjson")
        self.assertEqual(path, "text")
        self.assertIn("2 行", why)

    def test_invalid_json_falls_back_to_text(self):
        mode, path, _ = pp._analyze_output('{"broken":')
        self.assertEqual((mode, path), ("text", ""))


class TestDetectSubcommand(unittest.TestCase):
    def test_run_from_usage(self):
        self.assertEqual(pp._detect_subcommand("Usage: pt run [opts] <prompt>"), "run")

    def test_exec_from_usage(self):
        self.assertEqual(pp._detect_subcommand("Usage: agent exec <task> [--json]"), "exec")

    def test_placeholder_not_subcommand(self):
        # <prompt> 和 [opts] 是参数占位符，不能被当成子命令
        self.assertEqual(pp._detect_subcommand("Usage: pj [opts] <prompt>"), "")
        self.assertEqual(pp._detect_subcommand("Usage: cli <command> [args]"), "")

    def test_commands_block(self):
        help_text = "Commands:\n  chat   Start chat\n  serve  Start server"
        self.assertEqual(pp._detect_subcommand(help_text), "chat")

    def test_empty_help(self):
        self.assertEqual(pp._detect_subcommand(""), "")


class TestNonInteractiveFlag(unittest.TestCase):
    """TUI 型 CLI 靠标志进入单轮模式；认不出来就会把全屏界面拉起来。"""

    GROK_HELP = """Grok Build TUI

Usage: grok [OPTIONS] [PROMPT]... [COMMAND]

  -p, --single [<PROMPT>]
          Single-turn prompt. Prints the response to stdout and exits
      --output-format <OUTPUT_FORMAT>
          Output format for headless mode [default: plain]
  agent        Run Grok without the interactive UI
"""

    def test_grok_single_flag(self):
        # `-p, --single` 取长标志：读起来更清楚，也不用猜某个短标志会不会改义
        self.assertEqual(pp._detect_noninteractive_flag(self.GROK_HELP), "--single")

    def test_plain_cli_has_no_flag(self):
        help_text = "Usage: tool [opts] <prompt>\n\n  -h, --help     Print help\n"
        self.assertEqual(pp._detect_noninteractive_flag(help_text), "")

    def test_valued_flag_not_picked(self):
        """带 <值> 的标志自己不会生效，选它就是造一条坏命令。"""
        help_text = "  --output-format <FORMAT>\n          Output format for headless mode\n"
        self.assertEqual(pp._detect_noninteractive_flag(help_text), "")

    def test_headless_flag(self):
        help_text = "  --headless\n          Run in non-interactive mode\n"
        self.assertEqual(pp._detect_noninteractive_flag(help_text), "--headless")


class TestTuiDetection(unittest.TestCase):
    def test_few_ansi_is_fine(self):
        self.assertFalse(pp._looks_like_tui("\x1b[0m" * 5))

    def test_many_ansi_looks_like_tui(self):
        self.assertTrue(pp._looks_like_tui("\x1b[0m" * 50))

    def test_alt_screen_is_tui(self):
        self.assertTrue(pp._looks_like_tui("\x1b[?1049h 界面"))

    def test_empty_is_not_tui(self):
        self.assertFalse(pp._looks_like_tui(""))


class TestErrorHints(unittest.TestCase):
    def test_not_signed_in_with_command(self):
        text = ("Error: Not signed in. To authenticate without a browser, run:\n"
                "  grok login --device-code\n")
        why, line = pp._looks_like_error(text)
        self.assertEqual(why, "未登录")
        # 命令在下一行，必须一起带出来，否则用户不知道该跑什么
        self.assertIn("grok login --device-code", line)

    def test_balance(self):
        why, line = pp._looks_like_error("QUOTA: Insufficient Balance")
        self.assertEqual(why, "余额不足")
        self.assertIn("Insufficient Balance", line)

    def test_clean_output(self):
        self.assertEqual(pp._looks_like_error("就绪"), ("", ""))


class TestProbe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.py = sys.executable

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_cli(self, name: str, script: str) -> str:
        """造一个 .cmd 假 CLI：bin 是本模块能直接执行的绝对路径。"""
        sp = self.dir / f"{name}.py"
        sp.write_text(script, encoding="utf-8")
        cmd = self.dir / f"{name}.cmd"
        # .bat/.cmd 必须纯 ASCII（Windows cmd 解析 UTF-8 会间歇性截断）
        cmd.write_text(f'@echo off\r\n"{self.py}" "{sp}" %*\r\n', encoding="ascii")
        return str(cmd)

    def test_missing_bin(self):
        r = pp.probe("")
        self.assertFalse(r["ok"])
        self.assertIn("不能为空", r["warning"])

    def test_not_found_bin(self):
        r = pp.probe("definitely-not-a-real-cli-xyz-9876")
        self.assertFalse(r["ok"])
        self.assertFalse(r["resolved"])
        self.assertIn("找不到", r["warning"])

    def test_text_with_run_subcommand(self):
        cli = self._fake_cli("txt", '''\
import sys
if "--help" in sys.argv:
    print("Usage: txt run [opts] <prompt>")
else:
    print("就绪")
''')
        r = pp.probe(cli, timeout=15)
        self.assertTrue(r["ok"])
        self.assertEqual(r["confidence"], "high")
        self.assertEqual(r["config"]["args"], ["run"])
        self.assertEqual(r["config"]["prompt_via"], "argv")
        self.assertEqual(r["config"]["output"], "text")

    def test_json_output(self):
        cli = self._fake_cli("js", '''\
import sys, json
if "--help" in sys.argv:
    print("Usage: js [opts] <prompt>")
else:
    print(json.dumps({"result": {"text": "JSON就绪"}}))
''')
        r = pp.probe(cli, timeout=15)
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"]["output"], "json")
        self.assertEqual(r["config"]["text_path"], "result.text")

    def test_ndjson_output(self):
        cli = self._fake_cli("nd", '''\
import sys, json
if "--help" in sys.argv:
    print("Usage: nd [opts] <prompt>")
else:
    print(json.dumps({"type": "log", "text": "thinking"}))
    print(json.dumps({"type": "final", "text": "NDJSON就绪"}))
''')
        r = pp.probe(cli, timeout=15)
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"]["output"], "ndjson")
        self.assertEqual(r["config"]["text_path"], "text")

    def test_stdin_fallback(self):
        cli = self._fake_cli("stdin", '''\
import sys
if "--help" in sys.argv:
    print("Usage: stdin [opts]")
else:
    s = sys.stdin.read()
    if s.strip():
        print("STDIN_OK:" + s.strip()[:10])
''')
        r = pp.probe(cli, timeout=15)
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"]["prompt_via"], "stdin")
        self.assertIn("stdin", " ".join(r["evidence"]))

    def test_probe_does_not_write_config(self):
        """探测绝不落盘：只返回建议，写入是 /generic 的事。"""
        from tools import generic_provider as gp
        before = gp.PROVIDERS_PATH.read_text(encoding="utf-8") if gp.PROVIDERS_PATH.exists() else None
        cli = self._fake_cli("nowrite", 'import sys\nprint("就绪")\n')
        pp.probe(cli, timeout=15)
        after = gp.PROVIDERS_PATH.read_text(encoding="utf-8") if gp.PROVIDERS_PATH.exists() else None
        self.assertEqual(before, after)

    @unittest.skipIf(os.name != "nt", "Windows .cmd 包装")
    def test_windows_cmd_wrapper(self):
        cli = self._fake_cli("win", 'import sys\nprint("WIN就绪")\n')
        r = pp.probe(cli, timeout=15)
        self.assertTrue(r["ok"])
        self.assertTrue(r["resolved"])


if __name__ == "__main__":
    unittest.main()
