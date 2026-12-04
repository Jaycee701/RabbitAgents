"""编码卫生：被字节级截断劈开的多字节字符必须可读地收尾，不能变成一排方块。

背景（2026-12-02 用户反馈"查看一遍乱码"，截图里是 `���ү�`）：
- agent 用 `head -c N` / `cut -c` 抓网页，这些工具按**字节**截断，
  正好切在多字节字符中间。实测「認證方式」的「式」（E5 BC 8F）只剩 E5。
- 桥当年用 `bytes.decode("utf-8", errors="replace")`，残字节变 \ufffd，
  且不可逆 —— 库里 25/723 个步骤带着这种方块。
- 前端只能显示方块，用户看到的是一片乱码。

现在的约定：
1. 解码不用 replace，改 surrogateescape，保留"这里有问题"的事实；
2. 入库前把 \ufffd / surrogate 统一收成 …（可读、且不会把 json.dumps 打挂）；
3. 前端渲染再兜一层，历史脏数据也能立刻显示干净。
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tools import bridge_agent as B

ROOT = Path(__file__).resolve().parent.parent


class TestBridgeSanitize(unittest.TestCase):
    def test_broken_bytes_become_ellipsis(self):
        """「式」只剩首字节 E5 —— 解码后应收成 …，不是方块。"""
        raw = "認證方".encode("utf-8") + b"\xe5" + "\n請選擇".encode("utf-8")
        text = B._decode_cli_line(raw)
        cleaned = B._sanitize_text(text)
        self.assertNotIn("\ufffd", cleaned)
        self.assertIn("…", cleaned)
        self.assertIn("認證方", cleaned)
        self.assertIn("請選擇", cleaned)

    def test_valid_utf8_untouched(self):
        raw = "完全正常的中文".encode("utf-8")
        self.assertEqual(B._sanitize_text(B._decode_cli_line(raw)), "完全正常的中文")

    def test_surrogate_stripped(self):
        """surrogate 不清掉会让 json.dumps / encode 直接抛错，把上报打挂。"""
        broken = "abc" + "\udce5" + "def"
        cleaned = B._sanitize_text(broken)
        self.assertNotIn("\udce5", cleaned)
        self.assertEqual(cleaned, "abc…def")
        json.dumps({"text": cleaned}).encode("utf-8")   # 不抛错即为合格

    def test_utf16_still_supported(self):
        """UTF-16LE 的兼容逻辑不能被改坏（WSL 场景）。

        真实场景带 BOM（`\xff\xfe`）；没有 BOM 时靠高密度零字节识别。
        """
        raw = b"\xff\xfe" + "服务未启动".encode("utf-16-le")
        self.assertIn("服务未启动", B._sanitize_text(B._decode_cli_line(raw)))
        # 无 BOM 但零字节密集（ASCII 为主的报错）也要能认出来
        raw2 = "error: port 8000 in use".encode("utf-16-le")
        self.assertIn("port 8000", B._sanitize_text(B._decode_cli_line(raw2)))


class TestStepsSanitized(unittest.TestCase):
    def test_summarize_steps_cleans_output(self):
        """步骤出口必须过清洗，否则脏文本原样进库。"""
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "認證方\ufffd式"}]},
        }, ensure_ascii=False)
        steps = B.summarize_steps(line + "\n", "claude")
        joined = " ".join(str(s.get("text") or s.get("input") or "") for s in steps)
        self.assertNotIn("\ufffd", joined)


class TestFrontendCleanup(unittest.TestCase):
    def test_clean_broken_text_exists_and_used(self):
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("function cleanBrokenText", core)
        self.assertIn("\\uFFFD+", core)
        # 步骤正文、检索片段、对话气泡三处渲染都要清洗
        self.assertIn("cleanBrokenText(text)", core)
        self.assertIn("cleanBrokenText(t.snippet)", analytics)
        self.assertIn("cleanBrokenText(m.body", analytics)

    def test_output_block_also_cleaned(self):
        """任务详情的「输出」区（task.output）也曾直接塞 <pre>，必须走同一套。"""
        modals = (ROOT / "frontend" / "app-modals.js").read_text(encoding="utf-8")
        self.assertIn("stepBodyHtml(task.output", modals)

    def test_repeat_lines_compressed(self):
        """同一行刷 N 遍（实测 trace_holds_body × 8）要压成一行。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("function compressRepeats", core)
        self.assertIn("_REPEAT_MIN", core)
        self.assertIn("重复 ${n} 次", core)

    def test_handoff_bar_cleaned(self):
        """底部「材料交接」的事件文本来自 SSE，同样可能带 \uFFFD。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("cleanBrokenText(pick.message", core)
        self.assertIn("cleanBrokenText((last.message", core)

    def test_long_single_line_truncated(self):
        """命令 JSON 单行 200+ 字符，只按行数截断不生效，会横向溢出被裁掉。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("maxChars", core)
        self.assertIn("展开完整内容", core)

    def test_fully_broken_text_explained(self):
        """整段都是乱码时，不能只甩一个省略号让人以为程序坏了。"""
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("被按字节截断", core)

    def test_step_numbering_continuous(self):
        """步数显示连续序号，原始事件号放 title —— 直接用 s.i 会跳号。"""
        ops = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("function wfStepHtml(s, pos)", ops)
        self.assertIn("第 ${i + 1} 步", analytics)
        self.assertIn("原始事件序号", ops)
        self.assertIn("原始事件序号", analytics)

    def test_utf8_fallback_uses_surrogateescape(self):
        """回归：UTF-8 兜底不能再退回 errors='replace'（乱码不可逆的源头）。

        UTF-16 分支用 replace 是**故意**的：有 BOM/零字节对齐，不会劈开字符。
        只有 UTF-8 兜底这一条路径必须保留残字节。
        """
        src = (ROOT / "tools" / "bridge_agent.py").read_text(encoding="utf-8")
        block = src[src.index("def _decode_cli_line"):src.index("def _spawn_collect")]
        self.assertIn("surrogateescape", block)
        # 最后一条返回（UTF-8 兜底）必须是 surrogateescape
        tail = block.rstrip().rsplit("return ", 1)[-1]
        self.assertIn("surrogateescape", tail)


if __name__ == "__main__":
    unittest.main()
