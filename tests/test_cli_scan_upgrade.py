"""本机 Agent 扫描增强：别名、.env 路径、包管理器目录、空壳 .cmd、目录外 CLI 接入。

全程用临时目录与 mock，不读本机真实 PATH / .env / bridges.json。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import catalog


def _entry(eid: str) -> dict:
    return next(e for e in catalog.catalog() if e["id"] == eid)


def _home_env(d: Path) -> dict:
    """把 expanduser("~") 指到临时目录：Windows 看 USERPROFILE，类 Unix 看 HOME。"""
    return {"USERPROFILE": str(d), "HOME": str(d)}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("RABBIT_CLI_")}
        self.patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(catalog.shutil, "which", return_value=None),
            mock.patch.object(catalog, "_npm_bin_dir", return_value=self.dir / "npm-empty"),
            mock.patch.object(catalog, "_package_manager_dirs", return_value=[]),
            mock.patch.object(catalog, "_env_cli_value", return_value=""),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _file(self, rel: str, text: str = "@echo off\n") -> Path:
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p


class TestAliases(_Base):
    def test_minimax_found_by_official_mcode_name(self):
        hit = self._file("bin/mcode.cmd")
        with mock.patch.object(catalog.shutil, "which",
                               side_effect=lambda n: str(hit) if n == "mcode" else None):
            self.assertEqual(catalog._find_cli(_entry("minimax-code")), str(hit))

    def test_grok_found_by_grok_build_name(self):
        hit = self._file("bin/grok-build.exe")
        with mock.patch.object(catalog.shutil, "which",
                               side_effect=lambda n: str(hit) if n == "grok-build" else None):
            self.assertEqual(catalog._find_cli(_entry("grok-build")), str(hit))

    def test_new_catalog_entries_are_generic(self):
        for eid in ("qwen-code", "aider"):
            e = _entry(eid)
            self.assertTrue(e.get("can_generic"))
            self.assertTrue(e.get("official", "").startswith("https://"))


class TestEnvAndPackageDirs(_Base):
    def test_dotenv_configured_path_is_used(self):
        hit = self._file("custom/claude.exe", "MZ")
        with mock.patch.object(catalog, "_env_cli_value",
                               side_effect=lambda p: str(hit) if p == "claude" else ""):
            self.assertEqual(catalog._find_cli(_entry("claude-code")), str(hit))

    def test_env_cli_value_reads_dotenv_when_not_in_environ(self):
        self.patches[-1].stop()  # 用真实实现
        try:
            from backend import api_config
            with mock.patch.object(api_config, "read_env",
                                   return_value={"RABBIT_CLI_CODEX": r"D:\x\codex.cmd"}):
                self.assertEqual(catalog._env_cli_value("codex"), r"D:\x\codex.cmd")
        finally:
            self.patches[-1].start()

    def test_package_manager_dir_found_without_path_refresh(self):
        hit = self._file("winget-links/qwen.exe", "MZ")
        with mock.patch.object(catalog, "_package_manager_dirs", return_value=[hit.parent]):
            self.assertEqual(catalog._find_cli(_entry("qwen-code")), str(hit))


class TestBrokenShim(_Base):
    def test_shim_with_missing_entry_is_not_usable(self):
        shim = self._file("npm/codex.cmd",
                          '@ECHO off\r\n"%_prog%" "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')
        self.assertFalse(catalog.cli_usable(shim))

    def test_shim_with_existing_entry_is_usable(self):
        shim = self._file("npm/codex.cmd",
                          '@ECHO off\r\n"%_prog%" "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')
        self._file("npm/node_modules/@openai/codex/bin/codex.js", "// js")
        self.assertTrue(catalog.cli_usable(shim))

    def test_node_exe_reference_is_ignored(self):
        shim = self._file("npm/x.cmd",
                          'IF EXIST "%dp0%\\node.exe" ( SET "_prog=%dp0%\\node.exe" )\r\n')
        self.assertTrue(catalog.cli_usable(shim))

    def test_broken_shim_skipped_for_next_candidate(self):
        broken = self._file("npm-empty/codex.cmd",
                            '"%dp0%\\node_modules\\gone\\cli.js" %*\r\n')
        good = self._file("other/codex.exe", "MZ")
        with mock.patch.object(catalog.shutil, "which",
                               side_effect=lambda n: str(broken) if n == "codex" else None), \
                mock.patch.object(catalog, "_package_manager_dirs", return_value=[good.parent]):
            self.assertEqual(catalog._find_cli(_entry("codex-cli")), str(good))


class TestCustomGeneric(_Base):
    def setUp(self):
        super().setUp()
        self.bridges = self.dir / "bridges.json"
        self.providers = self.dir / "generic_providers.json"
        self.patches2 = [
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(catalog._generic(), "PROVIDERS_PATH", self.providers),
        ]
        for p in self.patches2:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches2):
            p.stop()
        super().tearDown()

    def test_add_custom_generic_writes_config_and_terminal(self):
        r = catalog.add_custom_generic(r"C:\tools\cursor-agent.exe",
                                       {"args": "-p --output text", "prompt_via": "argv"})
        self.assertTrue(r["created"])
        term = r["terminal"]
        self.assertEqual(term["provider"], "generic")
        self.assertEqual(term["generic_id"], "custom-cursor-agent")
        self.assertEqual(term["id"], "catalog-custom-cursor-agent")
        saved = json.loads(self.providers.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["custom-cursor-agent"]["args"],
                         ["-p", "--output", "text"])
        again = catalog.add_custom_generic(r"C:\tools\cursor-agent.exe", {})
        self.assertFalse(again["created"])
        cfg = json.loads(self.bridges.read_text(encoding="utf-8"))
        self.assertEqual(len(cfg["terminals"]), 1)

    def test_add_custom_generic_requires_bin(self):
        with self.assertRaises(ValueError):
            catalog.add_custom_generic("", {})


class TestInstallDirs(_Base):
    """各 CLI 独立的无头安装目录：这些位置不写 PATH，只能按约定路径去找。"""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, _home_env(self.dir), clear=False)
        p.start()
        self.patches.append(p)

    def test_opencode_found_in_its_own_bin_dir(self):
        hit = self._file(".opencode/bin/opencode.exe", "MZ")
        self.assertEqual(catalog._find_cli(_entry("opencode")), str(hit))

    def test_grok_found_in_extra_dir(self):
        hit = self._file(".grok/bin/grok.cmd", "@echo off\r\n")
        self.assertEqual(catalog._find_cli(_entry("grok-build")), str(hit))


class TestPackageManagerDirs(unittest.TestCase):
    """包管理器全局 bin 目录：这些位置通常不在 PATH 上。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bun_and_volta_custom_roots_are_honored(self):
        bun = self.dir / "bun-root"
        volta = self.dir / "volta-root"
        with mock.patch.dict(os.environ,
                             {"BUN_INSTALL": str(bun), "VOLTA_HOME": str(volta),
                              **_home_env(self.dir)},
                             clear=True):
            dirs = [str(d).lower() for d in catalog._package_manager_dirs()]
        self.assertIn(str(bun / "bin").lower(), dirs)
        self.assertIn(str(volta / "bin").lower(), dirs)

    def test_default_roots_and_dedup(self):
        with mock.patch.dict(os.environ, _home_env(self.dir), clear=True):
            dirs = [str(d).lower() for d in catalog._package_manager_dirs()]
        self.assertIn(str(self.dir / ".bun" / "bin").lower(), dirs)
        self.assertIn(str(self.dir / ".volta" / "bin").lower(), dirs)
        self.assertIn(str(self.dir / ".local" / "bin").lower(), dirs)
        self.assertEqual(len(dirs), len(set(dirs)), dirs)


