"""本机 Agent 自动发现 + 桥真实在线判定（2026-12-03）。

钉死三件事：
1. 只发现本机真实存在的 CLI，没装的不进 bridges.json；
2. 同 provider 多个终端重建后只留一条（治「两个 DeepSeek Harness 抢队列」）；
3. 面板在线按 Worker 心跳算，进程活着但没注册 / 心跳丢失都不算在线
   （治「预检报 dsh/pi 找不到，面板却报 6/6 在线」的假象）。

全程 mock 探测与 HTTP，不碰真实 bridges.json / .env，不拉起任何子进程。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import api_config, catalog, discovery
from tools import start_bridges as sb


def _fake_file(tmp: Path, name: str = "cli") -> str:
    p = tmp / name
    p.write_text("@echo off\n", encoding="utf-8")
    return str(p)


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.bridges = self.root / "bridges.json"
        self.env = self.root / ".env"
        # snapshot/restore 走的是 catalog.BRIDGES_PATH，必须一起 patch，
        # 否则测试会读写项目真实的 bridges.json（踩过一次，别再踩）
        self.patches = [
            mock.patch.object(discovery, "BRIDGES_PATH", self.bridges),
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(api_config, "ENV_PATH", self.env),
            mock.patch.object(discovery.api_config, "ENV_PATH", self.env),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _cfg(self):
        return json.loads(self.bridges.read_text(encoding="utf-8"))

    def _discover(self, fake_paths: dict[str, str]):
        """只让 fake_paths 里列出的 provider 被发现，其余一律找不到。"""
        real_candidates = discovery._candidate_paths

        def fake_candidates(provider, cli):
            if provider in fake_paths:
                return [Path(fake_paths[provider])]
            return []

        with mock.patch.object(discovery, "_candidate_paths", side_effect=fake_candidates):
            return discovery.rebuild_bridges(apply=True)

    def test_only_installed_providers_are_written(self):
        result = self._discover({"claude": _fake_file(self.root, "claude.CMD"),
                                 "codex": _fake_file(self.root, "codex.CMD")})
        providers = [t["provider"] for t in self._cfg()["terminals"]]
        self.assertEqual(sorted(providers), ["claude", "codex"])
        self.assertNotIn("pi", providers)
        self.assertNotIn("dsh", providers)
        self.assertEqual(len(result["detected"]), 2)
        self.assertEqual(len(result["skipped"]), 4)

    def test_duplicate_same_provider_collapsed_to_one(self):
        # 原 bridges.json 里有两个 DeepSeek Harness（对方截图里的情况）
        self.bridges.write_text(json.dumps({
            "platform": "http://127.0.0.1:8000",
            "terminals": [
                {"id": "dsh-exe", "provider": "dsh", "name": "DeepSeek Harness",
                 "concurrency": 4},
                {"id": "dsh-extra", "provider": "dsh", "name": "DeepSeek Harness",
                 "concurrency": 2},
                {"id": "cc-review", "provider": "claude", "name": "Claude Review"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        result = self._discover({"dsh": _fake_file(self.root, "dsh.CMD"),
                                 "claude": _fake_file(self.root, "claude.CMD")})
        terms = self._cfg()["terminals"]
        dsh = [t for t in terms if t["provider"] == "dsh"]
        self.assertEqual(len(dsh), 1, "同 provider 只能留一条，否则两个 Worker 抢队列")
        self.assertEqual(result["removed_duplicates"], 1)

    def test_user_settings_preserved_on_rebuild(self):
        self.bridges.write_text(json.dumps({
            "terminals": [{"id": "agent-my-pi", "provider": "pi", "name": "pi Agent",
                           "concurrency": 7, "accept": "read", "strengths": "只读取证"}],
        }, ensure_ascii=False), encoding="utf-8")
        self._discover({"pi": _fake_file(self.root, "pi.CMD")})
        term = self._cfg()["terminals"][0]
        self.assertEqual(term["concurrency"], 7, "用户在 Agent 池改过的并发不能被重置")
        self.assertEqual(term["accept"], "read")
        self.assertEqual(term["strengths"], "只读取证")
        self.assertEqual(term["id"], "agent-my-pi", "保留原终端 id，避免 Worker 重复注册")

    def test_found_path_written_to_bridges_and_env(self):
        fake = _fake_file(self.root, "pi.CMD")
        self._discover({"pi": fake})
        term = self._cfg()["terminals"][0]
        self.assertEqual(term["pi_bin"], fake)
        self.assertIn(f"RABBIT_CLI_PI={fake}", self.env.read_text(encoding="utf-8"))

    def test_dry_run_does_not_write(self):
        with mock.patch.object(discovery, "_candidate_paths",
                               side_effect=lambda p, c: [Path(_fake_file(self.root, c))]
                               if p == "codex" else []):
            result = discovery.rebuild_bridges(apply=False)
        self.assertFalse(result["applied"])
        self.assertFalse(self.bridges.exists())

    def test_workbuddy_path_uses_cb_bin_field(self):
        """codebuddy 的桥参数是 --cb-bin，字段名必须是 cb_bin。

        写成 codebuddy_bin 的话预检看得到路径、桥却拿不到，只能靠写死的
        E:\\软件\\WorkBuddy 兜底 —— 换台机器就是「找不到 codebuddy CLI」。
        """
        fake = _fake_file(self.root, "codebuddy")
        self._discover({"codebuddy": fake})
        term = self._cfg()["terminals"][0]
        self.assertEqual(term["cb_bin"], fake)
        self.assertNotIn("codebuddy_bin", term)


class TestEnsureTerminals(unittest.TestCase):
    """启动器「启动选中桥」前只补缺、不删已有终端。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.bridges = self.root / "bridges.json"
        self.env = self.root / ".env"
        self.patches = [
            mock.patch.object(discovery, "BRIDGES_PATH", self.bridges),
            mock.patch.object(catalog, "BRIDGES_PATH", self.bridges),
            mock.patch.object(api_config, "ENV_PATH", self.env),
            mock.patch.object(discovery.api_config, "ENV_PATH", self.env),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _ensure(self, providers, found: dict[str, str]):
        def fake_candidates(provider, cli):
            return [Path(found[provider])] if provider in found else []

        with mock.patch.object(discovery, "_candidate_paths", side_effect=fake_candidates):
            return discovery.ensure_terminals(providers)

    def test_adds_missing_and_keeps_existing(self):
        self.bridges.write_text(json.dumps({
            "terminals": [{"id": "my-codex", "provider": "codex",
                           "name": "Codex CLI", "concurrency": 9}],
        }, ensure_ascii=False), encoding="utf-8")
        fake_dsh = _fake_file(self.root, "dsh.CMD")
        fake_claude = _fake_file(self.root, "claude.CMD")
        result = self._ensure(["dsh", "claude", "codex"],
                              {"dsh": fake_dsh, "claude": fake_claude,
                               "codex": _fake_file(self.root, "codex.CMD")})
        terms = json.loads(self.bridges.read_text(encoding="utf-8"))["terminals"]
        providers = sorted(t["provider"] for t in terms)
        self.assertEqual(providers, ["claude", "codex", "dsh"])
        codex = next(t for t in terms if t["provider"] == "codex")
        self.assertEqual(codex["id"], "my-codex", "已有终端不能被重建掉")
        self.assertEqual(codex["concurrency"], 9)
        self.assertEqual(len(result["added"]), 2)
        self.assertEqual(result["ids"]["dsh"], "catalog-deepseek-harness")

    def test_second_call_is_idempotent(self):
        fake = _fake_file(self.root, "pi.CMD")
        first = self._ensure(["pi"], {"pi": fake})
        self.assertEqual(len(first["added"]), 1)
        second = self._ensure(["pi"], {"pi": fake})
        self.assertEqual(second["added"], [])
        terms = json.loads(self.bridges.read_text(encoding="utf-8"))["terminals"]
        self.assertEqual(sum(1 for t in terms if t["provider"] == "pi"), 1)

    def test_uninstalled_is_skipped(self):
        result = self._ensure(["gemini"], {})
        self.assertEqual(result["added"], [])
        self.assertEqual(result["skipped"], ["gemini"])
        self.assertFalse(self.bridges.exists())


class TestBridgeOnlineState(unittest.TestCase):
    def _bridge(self, *, alive=True, name="DeepSeek Harness"):
        b = sb.Bridge({"id": "dsh", "name": name, "provider": "dsh"},
                      ["python", "bridge_agent.py"], 60)
        b.proc = mock.Mock()
        b.proc.poll.return_value = None if alive else 1
        return b

    def test_process_alive_but_no_worker_is_not_online(self):
        """进程活着但平台没这个 Worker —— 旧版会报「在线」，这是要治的假象。"""
        b = self._bridge(alive=True)
        self.assertEqual(b.state_of({}), sb.c("未注册", sb.YELLOW))
        self.assertNotEqual(b.state_of({}), sb.c("在线", sb.GREEN))

    def test_worker_offline_heartbeat_lost_is_not_online(self):
        b = self._bridge(alive=True)
        workers = {"DeepSeek Harness": {"name": "DeepSeek Harness", "status": "offline"}}
        self.assertEqual(b.state_of(workers), sb.c("心跳丢失", sb.YELLOW))

    def test_worker_online_and_process_alive_is_online(self):
        b = self._bridge(alive=True)
        workers = {"DeepSeek Harness": {"name": "DeepSeek Harness", "status": "online"}}
        self.assertEqual(b.state_of(workers), sb.c("在线", sb.GREEN))

    def test_dead_process_is_restarting_or_stopped(self):
        b = self._bridge(alive=False)
        b.next_start = 0.0
        self.assertEqual(b.state_of({}), sb.c("已停止", sb.RED))

    def test_worker_status_indexes_by_name_and_survives_bad_payload(self):
        payload = json.dumps({"workers": [
            {"name": "pi Agent", "status": "online"},
            {"name": "Codex CLI", "status": "offline"},
        ]})
        with mock.patch.object(sb, "_http", return_value=(200, payload)):
            got = sb.worker_status("http://127.0.0.1:8000")
        self.assertEqual(got["pi Agent"]["status"], "online")
        self.assertEqual(got["Codex CLI"]["status"], "offline")
        with mock.patch.object(sb, "_http", return_value=(500, "boom")):
            self.assertEqual(sb.worker_status("http://127.0.0.1:8000"), {})
        with mock.patch.object(sb, "_http", return_value=(200, "not json")):
            self.assertEqual(sb.worker_status("http://127.0.0.1:8000"), {})


if __name__ == "__main__":
    unittest.main()
