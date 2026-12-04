"""DeepSeek 官方价目表计价（峰谷 + 旧模型归一 + 空模型兜底）。"""
import unittest

from backend import pricing


class TestDeepSeekPricing(unittest.TestCase):
    def test_model_normalization(self):
        for raw in ("deepseek-v4-flash[1m]", "deepseek-v4-flash", "deepseek-chat", "deepseek-flash"):
            self.assertEqual(pricing.normalize_model(raw), "deepseek-flash", raw)
        self.assertEqual(pricing.normalize_model("deepseek-v4-pro"), "deepseek-v4-pro")
        self.assertEqual(pricing.normalize_model("claude-sonnet"), "")

    def test_peak_windows(self):
        self.assertTrue(pricing.is_peak("2026-11-16T10:30:00+08:00"))  # 周一上午
        self.assertFalse(pricing.is_peak("2026-11-16T13:00:00+08:00"))  # 午休
        self.assertFalse(pricing.is_peak("2026-11-15T10:30:00+08:00"))  # 周日
        self.assertFalse(pricing.is_peak("2026-10-01T10:30:00+08:00"))  # 国庆
        self.assertTrue(pricing.is_peak("2026-02-14T10:30:00+08:00"))   # 调休上班

    def test_price_math(self):
        # 高峰 flash：输入未命中 2 元/M，输出 8 元/M
        p = pricing.price_row("2026-11-16T10:30:00+08:00", "deepseek-flash", 1_000_000, 1_000_000)
        self.assertEqual(p["window"], "高峰")
        self.assertAlmostEqual(p["cny"], 10.0, places=3)
        # 同样的量，午休（空闲）价格减半
        q = pricing.price_row("2026-11-16T13:00:00+08:00", "deepseek-flash", 1_000_000, 1_000_000)
        self.assertAlmostEqual(q["cny"], 5.0, places=3)

    def test_empty_model_falls_back_to_flash(self):
        p = pricing.price_row("2026-11-16T10:30:00+08:00", "", 1000, 100)
        self.assertTrue(p["assumed"])
        self.assertEqual(p["model"], "deepseek-flash")


if __name__ == "__main__":
    unittest.main()
