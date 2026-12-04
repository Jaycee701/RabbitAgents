"""命令行长度 / .cmd shim 投递回归（2026-11-10）。

真实故障：`tk_9b15e76e7e`「交叉复核与误报剔除」连失败 3 次，
error = `The command line is too long.`，下游汇总任务跟着永久阻塞。

根因两条叠加：
1. 平台拼的 upstream 段 299,612 字，`_context_block` 裁完仍有 22,113 字；
2. `claude.CMD` 指向的是原生 `claude.exe`，`shim_entry_argv()` 只认 node 入口
   （且 node 检查失败就提前 return []）→ 回落 `cmd /c`，命令行上限只有 8191。

修复：exe shim 直调、dsh PATH 分支也走 cli_argv、上下文上限对齐
CreateProcess 32767、argv 投递前做保首尾压缩守卫。
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import bridge_agent as ba


class TestCaps(unittest.TestCase):
    def test_caps_fit_windows_limits(self):
        self.assertLess(ba.CONTEXT_MAX_CHARS, ba.ARGV_SAFE_CHARS)
        self.assertLess(ba.ARGV_SAFE_CHARS, 32767)   # CreateProcess lpCommandLine
        # .cmd/.bat 包装要经 cmd.exe 转发，硬上限 8191：阈值必须比它更低，
        # 否则长提示词既不压缩也不切 stdin，spawn 时直接报命令行过长。
        self.assertLess(ba.ARGV_SAFE_CHARS_CMD, 8191)
        self.assertLess(ba.ARGV_SAFE_CHARS_CMD, ba.ARGV_SAFE_CHARS)
        self.assertGreater(ba.CONTEXT_MAX_CHARS, 8191)  # 不是靠 cmd /c 的窄阈值

    def test_context_block_respects_cap(self):
        ctx = {"upstream": [{"title": f"T{i}", "capability": "recon",
                             "output": "X" * 20000} for i in range(8)]}
        text = ba._context_block(ctx)
        self.assertLessEqual(len(text), ba.CONTEXT_MAX_CHARS + 64)


class TestClipMiddle(unittest.TestCase):
    def test_short_text_untouched(self):
        self.assertEqual(ba._clip_middle("abc", 100), "abc")

    def test_keeps_head_and_tail(self):
        text = "HEAD-MARK" + "M" * 5000 + "TAIL-MARK"
        out = ba._clip_middle(text, 1000)
        self.assertIn("HEAD-MARK", out)
        self.assertIn("TAIL-MARK", out)
        self.assertIn("中段上游结论已压缩", out)
        self.assertLessEqual(len(out), 1100)

    def test_non_positive_limit_is_noop(self):
        self.assertEqual(ba._clip_middle("abc", 0), "abc")


class TestExeShimDirectArgv(unittest.TestCase):
    """claude.CMD 这类原生 exe shim 不该再套 cmd /c。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @unittest.skipUnless(os.name == "nt", ".cmd shim 只在 Windows")
    def test_exe_shim_is_called_directly(self):
        shim = self.dir / "demo.cmd"
        entry = self.dir / "node_modules" / "demo" / "bin" / "demo.exe"
        entry.parent.mkdir(parents=True)
        entry.write_bytes(b"MZ")
        shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\demo\\bin\\demo.exe"   %*\r\n',
                        encoding="utf-8")
        argv = ba.cli_argv(str(shim))
        self.assertEqual(len(argv), 1)
        self.assertTrue(argv[0].lower().endswith("demo.exe"))
        self.assertNotIn("cmd", [a.lower() for a in argv])

    @unittest.skipUnless(os.name == "nt", ".cmd shim 只在 Windows")
    def test_exe_wins_over_node_when_both_present(self):
        # 有些 shim 里残留 SET node=，但真正入口是 exe；不能因为 node 分支先跑就选错
        shim = self.dir / "both.cmd"
        entry = self.dir / "bin" / "demo.exe"
        entry.parent.mkdir(parents=True)
        entry.write_bytes(b"MZ")
        shim.write_text('SET "node=node"\r\n"%dp0%\\bin\\demo.exe" %*\r\n', encoding="utf-8")
        argv = ba.cli_argv(str(shim))
        self.assertTrue(argv[0].lower().endswith("demo.exe"))

    @unittest.skipUnless(os.name == "nt", ".cmd shim 只在 Windows")
    def test_missing_exe_still_falls_back_to_cmd(self):
        shim = self.dir / "broken.cmd"
        shim.write_text('"%dp0%\\no-such\\demo.exe" %*\r\n', encoding="utf-8")
        self.assertEqual(ba.cli_argv(str(shim)), ["cmd", "/c", str(shim)])