class TestShimVariants(_Base):
    """pnpm 写 %basedir%、带空格的引号路径 —— 只看 %~dp0 会把空壳判成可用。"""

    def test_broken_pnpm_basedir_shim_is_not_usable(self):
        shim = self._file("pnpm/codex.cmd",
                          '@ECHO off\r\n"%~dp0\\node.exe" "%basedir%\\node_modules\\pkg\\cli.js" %*\r\n')
        self.assertFalse(catalog.cli_usable(shim))

    def test_valid_pnpm_basedir_shim_is_usable(self):
        shim = self._file("pnpm/codex.cmd",
                          '@ECHO off\r\n"%~dp0\\node.exe" "%basedir%\\node_modules\\pkg\\cli.js" %*\r\n')
        self._file("pnpm/node_modules/pkg/cli.js", "// js")
        self.assertTrue(catalog.cli_usable(shim))

    def test_quoted_path_with_space_is_resolved(self):
        shim = self._file("npm/spaced.cmd",
                          '@ECHO off\r\n"%~dp0\\my dir\\cli.js" %*\r\n')
        self.assertFalse(catalog.cli_usable(shim))
        self._file("npm/my dir/cli.js", "// js")
        self.assertTrue(catalog.cli_usable(shim))


class TestResolveBinFallback(_Base):
    """generic_provider.resolve_bin 与网页端同一口径：空壳跳过、非 PATH 目录兜底。"""

    def test_skips_broken_shim_and_finds_package_manager_copy(self):
        from tools import generic_provider
        broken = self._file("npm/codex.cmd",
                            '"%dp0%\\node_modules\\gone\\cli.js" %*\r\n')
        good = self._file("pm/codex.exe", "MZ")
        with mock.patch.object(generic_provider.shutil, "which",
                               return_value=str(broken)), \
                mock.patch.object(catalog, "_package_manager_dirs",
                                  return_value=[good.parent]):
            self.assertEqual(generic_provider.resolve_bin({"bin": "codex"}), str(good))

    def test_absolute_broken_shim_is_rejected(self):
        from tools import generic_provider
        broken = self._file("npm/x.cmd", '"%dp0%\\missing\\cli.js" %*\r\n')
        self.assertEqual(generic_provider.resolve_bin({"bin": str(broken)}), "")


