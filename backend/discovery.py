"""本机已装 Agent 自动发现 → 自动生成 bridges.json（2026-12-03）。

为什么要有这一层
----------------
分发给别人时，对方机器上装了哪些 CLI、装在哪个盘，我们无从得知。
旧版 bridges.json 写死 `D:\\dsh\\DeepSeek Harness.exe`，对方没装到那儿
就永远「找不到 dsh 命令」；而 Agent 池里那几张卡是我们预置的，不是他真有的。

这里做的事很克制：
- **只探测本机真实存在**的可执行文件（PATH + 各 CLI 常见安装位置 + .env 白名单路径）；
- 不下载、不安装、不联网、不执行任何被发现的 CLI —— 探测阶段零副作用；
- 按发现的 provider 重建 bridges.json：没装的不会出现，装了的自动填上路径；
- 同一 provider 多个候选只留一条，杜绝「两个 DeepSeek Harness 抢队列」。

边界：这里生成的终端是「可执行」的基线，accept/strengths 用平台默认值；
用户在 Agent 池改过的并发/权限，由 api.py 的 upsert 路径维护，不在重建时被
静默覆盖 —— 重建是首次分发/显式点击「按本机安装重新发现」的动作，不是后台偷偷跑。
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from . import api_config, catalog, config

ROOT = Path(__file__).resolve().parent.parent
BRIDGES_PATH = ROOT / "bridges.json"


# provider → (目录项 id, 默认 name, 并发)
# 只列 bridge_agent.py 内置了调用协议的六种，跟 catalog.SUPPORTED_PROVIDERS 对齐。
_PROVIDERS: tuple[tuple[str, str, str, int], ...] = (
    ("dsh", "deepseek-harness", "DeepSeek Harness", 4),
    ("claude", "claude-code", "Claude Code", 3),
    ("pi", "pi-agent", "pi Agent", 3),
    ("codex", "codex-cli", "Codex CLI", 2),
    ("gemini", "gemini-cli", "Gemini CLI", 2),
    ("codebuddy", "workbuddy-cli", "WorkBuddy CLI", 2),
)


def _candidate_paths(provider: str, cli: str) -> list[Path]:
    """按优先级列出可能的 CLI 位置；返回第一条 is_file 的作为发现结果。

    候选清单只维护一份：`catalog.cli_candidates()`（Agent 池扫描、平台
    「本地扫描」按钮、启动器都调它）。旧版这里自己抄了一份，结果 WorkBuddy
    装在 E 盘时平台与启动器一起报「未安装」，排查半天才发现两边各漏一个位置。
    """
    entry = next((e for e in catalog.catalog()
                  if str(e.get("provider") or "") == provider), None)
    if entry:
        return catalog.cli_candidates(entry)
    # 目录里没有这个 provider（自定义/通用通道）：仍按路径与 PATH 试一次
    out: list[Path] = []
    found = shutil.which(cli) if cli else ""
    if found:
        out.append(Path(found))
    return out


def _same_path(a, b) -> bool:
    """两条路径是否指同一个文件（大小写、正/反斜杠都不敏感）。"""
    def norm(v) -> str:
        try:
            return str(Path(v)).replace("/", "\\").rstrip("\\").lower()
        except (TypeError, ValueError, OSError):
            return str(v or "").strip().replace("/", "\\").rstrip("\\").lower()
    return bool(a) and bool(b) and norm(a) == norm(b)


def discover() -> dict:
    """扫描本机，返回每个 provider 的发现结果。零副作用、零网络、零执行。"""
    found: dict[str, dict] = {}
    env = api_config.read_env()
    for provider, entry_id, name, concurrency in _PROVIDERS:
        entry = next((e for e in catalog.catalog() if e.get("id") == entry_id), {})
        cli = str(entry.get("cli") or provider)
        path = ""
        source = ""
        configured = (os.environ.get(f"RABBIT_CLI_{provider.upper()}")
                      or env.get(f"RABBIT_CLI_{provider.upper()}")
                      or "").strip()
        for cand in _candidate_paths(provider, cli):
            # cli_usable 除了 is_file 还会识别卸载残留的空壳 .cmd（入口 js/exe 已删）
            if catalog.cli_usable(cand):
                path = str(cand)
                # .env 里手写的路径可能用正斜杠（D:/x/dsh.exe），直接比字符串
                # 会判成 system —— 界面就分不清「用户配的」还是「碰巧扫到的」。
                source = ("configured" if configured
                          and _same_path(cand, configured) else "system")
                break
        found[provider] = {
            "provider": provider,
            "name": name,
            "catalog_id": entry_id,
            "cli": cli,
            "concurrency": concurrency,
            "strengths": str(entry.get("strengths") or ""),
            "path": path,
            "ok": bool(path),
            "source": source,
        }
    return found


# provider → bridges.json 里「这个 provider 的本地可执行路径」字段名。
# 大多数 provider 用 `<provider>_bin`，但 codebuddy 的桥参数叫 `--cb-bin`，
# 对应字段是 `cb_bin`；写错成 codebuddy_bin 的话 preflight 会通过、桥却
# 拿不到路径，只能靠桥里写死的 E:\软件\WorkBuddy 兜底 —— 换台机器就「找不到」。
_BIN_FIELD = {"codebuddy": "cb_bin"}


def _terminal_for(item: dict, base: dict | None = None) -> dict:
    """生成规范终端；base 是原 bridges.json 里同 provider 的终端，用来保留用户设置。"""
    tid = f"catalog-{item['catalog_id']}"
    term: dict = {
        "id": tid,
        "provider": item["provider"],
        "name": item["name"],
        "concurrency": item["concurrency"],
        "accept": "read,write,exec",
        "strengths": item.get("strengths", ""),
        "catalog_id": item["catalog_id"],
    }
    if base:
        # 用户在 Agent 池改过的并发/权限/strengths 保留，不因重新发现而重置
        for key in ("concurrency", "accept", "strengths"):
            if key in base:
                term[key] = base[key]
        if base.get("id") and base["id"] != tid:
            term["id"] = base["id"]
    # 发现到的路径写进 bridges.json，桥和预检都能直接读；同时 .env 留一份
    if item.get("path"):
        field = _BIN_FIELD.get(item["provider"], f"{item['provider']}_bin")
        term[field] = item["path"]
    return term


def rebuild_bridges(apply: bool = True) -> dict:
    """按本机实际安装情况重建 bridges.json。

    apply=False 只返回计划（dry-run），不写文件 —— 供预检展示「会怎么改」。
    """
    found = discover()
    detected = {p: v for p, v in found.items() if v["ok"]}
    skipped = {p: v for p, v in found.items() if not v["ok"]}

    old_raw = catalog.snapshot_config()
    try:
        old = json.loads(old_raw) if old_raw else {}
    except (ValueError, TypeError):
        old = {}
    old_terms = [t for t in (old.get("terminals") or []) if isinstance(t, dict)]

    # 同 provider 的原终端只取第一条作 base，其余丢弃（这是「两个 DeepSeek
    # Harness 抢队列」的根治：重建后每个 provider 恰好一条）。
    base_by_provider: dict[str, dict] = {}
    for t in old_terms:
        p = str(t.get("provider") or "").strip().lower()
        if p in detected and p not in base_by_provider:
            base_by_provider[p] = t

    kept_unknown = [t for t in old_terms
                    if str(t.get("provider") or "").strip().lower() not in found]
    new_terms = [_terminal_for(item, base_by_provider.get(p))
                 for p, item in detected.items()]
    new_terms.extend(kept_unknown)

    result = {
        "applied": False,
        "detected": detected,
        "skipped": skipped,
        "terminals": new_terms,
        "removed_duplicates": len(old_terms) - len(base_by_provider) - len(kept_unknown),
        "path": str(BRIDGES_PATH),
    }
    if not apply:
        return result

    # 只保留可写的配置字段，不把发现过程的临时状态写进去
    cfg = {k: v for k, v in old.items() if k != "terminals"}
    cfg["platform"] = str(cfg.get("platform") or "http://127.0.0.1:8000")
    cfg["terminals"] = new_terms
    cfg["_discovered_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    cfg["_comment"] = "按本机已安装 Agent 自动生成；重新发现可运行 python tools/discover_agents.py"

    catalog.restore_config(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    # 同步把发现到的路径写进 .env：桥进程启动时会加载，preflight 也读同一份
    env_values = {f"RABBIT_CLI_{p.upper()}": item["path"]
                  for p, item in detected.items() if item.get("path")}
    if env_values:
        try:
            api_config.update(env_values)
        except (OSError, ValueError):
            pass  # .env 写失败不影响 bridges.json 已落盘的结果
    result["applied"] = True
    return result


def ensure_terminals(providers) -> dict:
    """确保 bridges.json 里有这些 provider 的终端，只补缺、不动已有配置。

    启动器「启动选中桥」用它：本机装好一个新 Agent 后，用户不该再被要求
    先跑一遍重建脚本 —— 勾上、点启动，就应该出现在平台 Agent 池里。
    与 rebuild_bridges 的区别：这里**绝不删除**任何终端（通用通道、手工加的
    终端都保留），只把缺失的 provider 补进来。
    """
    wanted = {str(p).strip().lower() for p in providers or [] if str(p).strip()}
    found = discover()
    try:
        cfg = json.loads(BRIDGES_PATH.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}
    terms = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]

    added: list[dict] = []
    skipped: list[str] = []
    for provider in sorted(wanted):
        item = found.get(provider)
        if not item or not item.get("ok"):
            skipped.append(provider)
            continue
        if any(str(t.get("provider") or "") == provider for t in terms):
            continue
        term = _terminal_for(item)
        # id 冲突（同一个 catalog 终端已存在但 provider 字段缺失之类）时加后缀
        used = {str(t.get("id") or "") for t in terms}
        base_id = term["id"]
        n = 2
        while term["id"] in used:
            term["id"] = f"{base_id}-{n}"
            n += 1
        terms.append(term)
        added.append(term)

    if added:
        cfg["terminals"] = terms
        cfg.setdefault("platform", "http://127.0.0.1:8000")
        try:
            catalog.save_config(cfg)
        except OSError as exc:
            return {"added": [], "skipped": skipped, "error": str(exc), "ids": {}}
        env_values = {}
        for term in added:
            provider = str(term["provider"])
            path = str((found.get(provider) or {}).get("path") or "")
            if path:
                env_values[f"RABBIT_CLI_{provider.upper()}"] = path
        if env_values:
            try:
                api_config.update(env_values)
            except (OSError, ValueError):
                pass

    ids = {str(t.get("provider") or ""): str(t.get("id") or "")
           for t in terms if isinstance(t, dict)}
    return {"added": added, "skipped": skipped, "ids": ids, "error": ""}
