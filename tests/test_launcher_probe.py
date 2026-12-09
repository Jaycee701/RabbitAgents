"""启动器的「探测新 CLI 并接入」对话框：下拉条目、结果展示、写入守卫。

守住的东西：
- 目录下拉必须只列「没内置协议 + 能走通用通道」的条目；
- 手动填 bin（无目录条目）探测成功后走 custom-<名> 接入，不能卡在「无法写入」；
- 探测结果要如实显示置信度与警告，低置信度仍可写但要让人看见；
- 探测失败时写入按钮必须禁用，不能把一个空配置写进去。

用注入的假探测函数，不执行真实外部 CLI，不碰项目真实配置。
"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# PyQt5 只在「系统 Python」里装了；全量测试可能跑在没装 Qt 的解释器上
# （比如 WorkBuddy 自带 Python）。缺 Qt 时整组跳过，而不是让 discover 报 import 错。
try:
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover - 取决于跑测试的解释器
    QApplication = None  # type: ignore[assignment]

if QApplication is not None:
    from tools import launcher_gui  # noqa: E402

    _app = QApplication.instance() or QApplication([])


def _fake_ok(bin_path: str) -> dict:
    return {
        "ok": True,
        "config": {"bin": bin_path, "args": ["run"], "prompt_via": "argv",
                   "output": "json", "text_path": "result.text"},
        "confidence": "high",
        "evidence": ["--help 显示子命令 run", "整段 JSON，正文字段 result.text"],
        "warning": "",
        "resolved": True,
    }


def _fake_fail(bin_path: str) -> dict:
    return {
        "ok": False,
        "config": {"bin": bin_path, "args": [], "prompt_via": "argv",
                   "output": "text", "text_path": ""},
        "confidence": "low",
        "evidence": ["argv 与 stdin 均无输出"],
        "warning": "未登录",
        "resolved": True,
    }


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestProbeDialog(unittest.TestCase):
    def test_generic_entries_only(self):
        """下拉里的条目必须都是 can_generic 且没有内置协议。"""
        entries = launcher_gui._ProbeDialog._generic_entries()
        for e in entries:
            self.assertTrue(e.get("can_generic"), f"{e['id']} 不该出现：没标 can_generic")
            self.assertFalse(e.get("supported"), f"{e['id']} 不该出现：已有内置协议")
        # 第一项固定是「手动填写」占位
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_ok)
        self.assertEqual(dlg.combo.itemData(0), "")
        self.assertGreaterEqual(dlg.combo.count(), 1)
        dlg.close()

    def test_probe_result_fills_and_enables(self):
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_ok)
        dlg.edit_bin.setText("opencode")
        self.assertFalse(dlg.btn_apply.isEnabled())  # 探测前不能写
        dlg._start_probe()
        text = dlg.out.toPlainText()
        self.assertIn("high", text)
        self.assertIn("result.text", text)
        self.assertTrue(dlg.btn_apply.isEnabled())
        dlg.close()

    def test_failed_probe_still_allows_manual_confirm(self):
        """探测没拿到正文时，配置里仍有 bin —— 允许写，但输出要写明需人工确认。"""
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_fail)
        dlg.edit_bin.setText("sometool")
        dlg._start_probe()
        text = dlg.out.toPlainText()
        self.assertIn("未拿到正文", text)
        self.assertIn("未登录", text)
        # bin 存在 → 可写；这是刻意的：低置信度也允许人工兜底
        self.assertTrue(dlg.btn_apply.isEnabled())
        dlg.close()

    def test_apply_without_catalog_entry_onboards_custom_cli(self):
        """手动填的目录外 CLI 探测成功后应能接入（走 add_custom_generic），不再是死胡同。"""
        from unittest import mock
        from backend import catalog
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_ok)
        dlg.combo.setCurrentIndex(0)  # 「手动填写」
        dlg.edit_bin.setText("qwen")
        dlg._start_probe()
        fake_ret = {"terminal": {"id": "catalog-custom-qwen", "name": "qwen"}}
        with mock.patch.object(catalog, "add_custom_generic", return_value=fake_ret) as m, \
                mock.patch.object(launcher_gui.QMessageBox, "information"):
            dlg._apply()
        m.assert_called_once()
        self.assertEqual(m.call_args[0][0], "qwen")
        self.assertEqual(m.call_args[0][1]["args"], ["run"])
        self.assertTrue(getattr(dlg, "_applied", False))
        dlg.close()

    def test_apply_without_bin_is_blocked(self):
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_ok)
        dlg.combo.setCurrentIndex(0)
        dlg.edit_bin.setText("")
        called = []
        from unittest import mock
        with mock.patch.object(launcher_gui.QMessageBox, "warning",
                               side_effect=lambda *a, **k: called.append(a)):
            dlg._apply()
        self.assertTrue(called)
        self.assertFalse(getattr(dlg, "_applied", False))
        dlg.close()

    def test_pick_catalog_entry_fills_bin(self):
        entries = launcher_gui._ProbeDialog._generic_entries()
        if not entries:
            self.skipTest("目录里没有可通用接入的条目")
        dlg = launcher_gui._ProbeDialog(probe_fn=_fake_ok)
        dlg.combo.setCurrentIndex(1)   # 第一个真实条目
        eid = dlg.combo.currentData()
        entry = next(e for e in entries if e["id"] == eid)
        want = str(entry.get("path") or entry.get("generic_bin") or entry.get("cli") or "")
        self.assertEqual(dlg.edit_bin.text(), want)
        dlg.close()


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestGenericTerminalVisible(unittest.TestCase):
    """通用通道终端必须出现在启动器表格里 —— 否则用户接入了也看不到、起不来。

    这是实测踩到的坑：探测写入后 bridges.json 里明明有 catalog-grok-build，
    但表格只遍历 discovery 的 6 种内置 provider，那一行永远不显示，
    勾选也就带不上它，「启动桥服务」自然拉不起 grok。
    """

    def test_generic_terminal_appears_in_table(self):
        w = launcher_gui.LauncherWindow()
        try:
            w._refresh_scan()
            terms = w._load_terminals()
            if "generic" not in terms:
                self.skipTest("bridges.json 里没有通用通道终端")
            # 表格里必须有它
            self.assertIn("generic", w.agents, "通用通道终端没被补进 agents")
            self.assertIn("generic", w._rows, "通用通道终端没进表格行")
            # 默认勾选，否则启动桥时不会带上
            self.assertIn("generic", w._checked_providers())
            # 传给 --only 的必须是终端 id，不是 provider 名
            tid = str(w._terminals.get("generic", {}).get("id") or "")
            self.assertTrue(tid.startswith(("catalog-", "generic")), f"终端 id 异常：{tid}")
        finally:
            w.poller.stop()
            w.close()


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestScanFindsGenericCli(unittest.TestCase):
    """扫描必须能发现「本机装了、但还没接入」的通用通道 CLI。

    实测踩到的坑：清空 bridges.json 后 grok 从列表消失，用户以为「扫描不到」。
    真因是 discovery 只认 6 种内置 provider，而 grok 走通用通道。
    """

    def test_installed_generic_cli_is_listed(self):
        from backend import catalog

        w = launcher_gui.LauncherWindow()
        try:
            w._refresh_scan()
            terms = w._load_terminals()
            configured = {str(t.get("catalog_id") or t.get("generic_id") or "")
                          for t in terms.values()}
            expect = []
            for e in catalog.list_all().get("catalog") or []:
                if e.get("supported") or not e.get("can_generic"):
                    continue
                if e.get("path") and e["id"] not in configured:
                    expect.append(f"generic:{e['id']}")
            if not expect:
                self.skipTest("本机没有安装任何 can_generic 的 CLI")
            for key in expect:
                self.assertIn(key, w.agents, f"{key} 装了却没被扫描到")
                self.assertTrue(w.agents[key].get("needs_setup"),
                                f"{key} 应标记 needs_setup（还没配协议）")
                self.assertIn(key, w._rows, f"{key} 没进表格")
        finally:
            w.poller.stop()
            w.close()

    def test_scan_does_not_write_config(self):
        """扫描只读：不许动 bridges.json / data/。"""
        from pathlib import Path
        root = Path(r"C:\Users\21977\Desktop\RabbitAgents")
        before = (root / "bridges.json").read_text(encoding="utf-8")
        w = launcher_gui.LauncherWindow()
        try:
            w._refresh_scan()
        finally:
            w.poller.stop()
            w.close()
        after = (root / "bridges.json").read_text(encoding="utf-8")
        self.assertEqual(before, after, "扫描改了 bridges.json")

    def test_scan_uses_catalog_path_for_non_path_cli(self):
        """装在非 PATH 目录（WinGet/Scoop/pnpm/~/.local/bin）的 CLI 也要列出来。

        实测踩到的坑：CLI 扫描口径分裂 —— 网页端 catalog.list_all() 能扫到
        %LOCALAPPDATA%\\agy\\bin 这类位置，启动器却自己只调 shutil.which()，
        于是刚装完还没重启资源管理器时，网页显示「已安装」、启动器扫不到。
        """
        import tempfile
        from pathlib import Path
        from unittest import mock
        from backend import catalog

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            hit = Path(tmp) / "qwen.exe"
            hit.write_text("MZ", encoding="utf-8")
            with mock.patch.object(catalog.shutil, "which", return_value=None), \
                    mock.patch.object(catalog, "_npm_bin_dir", return_value=Path(tmp) / "no-npm"), \
                    mock.patch.object(catalog, "_package_manager_dirs", return_value=[Path(tmp)]), \
                    mock.patch.object(catalog, "_env_cli_value", return_value=""):
                w = launcher_gui.LauncherWindow()
                try:
                    w._refresh_scan()
                    item = w.agents.get("generic:qwen-code") or {}
                    self.assertTrue(item.get("ok"), "非 PATH 目录里的 qwen 没被扫描到")
                    self.assertEqual(str(item.get("path")), str(hit))
                    self.assertIn("generic:qwen-code", w._rows, "没进表格")
                finally:
                    w.poller.stop()
                    w.close()


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestProbeWorker(unittest.TestCase):
    def test_worker_emits_result(self):
        from tools import probe_protocol
        from unittest import mock
        with mock.patch.object(probe_protocol, "probe", _fake_ok):
            w = launcher_gui._ProbeWorker("opencode")
            got = []
            w.done.connect(lambda r: got.append(r))
            w.run()  # 直接调 run，不起线程，避免测试里等调度
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["ok"])
        self.assertEqual(got[0]["config"]["output"], "json")

    def test_worker_wraps_exception(self):
        from tools import probe_protocol
        from unittest import mock
        with mock.patch.object(probe_protocol, "probe",
                               side_effect=RuntimeError("boom")):
            w = launcher_gui._ProbeWorker("x")
            got = []
            w.done.connect(lambda r: got.append(r))
            w.run()
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]["ok"])
        self.assertIn("boom", got[0]["warning"])


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestMultiGenericAndLifecycle(unittest.TestCase):
    def test_multiple_generic_terminals_coexist_without_overwriting(self):
        """接入 2 个及以上通用通道 CLI 时，_load_terminals 与状态判定不能互相覆盖。"""
        import json
        from unittest import mock

        fake_bridges = json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [
                {"id": "catalog-opencode", "provider": "generic", "name": "OpenCode",
                 "generic_id": "opencode", "catalog_id": "opencode"},
                {"id": "catalog-grok-build", "provider": "generic", "name": "Grok Build",
                 "generic_id": "grok-build", "catalog_id": "grok-build"},
            ],
        })
        w = launcher_gui.LauncherWindow()
        try:
            with mock.patch("pathlib.Path.read_text", return_value=fake_bridges):
                terms = w._load_terminals()
            self.assertIn("generic", terms)
            self.assertIn("generic:grok-build", terms)
            self.assertEqual(terms["generic"]["id"], "catalog-opencode")
            self.assertEqual(terms["generic:grok-build"]["id"], "catalog-grok-build")

            # 在线心跳状态必须按各自终端名独立匹配，不能串台
            w._terminals = terms
            w.agents = {
                "generic": {"ok": True, "name": "OpenCode", "provider": "generic"},
                "generic:grok-build": {"ok": True, "name": "Grok Build", "provider": "generic"},
            }
            w._online = True
            w._agents = {"generic": [{"name": "OpenCode"}, {"name": "Grok Build"}]}
            w._workers = {
                "OpenCode": {"status": "online"},
                "Grok Build": {"status": "offline"},
            }
            self.assertEqual(w._provider_state("generic")[0], "在线")
            self.assertEqual(w._provider_state("generic:grok-build")[0], "已接入 · 离线")
        finally:
            w.poller.stop()
            w.close()

    def test_close_event_waits_for_active_stop_and_prep_workers(self):
        """退出窗口时必须等待 _stop_workers 列表与 _platform_prep_worker 收尾。"""
        w = launcher_gui.LauncherWindow()
        waited = []

        class _DummyWorker:
            def __init__(self, tag):
                self.tag = tag

            def isRunning(self):
                return True

            def wait(self, ms):
                waited.append((self.tag, ms))
                return True

        w._stop_workers = [_DummyWorker("stop1")]  # type: ignore[list-item]
        w._platform_prep_worker = _DummyWorker("prep")  # type: ignore[assignment]
        w.close()
        self.assertEqual([t for t, _ in waited], ["stop1", "prep"])


if __name__ == "__main__":
    unittest.main()
