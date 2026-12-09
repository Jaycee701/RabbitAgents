"""Wave 4：前端交互/能力暴露 + 启动器 GUI + 文案一致性 回归测试。

钉住这一轮的约定：
1. SSE 心跳必须是**命名事件** `event: ping`，重连要能带 `?after_id=` 续传；
2. 目录外自定义 CLI（`custom-*`）要能进 `list_all()`，`/api/agent-catalog/generic`
   在 id 为空时必须走 `add_custom_generic`（网页端与启动器口径一致）；
3. 前端每一个 `actAttr("xxx")` 都必须在 `buildActions()` 里注册 —— 否则点击
   只会打印 `unknown action`，界面像坏了；
4. 打开对话框时的「新建项目」CTA、零限制开关、手动加任务、补派复核、MCP 启停/
   试调用、质量/流量/裁决/Webhook 面板必须都真实存在；
5. 启动器 UI 线程不做同步 I/O，探测对话框不重复扫目录。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import api, catalog, db

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def _read(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def _js_files() -> list[Path]:
    return sorted(FRONTEND.glob("*.js"))


class TestSseHeartbeatAndResume(unittest.TestCase):
    def test_ping_is_named_event(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        # 注释块 `: ping` 对 EventSource 不是事件，前端永远收不到心跳
        self.assertIn('event: ping\\ndata: {}\\n\\n', src)
        self.assertNotIn('chunk = b": ping', src)

    def test_after_id_fallback(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('query.get("after_id")', src)

    def test_frontend_listens_ping_and_resumes(self):
        boot = _read("app-boot.js")
        self.assertIn('addEventListener("ping"', boot)
        self.assertIn("after_id=", boot)
        self.assertIn("lastEventId", boot)

    def test_polling_guards_hidden_and_drag(self):
        boot = _read("app-boot.js")
        self.assertIn("document.hidden", boot)
        # 三个旧定时器合并成一个 tick
        self.assertLessEqual(boot.count("setInterval(async () =>"), 1)


class _Ctx:
    """最小 api 上下文：只提供 handler 里用到的属性。"""

    def __init__(self, body: dict, peer: str = "127.0.0.1"):
        self.body = body
        self.query: dict = {}
        self.handler = type("H", (), {"client_address": (peer, 1)})()
        self.errors: list[tuple[int, str]] = []

    def error(self, message: str, status: int = 400):
        self.errors.append((status, message))
        return {"error": message}


class TestCustomCliCatalog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.bridges = root / "bridges.json"
        self.bridges.write_text(json.dumps({"platform": "http://127.0.0.1:8000",
                                            "terminals": []}), encoding="utf-8")
        self.providers = root / "generic_providers.json"
        self.providers.write_text(json.dumps({"providers": {}}), encoding="utf-8")
        self.gen = catalog._generic()
        self.patches = [
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(self.gen, "PROVIDERS_PATH", self.providers),
            mock.patch.object(catalog.shutil, "which", return_value=""),
            mock.patch.object(catalog, "_extra_paths", return_value=[]),
            mock.patch.object(catalog, "_npm_bin_dir", return_value=root / "npm"),
            mock.patch.object(catalog, "_env_cli_value", return_value=""),
            mock.patch.dict(os.environ,
                            {k: v for k, v in os.environ.items()
                             if not k.startswith("RABBIT_CLI_")}, clear=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_empty_id_goes_to_add_custom_generic(self):
        ctx = _Ctx({"id": "", "bin": "qwen", "name": "Qwen Code",
                    "args": "run --no-tui", "prompt_via": "argv", "output": "text"})
        out = api.api_agent_catalog_generic(ctx)
        self.assertEqual(ctx.errors, [], ctx.errors)
        self.assertTrue(out.get("created"))
        self.assertEqual(out["terminal"]["provider"], "generic")
        self.assertEqual(out["terminal"]["generic_id"], "custom-qwen")

        data = catalog.list_all()
        custom = [c for c in data["catalog"] if c.get("custom")]
        self.assertEqual([c["id"] for c in custom], ["custom-qwen"])
        self.assertTrue(custom[0]["generic_added"])
        self.assertTrue(custom[0]["can_generic"])
        self.assertFalse(custom[0]["supported"])

    def test_custom_id_also_accepted(self):
        ctx = _Ctx({"id": "custom-aider", "bin": "aider", "name": "Aider"})
        out = api.api_agent_catalog_generic(ctx)
        self.assertEqual(ctx.errors, [])
        self.assertEqual(out["terminal"]["generic_id"], "custom-aider")


class TestFrontendActionRegistry(unittest.TestCase):
    def test_every_act_attr_is_registered(self):
        core = _read("app-core.js")
        body = core.split("function buildActions()", 1)[1].split("function runAction", 1)[0]
        registered = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", body))
        pattern = re.compile(r'actAttr\(\s*"([A-Za-z0-9_]+)"')
        missing: dict[str, set[str]] = {}
        for path in _js_files():
            names = set(pattern.findall(path.read_text(encoding="utf-8")))
            gap = names - registered
            if gap:
                missing[path.name] = gap
        self.assertEqual(missing, {}, f"未注册的动作（点击会 unknown action）：{missing}")


class TestFrontendFeatureHooks(unittest.TestCase):
    def test_no_stale_bat_hints(self):
        targets = list(_js_files()) + [ROOT / "backend" / "catalog.py"] + \
            sorted((ROOT / "tools").glob("*.py"))
        for path in targets:
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("一键开启.bat", text, f"{path.name} 仍有陈旧入口文案")
            self.assertNotIn("一键关闭.bat", text, f"{path.name} 仍有陈旧入口文案")

    def test_core_fixes(self):
        core = _read("app-core.js")
        self.assertIn('act: "newProjectModal"', core)          # 空侧栏 CTA 接对了动作
        self.assertNotIn("function renderQuota", core)          # 只针对不存在节点的死代码
        self.assertNotIn('$("#quotaRing")', core)                # 死节点引用已彻底移除

    def test_settings_hooks(self):
        js = _read("app-settings.js")
        for token in ("set-agent-freedom", "toggleAgentFreedom", "/api/verdicts",
                      "/api/webhook/status", "openVerdictModal"):
            self.assertIn(token, js, f"app-settings.js 缺少 {token}")

    def test_board_and_assets_hooks(self):
        js = _read("app-board.js")
        self.assertIn("addTaskModal", js)
        self.assertIn("submitManualTask", js)
        reports = _read("app-reports.js")
        self.assertIn("verifyBackfill", reports)
        self.assertIn("reloadAssetsModal", reports)
        # 多出来的那层 </div> 已修掉：renderFindings 的模板闭合只剩两层
        self.assertNotIn("      </div>\r\n    </div>`;\r\n  }).join(\"\")}</div>`;", reports)

    def test_mcp_and_analytics_hooks(self):
        ops = _read("app-ops.js")
        for token in ("toggleMcpEnabled", "mcpTestCallModal", "runMcpTestCall"):
            self.assertIn(token, ops)
        analytics = _read("app-analytics.js")
        self.assertIn("/api/metrics/quality", analytics)
        self.assertIn("/api/traffic", analytics)
        self.assertIn("qualityCardHtml", analytics)
        self.assertIn("trafficCardHtml", analytics)

    def test_boot_soft_refresh_guards(self):
        boot = _read("app-boot.js")
        self.assertIn("viewBusyForRefresh", boot)
        self.assertIn("refreshConversationSoft", boot)
        self.assertIn("loadAssetsIntoView(STATE.ASSET_PICK_PID, { soft: true })", boot)


class TestBuildLauncherIntegrity(unittest.TestCase):
    """打包脚本不能只看 icacls 的退出码：Low 外壳里它会「成功」但不生效。"""

    def test_verifies_label_instead_of_trusting_returncode(self):
        src = (ROOT / "tools" / "build_launcher.py").read_text(encoding="utf-8")
        self.assertIn("def _exe_has_low_integrity", src)
        self.assertIn("_LOW_LABEL_MARKERS", src)
        self.assertIn("r.returncode == 0 and not _exe_has_low_integrity(exe)", src)
        # 警告文案要让用户知道下一步做什么（否则只是把假 OK 换成一句看不懂的错）
        self.assertIn("fix_permissions.bat", src)


# ---------------- 启动器 GUI（需要 PyQt5） ----------------
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover - 取决于解释器
    QApplication = None  # type: ignore[assignment]

if QApplication is not None:
    from tools import launcher_gui  # noqa: E402

    _app = QApplication.instance() or QApplication([])


@unittest.skipIf(QApplication is None, "需要 PyQt5（系统 Python）")
class TestLauncherGuiThreading(unittest.TestCase):
    def test_probe_dialog_caches_entries(self):
        """目录扫描只做一次：下拉切换不该重新扫一遍本机。"""
        with mock.patch.object(launcher_gui._ProbeDialog, "_generic_entries",
                               return_value=[{"id": "x", "name": "X", "can_generic": True,
                                              "supported": False}]) as m:
            dlg = launcher_gui._ProbeDialog(probe_fn=lambda b: {})
            try:
                self.assertEqual(m.call_count, 1)
                dlg.combo.setCurrentIndex(dlg.combo.count() - 1)
                self.assertEqual(m.call_count, 1, "_on_pick 又扫了一遍目录")
            finally:
                dlg.close()

    def test_set_badge_has_no_sync_io(self):
        """_set_badge 在 UI 线程被高频调用：不许做 socket / 文件 / 进程探测。"""
        win = launcher_gui.LauncherWindow()
        try:
            with mock.patch.object(launcher_gui, "port_busy",
                                   side_effect=AssertionError("port_busy 不该在 UI 线程")) as pb, \
                 mock.patch.object(launcher_gui.LauncherWindow, "_live_supervisor",
                                   side_effect=AssertionError("_live_supervisor 不该在 UI 线程")) as ls:
                win._port_busy = True
                win._supervisor_live = None
                win._set_badge(True)
                win._set_badge(False)
            self.assertFalse(pb.called)
            self.assertFalse(ls.called)
        finally:
            win.poller.stop()
            win.close()

    def test_poller_signal_arity(self):
        poller = launcher_gui._Poller(data_dir=str(ROOT / "data"))
        try:
            got = []
            poller.sampled.connect(lambda *a: got.append(a))
            poller.sampled.emit(False, False, None, "", {}, {})
            self.assertEqual(len(got), 1)
            self.assertEqual(len(got[0]), 6, "sampled 必须一次带回 6 项（含端口/看护/库目录）")
        finally:
            poller.stop()


if __name__ == "__main__":
    unittest.main()
