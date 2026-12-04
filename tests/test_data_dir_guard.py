"""数据目录闸门：测试进程不许碰真实 data/rabbit.db。

2026-11-09 真实事故：`python -m unittest discover -s tests`（少了 `-t .`）
让 `tests/__init__.py` 不生效，整套测试跑在真实库上，每个 setUp 的
`db.reset_all()` 逐张清空业务表 —— 两个在跑的项目连同历史记录被清空，
事后翻空闲页只捞回一批测试夹具，真实记录已无法恢复。

`config._guard_test_data_dir()` 就是防这一下的。这个测试把它的三条分支钉住，
免得哪天被"顺手简化"掉。
"""
from __future__ import annotations

import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from backend import config


class TestDataDirGuard(unittest.TestCase):
    def test_rejects_real_data_dir_under_test_runner(self):
        """测试进程里指向仓库 data/ 必须直接拒绝。"""
        real = Path(config.ROOT) / "data"
        with mock.patch.object(config, "DATA_DIR", real):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("RABBIT_ALLOW_REAL_DATA", None)
                with self.assertRaises(RuntimeError) as ctx:
                    config._guard_test_data_dir()
        msg = str(ctx.exception)
        self.assertIn("测试进程正在使用真实数据目录", msg)
        # 报错要给出可执行的修法，不能只说"你错了"
        self.assertIn("-t .", msg, "必须提示 python -m unittest discover -s tests -t .")
        self.assertIn("RABBIT_ALLOW_REAL_DATA=1", msg)

    def test_allows_temp_data_dir(self):
        """临时目录下的库是测试自己的，放行。"""
        tmp = Path(tempfile.gettempdir()) / "rabbit-guard-check"
        with mock.patch.object(config, "DATA_DIR", tmp):
            os.environ.pop("RABBIT_ALLOW_REAL_DATA", None)
            config._guard_test_data_dir()  # 不抛就是通过

    def test_actual_test_data_dir_is_temp(self):
        """进程实际使用的库必须在临时目录，不能靠启动姿势碰运气。"""
        self.assertFalse(config.is_real_data_dir(), f"测试正指向真实库：{config.DATA_DIR}")

    def test_bridge_state_dir_is_temp(self):
        """桥状态文件也必须落在临时目录，不能弄脏 tools/.bridge/。"""
        from tools import bridge_agent

        tmp = Path(tempfile.gettempdir()).resolve()
        state = bridge_agent.STATE_DIR.resolve()
        self.assertTrue(
            state == tmp or tmp in state.parents,
            f"桥状态目录不在临时目录：{state}",
        )

    def test_explicit_override_allows_real_dir(self):
        """人工排查要动真实库时，显式开关可以放行。"""
        real = Path(config.ROOT) / "data"
        with mock.patch.object(config, "DATA_DIR", real):
            with mock.patch.dict(os.environ, {"RABBIT_ALLOW_REAL_DATA": "1"}):
                config._guard_test_data_dir()

    def test_no_guard_outside_test_runner(self):
        """正常起服务（没有测试框架）时不能拦 —— 否则线上根本起不来。

        用替身 sys 而不是真的往 sys.modules 里删东西：删了 unittest 再重新
        import 会得到一个全新的模块对象，后面的用例很容易莫名其妙地红。
        """
        real = Path(config.ROOT) / "data"
        stub_sys = types.SimpleNamespace(modules={"os": os})  # 没有 unittest / pytest
        with mock.patch.object(config, "DATA_DIR", real):
            with mock.patch.object(config, "sys", stub_sys):
                config._guard_test_data_dir()  # 不抛就是通过

    def test_reset_all_refuses_real_data_dir(self):
        """`db.reset_all()` 自己必须拦住真实库 —— 这是 2026-11-25 第二次事故的修法。

        import 期的闸门（`_guard_test_data_dir`）依赖 sys.modules 里恰好有
        unittest，换个跑法就能绕过去；而 reset_all 一旦执行，项目/任务/报告
        就是不可逆地没了。所以闸门必须装在动手的那一刻。
        """
        from backend import db

        real = Path(config.ROOT) / "data"
        with mock.patch.object(config, "DATA_DIR", real):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("RABBIT_ALLOW_REAL_DATA", None)
                with self.assertRaises(RuntimeError) as ctx:
                    db.reset_all()
        msg = str(ctx.exception)
        self.assertIn("拒绝清空真实数据库", msg)
        self.assertIn("force=True", msg)

    def test_reset_all_allows_explicit_force(self):
        """显式 force=True 才放行真实库（供「演示前重置」这类主动操作）。"""
        from backend import db

        src = (Path(config.ROOT) / "backend" / "db.py").read_text(encoding="utf-8")
        seg = src.split("def reset_all(", 1)[1][:1200]
        self.assertIn("force: bool = False", seg, "reset_all 缺少默认安全的 force 参数")
        self.assertIn("force=True", seg)

    def test_settings_reset_clears_overrides(self):
        """reset_all() 必须连 settings 一起清。

        跨用例污染的实证：某个用例把 orchestrator.task_timeout 写成 930，
        reset_all() 不清 settings，下一个用例读到 930 就失败 —— 但单独跑
        那个用例又没事。这种"只有全量跑才红"的问题排查成本极高。
        """
        src = (Path(config.ROOT) / "backend" / "db.py").read_text(encoding="utf-8")
        body = src.split("def reset_all(", 1)
        self.assertEqual(len(body), 2, "找不到 reset_all")
        seg = body[1][:4000]
        self.assertIn("settings", seg, "reset_all 没清 settings 表")
        self.assertIn("DEFAULT_SETTINGS", seg, "清了 settings 却没重新播种默认值")


if __name__ == "__main__":
    unittest.main()
