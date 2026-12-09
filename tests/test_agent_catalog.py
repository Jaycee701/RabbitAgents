"""Agent 应用目录：本机扫描、幂等接入、精确移除、路由不冲突。

测试全程用临时 bridges.json，绝不碰项目真实配置。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest

from tests import frontend_js
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from backend import api, catalog


class CatalogTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / "bridges.json"
        self.path.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "comment": "保留原有字段",
            "terminals": [{"id": "keep-me", "provider": "claude", "name": "手工终端"}],
        }, ensure_ascii=False), encoding="utf-8")
        self.patch_path = mock.patch.object(catalog, "BRIDGES_PATH", self.path)
        self.patch_path.start()
        self.patch_which = mock.patch.object(catalog.shutil, "which", return_value="")
        self.patch_which.start()
        self.patch_extra = mock.patch.object(catalog, "_extra_paths", return_value=[])
        self.patch_extra.start()
        # 扫描还会看 npm 全局 bin；本机装过 dsh/codex，不隔离就会污染计数。
        # 指到一个空的临时目录，保证「只有 mock 的 PATH」是唯一来源。
        self.patch_npm = mock.patch.object(
            catalog, "_npm_bin_dir", return_value=Path(self.tmp.name) / "npm-empty")
        self.patch_npm.start()
        # `_find_cli` 现在优先读 RABBIT_CLI_*（UI 里配的本地路径）。
        # 本机 .env 若真配过这些键，会把 mock 的 which 短路掉 —— 测试里必须清空，
        # 否则「扫描只认 PATH」这个前提根本不成立。
        env_patch = {k: v for k, v in os.environ.items()
                     if not k.startswith("RABBIT_CLI_")}
        self.patch_env = mock.patch.dict(os.environ, env_patch, clear=True)
        self.patch_env.start()
        # 扫描现在也读项目 .env 里的 RABBIT_CLI_*（双击启动器时 .env 不在 os.environ 里），
        # 本机 .env 配过 claude/codex 路径，不隔离会污染「只认 mock PATH」的前提。
        self.patch_dotenv = mock.patch.object(catalog, "_env_cli_value", return_value="")
        self.patch_dotenv.start()

    def tearDown(self):
        self.patch_dotenv.stop()
        self.patch_env.stop()
        self.patch_npm.stop()
        self.patch_extra.stop()
        self.patch_which.stop()
        self.patch_path.stop()
        self.tmp.cleanup()

    def _cfg(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class TestCatalogData(CatalogTestBase):
    def test_supported_providers_match_bridge(self):
        items = catalog.catalog()
        supported = [x for x in items if x["provider"]]
        self.assertTrue(supported)
        for item in supported:
            self.assertIn(item["provider"], catalog.SUPPORTED_PROVIDERS)
        self.assertEqual(len(catalog.SUPPORTED_PROVIDERS), 6)

    def test_unsupported_items_have_reason(self):
        data = catalog.list_all()
        for item in data["catalog"]:
            if item["supported"]:
                continue
            self.assertTrue(item["official"])
            if item.get("can_generic"):
                # 能走通用通道的项不算"接不了"，reason 留空（前端给通用提示）
                self.assertEqual(item["reason"], "")
            else:
                # 连通用通道都走不了，必须给出能看懂的原因
                self.assertTrue(item["reason"])
                self.assertFalse(item.get("can_generic", True))

    def test_no_hard_blocked_items_left(self):
        """Claude Desktop 占位卡已移除；目录里不再有「点进来只能看到接不了」的项。"""
        data = catalog.list_all()
        blocked = [x["id"] for x in data["catalog"] if not x["supported"] and not x["can_generic"]]
        self.assertEqual(blocked, [])
        self.assertNotIn("claude-desktop", {x["id"] for x in data["catalog"]})

    def test_scan_marks_installed_and_added(self):
        # _find_cli 会校验候选路径真实存在（which 的返回值也不例外），
        # 所以这里造一个真实文件，不能只 mock 一个字符串。
        fake = Path(self.tmp.name) / "bin" / "claude.cmd"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("@echo off\n", encoding="utf-8")
        with mock.patch.object(catalog.shutil, "which",
                               side_effect=lambda n: str(fake) if n == "claude" else ""):
            data = catalog.list_all()
        claude = next(x for x in data["catalog"] if x["id"] == "claude-code")
        self.assertTrue(claude["installed"])
        self.assertEqual(claude["path"], str(fake))
        self.assertFalse(claude["added"])
        self.assertEqual(data["installed_count"], 1)


class TestAddRemove(CatalogTestBase):
    def test_add_writes_terminal_and_keeps_other_fields(self):
        out = catalog.add("codex-cli")
        self.assertTrue(out["created"])
        self.assertEqual(out["terminal"]["id"], "catalog-codex-cli")
        self.assertIn("--only catalog-codex-cli", out["command"])
        cfg = self._cfg()
        self.assertEqual(cfg["platform"], "http://127.0.0.1:8000")
        self.assertEqual(cfg["comment"], "保留原有字段")
        ids = [t["id"] for t in cfg["terminals"]]
        self.assertIn("keep-me", ids)
        self.assertIn("catalog-codex-cli", ids)

    def test_add_is_idempotent(self):
        catalog.add("codex-cli")
        again = catalog.add("codex-cli")
        self.assertFalse(again["created"])
        self.assertEqual(len(self._cfg()["terminals"]), 2)

    def test_add_rejects_unsupported(self):
        with self.assertRaises(ValueError):
            catalog.add("opencode")
        self.assertEqual(len(self._cfg()["terminals"]), 1)

    def test_add_rejects_unknown_id(self):
        with self.assertRaises(ValueError):
            catalog.add("nope")

    def test_remove_only_removes_its_own_terminal(self):
        catalog.add("codex-cli")
        out = catalog.remove("codex-cli")
        self.assertTrue(out["removed"])
        ids = [t["id"] for t in self._cfg()["terminals"]]
        self.assertEqual(ids, ["keep-me"])

    def test_remove_missing_is_safe(self):
        out = catalog.remove("codex-cli")
        self.assertFalse(out["removed"])
        self.assertEqual(len(self._cfg()["terminals"]), 1)

    def test_bad_json_is_reported(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            catalog.add("codex-cli")


class TestDuplicateGuard(CatalogTestBase):
    """同 provider 已有手工终端时，点「接入项目」不该静默多起一条桥。"""

    def test_add_needs_confirm_when_same_provider_exists(self):
        out = catalog.add("claude-code")
        self.assertTrue(out.get("needs_confirm"))
        self.assertIn("keep-me", out["duplicates"])
        self.assertEqual(len(self._cfg()["terminals"]), 1, "默认必须不写配置")

    def test_force_add_writes_and_reports_duplicates(self):
        out = catalog.add("claude-code", force=True)
        self.assertTrue(out["created"])
        self.assertEqual(out["duplicates"], ["keep-me"])
        self.assertEqual(len(self._cfg()["terminals"]), 2)

    def test_list_all_exposes_duplicates_and_linked_terminal(self):
        data = catalog.list_all()
        item = next(x for x in data["catalog"] if x["id"] == "claude-code")
        self.assertEqual(item["same_provider_terminals"], ["keep-me"])
        self.assertIsNone(item["linked_terminal"])


class TestRestartBridges(CatalogTestBase):
    """重启桥只跑固定脚本、固定参数，且不能误杀平台 / 打断在飞任务。"""

    def _patches(self, active=0):
        root = Path(self.tmp.name)
        return [
            mock.patch.object(catalog, "ROOT", root),
            mock.patch.object(catalog, "PID_FILE", root / "bridges.pid"),
            mock.patch.object(catalog, "_active_task_count", return_value=active),
            mock.patch.object(catalog.subprocess, "run", return_value=mock.Mock(returncode=0)),
            mock.patch.object(catalog.subprocess, "Popen", return_value=mock.Mock(pid=4321)),
            mock.patch.object(catalog.db, "audit"),
        ]

    def test_refuses_when_tasks_running(self):
        with ExitStack() as st:
            ps = [st.enter_context(p) for p in self._patches(active=3)]
            out = catalog.restart_bridges()
            self.assertTrue(out["needs_confirm"])
            self.assertEqual(out["active_tasks"], 3)
            ps[4].assert_not_called()

    def test_force_runs_fixed_argv_without_shell(self):
        with ExitStack() as st:
            ps = [st.enter_context(p) for p in self._patches(active=3)]
            out = catalog.restart_bridges(force=True)
            self.assertTrue(out["started"])
            self.assertEqual(out["pid"], 4321)
            run, popen = ps[3], ps[4]
            stop_argv = run.call_args.args[0]
            self.assertEqual(stop_argv[1], str(catalog.STOP_SCRIPT))
            self.assertIn("--bridges", stop_argv)
            self.assertNotIn("--platform", stop_argv, "绝不能连带停掉平台")
            self.assertFalse(run.call_args.kwargs.get("shell", False))
            start_argv = popen.call_args.args[0]
            self.assertEqual(start_argv[1], str(catalog.START_SCRIPT))
            self.assertIn("--headless", start_argv)
            self.assertIn("--no-autostart", start_argv, "headless 下不能等交互输入")
            self.assertTrue(popen.call_args.kwargs.get("close_fds"))
            # 用户输入（终端 id / 目录 id）一个字都不能进命令行
            joined = " ".join(stop_argv + start_argv)
            self.assertNotIn("keep-me", joined)
            self.assertNotIn("claude-code", joined)

    def test_no_terminals_is_a_noop(self):
        self.path.write_text(json.dumps({"platform": "http://127.0.0.1:8000", "terminals": []}),
                             encoding="utf-8")
        with ExitStack() as st:
            ps = [st.enter_context(p) for p in self._patches()]
            out = catalog.restart_bridges(force=True)
            self.assertFalse(out["started"])
            ps[4].assert_not_called()


class _FakeCtx:
    def __init__(self, body):
        self.body = body

    def error(self, message, status=400):
        return {"error": message, "status": status}


class TestCatalogHandlers(unittest.TestCase):
    """路由层不能把 force 吞掉 —— 否则前端确认了也还是被拦在 needs_confirm。"""

    def test_add_handler_passes_force_and_id(self):
        with mock.patch.object(catalog, "add", return_value={"created": True}) as m:
            out = api.api_agent_catalog_add(_FakeCtx({"id": "claude-code", "force": 1}))
        self.assertEqual(out, {"created": True})
        m.assert_called_once_with("claude-code", force=True)

    def test_restart_handler_passes_force(self):
        with mock.patch.object(catalog, "restart_bridges", return_value={"started": True}) as m:
            out = api.api_agent_catalog_restart(_FakeCtx({"force": True}))
        self.assertEqual(out, {"started": True})
        m.assert_called_once_with(force=True)

    def test_restart_handler_defaults_to_safe_path(self):
        with mock.patch.object(catalog, "restart_bridges", return_value={"needs_confirm": True}) as m:
            api.api_agent_catalog_restart(_FakeCtx({}))
        m.assert_called_once_with(force=False)


class TestAgentPoolUi(unittest.TestCase):
    """前端接线护栏：新按钮、修正过的文案、健康检查真的读结果。"""

    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parent.parent
        cls.js = frontend_js()
        cls.css = (root / "frontend" / "style.css").read_text(encoding="utf-8")

    def test_restart_button_wired(self):
        self.assertIn('actAttr("catalogRestart")', self.js)
        self.assertIn("catalogRestart,", self.js, "必须注册进 ACTIONS 表")
        self.assertIn('"/api/agent-catalog/restart"', self.js)

    def test_purge_offline_cards_wired(self):
        self.assertIn('actAttr("purgeOfflineAgents")', self.js)
        self.assertIn("purgeOfflineAgents,", self.js)
        self.assertIn("async function purgeOfflineAgents", self.js)
        self.assertIn('{ method: "DELETE" }', self.js)

    def test_stale_weight_hint_removed(self):
        # 平台不再按能力标签匹配，权重只用于推模式兜底排序：
        # 前端不该再声称权重「固定」，也不该回到「可在设置中调整上限」的旧文案。
        self.assertNotIn("可在设置中调整上限", self.js)
        self.assertNotIn("（固定）", self.js)
        self.assertIn("平台不按标签匹配", self.js)

    def test_edit_agent_wired(self):
        self.assertIn('data-agent-act="edit"', self.js)
        self.assertIn("editAgentModal", self.js)
        self.assertIn("async function updateAgent", self.js)

    def test_health_all_reads_results(self):
        self.assertIn("r.results", self.js)
        self.assertNotIn('toast("全部健康检查完成")', self.js)

    def test_catalog_filter_collapse_and_duplicate_tag(self):
        self.assertIn('id="catalogFilter"', self.js)
        self.assertIn("function catalogToggle()", self.js)
        self.assertIn("function catalogOpen()", self.js)
        self.assertIn("已有同类", self.js)
        self.assertIn(".cat-filter", self.css)

    def test_catalog_defaults_collapsed_and_toggle_is_prominent(self):
        self.assertIn("collapsed: true", self.js, "目录默认应收起，别占满首屏")
        self.assertIn("CATALOG_STATE.collapsed = false", self.js, "顶部按钮仍要能展开")
        self.assertIn('class="btn small cat-toggle"', self.js)
        self.assertIn("aria-expanded=", self.js)
        self.assertIn("▸ 展开", self.js)
        self.assertIn("▾ 收起", self.js)
        self.assertIn(".btn.cat-toggle", self.css)
        self.assertIn("font-weight: 700", self.css)

    def test_generic_form_prefills_saved_config(self):
        self.assertIn("it.generic_config || {}", self.js)
        self.assertIn("it.linked_terminal || {}", self.js)
        self.assertIn('cg-conc-${id}', self.js)

    def test_copy_install_command_wired(self):
        self.assertIn('actAttr("catalogCopyInstall", [it.id, i])', self.js)
        self.assertIn("catalogCopyInstall,", self.js, "必须注册进 ACTIONS 表")
        self.assertIn("async function catalogCopyInstall", self.js)
        self.assertIn("navigator.clipboard.writeText(row.cmd)", self.js)
        # 命令从服务端目录数据取，不从 DOM 属性里拿整条字符串
        self.assertIn("CATALOG_STATE.data.catalog", self.js)
        self.assertIn("cat-install-cmd", self.js)
        self.assertIn(".cat-install {", self.css)

    def test_open_official_link_replaced(self):
        self.assertNotIn("打开官网", self.js)
        self.assertIn("官方文档 ↗", self.js)
        self.assertIn("官方下载 ↗", self.js)
        self.assertIn("平台只写剪贴板，绝不下载或执行", self.js)

    def test_catalog_action_row_pinned_to_bottom(self):
        """命令条数不同也不能把「接入项目」顶到不同高度。"""
        block = self.css.split(".cat-actions {", 1)[1].split("}", 1)[0]
        self.assertIn("margin-top: auto", block, "操作区必须贴底，同一行按钮才对齐")
        self.assertIn("border-top", block)
        self.assertIn(".cat-card:has(.cat-form:not([hidden])) .cat-actions", self.css)
        self.assertIn("min-height: 3.2em", self.css, "描述区固定两行高度")
        self.assertIn('class="cat-actions"', self.js)


class TestInstallCommands(CatalogTestBase):
    """安装命令的数据护栏：这些字符串会被用户粘进终端执行，宁缺毋滥。"""

    def test_no_github_search_pages_left(self):
        for item in catalog.catalog():
            self.assertNotIn("github.com/search", str(item["official"]), item["id"])
            self.assertTrue(str(item["official"]).startswith("https://"), item["id"])

    def test_every_item_has_official_and_install_list(self):
        items = catalog.catalog()
        # 12 项内置协议 + OpenCode/OpenClaw/Hermes/Grok/MiniMax/Antigravity/qwen/aider
        self.assertEqual(len(items), 14)
        for item in items:
            self.assertTrue(item["official"], item["id"])
            self.assertIsInstance(item.get("install"), list, item["id"])
            for row in item["install"]:
                self.assertIsInstance(row, dict, item["id"])
                self.assertTrue(row.get("label"), item["id"])
                self.assertTrue(row.get("cmd"), item["id"])
                self.assertIsInstance(row["cmd"], str, item["id"])

    def test_commands_are_single_line_and_urls_are_https(self):
        for item in catalog.catalog():
            for row in item["install"]:
                cmd = row["cmd"]
                for bad in ("rm -rf", "sudo ", "&&", ";", "\n", "`", "$("):
                    self.assertNotIn(bad, cmd, f"{item['id']} 的命令含可疑片段 {bad!r}")
                for url in re.findall(r"https?://\S+", cmd):
                    self.assertTrue(url.startswith("https://"), (item["id"], url))

    def test_known_official_commands_verbatim(self):
        by_id = {x["id"]: x for x in catalog.catalog()}

        def cmds(key):
            return [r["cmd"] for r in by_id[key]["install"]]

        self.assertIn("irm https://claude.ai/install.ps1 | iex", cmds("claude-code"))
        self.assertIn("winget install Anthropic.ClaudeCode", cmds("claude-code"))
        self.assertIn("npm install -g @deepseek-ai/dsh", cmds("deepseek-harness"))
        self.assertIn("npm install -g @openai/codex", cmds("codex-cli"))
        self.assertIn("npm install -g @google/gemini-cli", cmds("gemini-cli"))
        self.assertTrue(any("@earendil-works/pi-coding-agent" in c for c in cmds("pi-agent")))
        self.assertIn("npm install -g @tencent-ai/codebuddy-code", cmds("workbuddy-cli"))
        self.assertIn("npm install -g @opencode/cli", cmds("opencode"))
        self.assertIn("npm i -g openclaw", cmds("openclaw"))
        self.assertIn("irm https://x.ai/cli/install.ps1 | iex", cmds("grok-build"))
        self.assertIn("npm install -g @minimax-ai/code", cmds("minimax-code"))
        self.assertIn("irm https://antigravity.google/cli/install.ps1 | iex",
                      cmds("antigravity"))
        self.assertIn("npm install -g @qwen-code/qwen-code@latest", cmds("qwen-code"))
        self.assertIn("python -m pip install aider-install", cmds("aider"))

    def test_gui_card_removed_and_antigravity_stays_honest(self):
        by_id = {x["id"]: x for x in catalog.catalog()}
        self.assertNotIn("claude-desktop", by_id)
        # 删掉唯一的空列表项后，目录里每一项都该有可复制的已核实命令
        for key, item in by_id.items():
            self.assertTrue(item["install"], f"{key} 不该出现空的安装命令列表")
        # 能无头接任务的是独立的 agy CLI，不是 IDE 的 Antigravity.exe；
        # 探测命令若写成 antigravity，装了 CLI 也会显示「未安装」。
        self.assertEqual(by_id["antigravity"]["cli"], "agy")
        self.assertEqual(by_id["antigravity"]["generic_bin"], "agy")
        self.assertEqual(by_id["antigravity"]["official"],
                         "https://antigravity.google/docs/cli/headless")
        a = by_id["antigravity"]["install"]
        self.assertTrue(any("/cli/install.ps1" in row["cmd"] for row in a),
                        "Windows 官方安装命令必须能一键复制")
        self.assertTrue(any("/cli/install.sh" in row["cmd"] for row in a))

    def test_list_all_exposes_install_to_frontend(self):
        data = catalog.list_all()
        src = {x["id"]: x for x in catalog.catalog()}
        for item in data["catalog"]:
            self.assertEqual(item["install"], src[item["id"]]["install"], item["id"])


class TestRoutes(unittest.TestCase):
    def test_catalog_routes_registered(self):
        paths = {(m, p.pattern) for m, p, _ in api.ROUTES}
        self.assertTrue(any("/api/agent-catalog" in p for _, p in paths))
        get = [p.pattern for m, p, _ in api.ROUTES if m == "GET"]
        self.assertIn(r"^/api/agent-catalog$", get)
        post = [p.pattern for m, p, _ in api.ROUTES if m == "POST"]
        self.assertIn(r"^/api/agent-catalog/restart$", post)

    def test_catalog_path_does_not_collide_with_agent_id_route(self):
        """通用 /api/agents/{id} 不能把 /api/agent-catalog 当成 id 吃掉。"""
        generic = [p.pattern for m, p, _ in api.ROUTES
                   if m == "GET" and "/api/agents/" in p.pattern]
        for pattern in generic:
            self.assertIsNone(__import__("re").match(pattern, "/api/agent-catalog"),
                               f"{pattern} 会误匹配 catalog 路径")


if __name__ == "__main__":
    unittest.main()
