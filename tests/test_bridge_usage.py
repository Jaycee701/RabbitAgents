"""dsh / pi 桥的 token 用量上报回归（2026-11-10）。

真实库实测：17 个任务 / 14 次执行，llm_usage 只有 2 条，全部来自 claude 桥；
dsh 与 pi 跑的 4 个 Completed 任务 `tokens_reported=0`、output_data 里连 usage 键都没有。
根因不是 CLI 不给，是 `tools/bridge_agent.py` 的 `_parse_dsh_stream` / `_parse_pi_stream`
只提正文与会话信息，一行用量都没读；`summarize_steps` 里给「其它 provider」准备的
通用分支又是死代码（全文件只被调用一次，写死 "claude"）。

这里验证：认得出常见用量形状就收进 data.usage（平台 usage.from_result 的第 2 优先级），
认不出就什么都不写 —— 不估算、不把 0 伪装成用量。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import usage as usage_mod
from tools import bridge_agent as ba


def _ndjson(*events) -> str:
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events)


class TestUsageFromEvent(unittest.TestCase):
    def test_container_usage(self):
        got = ba._usage_from_event({"type": "status", "usage": {
            "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}})
        self.assertEqual(got["input_tokens"], 100)

    def test_flat_token_fields(self):
        got = ba._usage_from_event({"type": "result",
                                    "prompt_tokens": 12, "completion_tokens": 7})
        self.assertEqual(got["prompt_tokens"], 12)

    def test_stats_container(self):
        got = ba._usage_from_event({"stats": {"total_tokens": 99}})
        self.assertEqual(got["total_tokens"], 99)

    def test_cost_attached(self):
        got = ba._usage_from_event({"usage": {"input_tokens": 1}, "total_cost_usd": 0.25})
        self.assertEqual(got["cost_usd"], 0.25)

    def test_unknown_dict_is_not_usage(self):
        self.assertIsNone(ba._usage_from_event({"usage": {"foo": "bar"}}))
        self.assertIsNone(ba._usage_from_event({"type": "final", "text": "结论"}))


class TestDshParsing(unittest.TestCase):
    def test_usage_reaches_platform_normalizer(self):
        text = _ndjson(
            {"type": "session", "sessionId": "s1"},
            {"type": "text", "text": "侦察结论"},
            {"type": "status", "phase": "turn_end", "model": "deepseek-v4-flash[1m]",
             "usage": {"prompt_tokens": 70819, "completion_tokens": 38306, "total_tokens": 109125}},
        )
        body, meta = ba._parse_dsh_stream(text)
        self.assertIn("侦察结论", body)
        self.assertIn("usage", meta)
        got = usage_mod.from_result({"data": meta})
        self.assertIsNotNone(got)
        self.assertEqual(got["prompt"], 70819)
        self.assertEqual(got["completion"], 38306)
        self.assertEqual(usage_mod.model_of({"data": meta}), "deepseek-v4-flash[1m]")

    def test_no_usage_is_not_invented(self):
        text = _ndjson({"type": "session", "sessionId": "s1"},
                       {"type": "final", "text": "完成"})
        _body, meta = ba._parse_dsh_stream(text)
        self.assertNotIn("usage", meta)
        self.assertIsNone(usage_mod.from_result({"data": meta}))

    def test_last_usage_wins(self):
        text = _ndjson(
            {"type": "status", "usage": {"prompt_tokens": 10}},
            {"type": "status", "usage": {"prompt_tokens": 90, "completion_tokens": 20}},
        )
        _body, meta = ba._parse_dsh_stream(text)
        got = usage_mod.from_result({"data": meta})
        self.assertEqual(got["prompt"], 90)  # 累计值在收尾事件


class TestPiParsing(unittest.TestCase):
    def test_usage_reaches_platform_normalizer(self):
        text = _ndjson(
            {"type": "session", "sessionId": "p1"},
            {"type": "message", "message": {"role": "assistant", "content": "完成"}},
            {"type": "result", "result": "完成", "model": "pi-model",
             "usage": {"input_tokens": 321, "output_tokens": 88, "total_tokens": 409}},
        )
        body, meta = ba._parse_pi_stream(text)
        self.assertIn("完成", body)
        got = usage_mod.from_result({"data": meta})
        self.assertIsNotNone(got)
        self.assertEqual(got["prompt"], 321)
        self.assertEqual(got["completion"], 88)

    def test_no_usage_is_not_invented(self):
        text = _ndjson({"type": "result", "result": "只给了结论，没有 token 统计"})
        _body, meta = ba._parse_pi_stream(text)
        self.assertNotIn("usage", meta)
        self.assertIsNone(usage_mod.from_result({"data": meta}))

    def test_real_pi_session_shape_is_accumulated(self):
        """实测 ~/.pi/agent/sessions/*.jsonl：usage 嵌在 message 里，字段是 input/output。"""
        def msg(inp, out, cache_read, total_tokens, cost, model="deepseek-flash"):
            return {"type": "message", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "结论"}],
                "provider": "deepseek", "model": model,
                "usage": {"input": inp, "output": out, "cacheRead": cache_read,
                          "cacheWrite": 0, "reasoning": 0, "totalTokens": total_tokens,
                          "cost": {"input": cost, "output": 0.0, "cacheRead": 0.0,
                                   "cacheWrite": 0.0, "total": cost}}}}
        text = _ndjson(msg(2904, 91, 0, 2995, 0.00098),
                       msg(383, 80, 2816, 3279, 0.00023))
        _body, meta = ba._parse_pi_stream(text)
        self.assertEqual(usage_mod.model_of({"data": meta}), "deepseek-flash")
        # 单轮 totalTokens 绝不能透传，否则 normalize 会拿单轮值当总量
        self.assertNotIn("total_tokens", meta["usage"])
        got = usage_mod.from_result({"data": meta})
        self.assertEqual(got["prompt"], 2904 + 383)
        self.assertEqual(got["completion"], 91 + 80)
        self.assertEqual(got["cache_read"], 2816)
        self.assertFalse(got["cache_in_prompt"])  # pi 的 input 不含 cacheRead
        self.assertEqual(got["total"], 2904 + 383 + 91 + 80 + 2816)
        self.assertAlmostEqual(got["cost_usd"], 0.00098 + 0.00023)

    def test_single_pi_round_not_mistaken_for_total(self):
        got = ba._pi_usage_from_message({"usage": {
            "input": 100, "output": 20, "cacheRead": 0, "totalTokens": 120,
            "cost": {"total": 0.001}}})
        self.assertNotIn("total_tokens", got)
        self.assertEqual(got["input_tokens"], 100)
        self.assertEqual(got["cost_usd"], 0.001)


if __name__ == "__main__":
    unittest.main()