class TestProbeResolution(_Base):
    """探测阶段就要把「非 PATH 目录 / 空壳」处理掉，别让用户点进死胡同。"""

    def _fake_cli(self, rel: str, name: str) -> Path:
        script = self.dir / f"{name}.py"
        script.write_text("import sys\n"
                          "if '--help' in sys.argv:\n"
                          "    print('Usage: %s [opts] <prompt>')\n"
                          "else:\n"
                          "    print('就绪')\n" % name, encoding="utf-8")
        cmd = self.dir / rel
        cmd.parent.mkdir(parents=True, exist_ok=True)
        cmd.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
        return cmd

    def test_bare_name_resolved_from_non_path_dir(self):
        from tools import generic_provider, probe_protocol
        cli = self._fake_cli("pm/qwen.cmd", "qwen")
        with mock.patch.object(probe_protocol, "which", return_value=None), \
                mock.patch.object(generic_provider.shutil, "which", return_value=None), \
                mock.patch.object(catalog, "_package_manager_dirs",
                                  return_value=[cli.parent]):
            r = probe_protocol.probe("qwen", timeout=20)
        self.assertTrue(r["resolved"], r)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["config"]["bin"], str(cli),
                         "非 PATH 目录命中的命令名要落成完整路径，否则保存后又找不到")

    def test_broken_shim_reports_clear_warning(self):
        from tools import probe_protocol
        broken = self._file("npm/dead.cmd", '"%dp0%\\gone\\cli.js" %*\r\n')
        r = probe_protocol.probe(str(broken), timeout=5)
        self.assertFalse(r["resolved"])
        self.assertIn("空壳", r["warning"])


class TestCustomGenericLifecycle(_Base):
    def setUp(self):
        super().setUp()
        self.bridges = self.dir / "bridges.json"
        self.providers = self.dir / "generic_providers.json"
        self.patches2 = [
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(catalog._generic(), "PROVIDERS_PATH", self.providers),
        ]
        for p in self.patches2:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches2):
            p.stop()
        super().tearDown()

    def test_update_keeps_unsubmitted_fields(self):
        catalog.add_custom_generic(r"C:\tools\cursor-agent.exe", {
            "cwd": "C:/work", "env": {"K": "V"}, "notes": "keep me"})
        r = catalog.add_custom_generic(r"C:\tools\cursor-agent.exe",
                                       {"args": "-p", "prompt_via": "argv"})
        self.assertFalse(r["created"])
        self.assertEqual(r["config"]["cwd"], "C:/work")
        self.assertEqual(r["config"]["env"], {"K": "V"})
        self.assertEqual(r["config"]["notes"], "keep me")

    def test_remove_custom_cleans_both_files(self):
        catalog.add_custom_generic(r"C:\tools\cursor-agent.exe", {"args": "-p"})
        out = catalog.remove("custom-cursor-agent")
        self.assertTrue(out["removed"], out)
        self.assertTrue(out["generic_removed"], out)
        cfg = json.loads(self.bridges.read_text(encoding="utf-8"))
        self.assertEqual(cfg["terminals"], [])
        saved = json.loads(self.providers.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"], {})

    def test_remove_unknown_non_custom_still_raises(self):
        with self.assertRaises(ValueError):
            catalog.remove("no-such-agent")


if __name__ == "__main__":
    unittest.main()