class TestDshPathNoCmd(unittest.TestCase):
    def test_path_mode_does_not_hardcode_cmd_c(self):
        args = types.SimpleNamespace(
            dsh_mode="path", dsh_exe="", dsh_cli_js="", cwd="",
            dsh_profile="headless", dsh_json="off", dsh_bin="", dsh_permission="",
        )
        inv = ba.dsh_invocation(args)
        self.assertEqual(inv["runtime"], "path")
        self.assertNotIn("cmd", [str(x).lower() for x in inv["argv"][:1]],
                         "dsh PATH 分支必须走 cli_argv，不能硬编码 cmd /c")
        self.assertEqual(inv["prompt_via"], "argv")


if __name__ == "__main__":
    unittest.main()


class TestCliOutputDecoding(unittest.TestCase):
    """子进程输出解码：Windows 上经 WSL/GBK 的进程会吐 UTF-16LE。

    2026-11-16 实测：pi 的 bash 走进 WSL 失败，输出每字符后跟 \x00，
    按 UTF-8 硬解成一片 `l\ufffd\u029e g...`，连「服务没起来」都读不出来。
    """

    def test_utf16le_is_decoded(self):
        raw = "Command exited with code 1".encode("utf-16-le")
        self.assertIn("Command exited with code 1", ba._decode_cli_line(raw))

    def test_utf16le_with_bom(self):
        raw = b"\xff\xfe" + "服务不可用".encode("utf-16-le")
        self.assertIn("服务不可用", ba._decode_cli_line(raw))

    def test_utf8_passthrough(self):
        self.assertEqual(ba._decode_cli_line("正常中文输出".encode("utf-8")), "正常中文输出")

    def test_wsl_failure_markers_present(self):
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        self.assertIn("HCS_E_SERVICE_NOT_AVAILABLE", src)
        self.assertIn("Command exited with code", src)


class TestAssessmentCompaction(unittest.TestCase):
    """能力研判在主任务提示词里压缩，但不能把「为什么派它」砍掉。"""

    def test_assessment_trimmed_but_keeps_core(self):
        import json as _json
        from tools.bridge_agent import build_prompt

        assessment = [{"name": "X Agent", "assessment": "最适合指纹侦察与报告汇总，不适合注入类验证。" + "细枝末节" * 60}]
        job = {
            "execution_id": "ex_x",
            "project": {"id": "pj_x", "name": "X", "goal": "目标", "targets": ["http://x"]},
            "task": {"id": "tk_x", "title": "任务", "description": "描述",
                     "capability": "recon", "risk": "passive",
                     "payload": {"agent_assessment": assessment}},
        }
        text = build_prompt(job)["text"]
        self.assertIn("【能力研判摘要", text)
        self.assertIn("最适合指纹侦察", text)
        # 阈值随 prompt 增删伸缩：这里要守的是「研判段被压到 90 字/条」，
        # 不是某个精确总长。2026-12-02 加了「够用即止」纪律后整体长度变化，
        # 阈值从 1800 放宽到 1900，仍远小于未压缩时的 2400+。
        self.assertLess(len(text), 1900, "研判段应压缩全花名册长文")
