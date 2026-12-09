"""Agent API 配置的本地映射层（2026-12-03）。

Agent 池里配的 API 信息不写数据库，也不直接改各家 CLI 的私有配置目录，
而是落到项目根目录的 `.env`（已被 git 忽略）。好处：

- 一个文件对应所有终端，界面和命令行看到的是同一份配置；
- CLI 升级不会把平台写进去的格式冲掉；
- 桥进程启动时加载这份文件，再把白名单变量注入子进程环境。

读接口只回掩码与是否已配置，绝不把密钥明文送回前端。
"""
from __future__ import annotations

import os
import re
import stat
import tempfile
import threading
from pathlib import Path

from . import config

ENV_PATH = config.ROOT / ".env"
_ENV_LOCK = threading.Lock()

# key -> (provider, label, secret, hint)
FIELDS: dict[str, tuple[str, str, bool, str]] = {
    "DEEPSEEK_API_KEY": ("dsh", "DeepSeek API Key", True, "dsh 桌面运行时读取；从 ~/.dsh/.env 迁来也可以"),
    "DEEPSEEK_MODEL": ("dsh", "模型 ID", False, "留空用 dsh profile 里的默认模型"),
    "RABBIT_CLI_DSH": ("dsh", "dsh 本地路径", False, "找不到 dsh 命令时填完整路径；桌面版填 exe"),
    "ANTHROPIC_API_KEY": ("claude", "Anthropic API Key", True, "Claude Review / Claude Code 共用"),
    "ANTHROPIC_BASE_URL": ("claude", "API Base URL", False, "代理/网关地址；留空用官方端点"),
    "ANTHROPIC_MODEL": ("claude", "模型 ID", False, "经桥传给 --model；留空用 CLI 默认"),
    "RABBIT_CLI_CLAUDE": ("claude", "claude 本地路径", False, "找不到 claude 命令时填完整路径（.cmd 也可以）"),
    "PI_API_KEY": ("pi", "API Key", True, "桥映射为 OPENAI_API_KEY；显式原生环境变量优先"),
    "PI_BASE_URL": ("pi", "API Base URL", False, "桥映射为 OPENAI_BASE_URL；留空用 provider 默认"),
    "PI_MODEL": ("pi", "模型 ID", False, "经桥传给 --model"),
    "RABBIT_CLI_PI": ("pi", "pi 本地路径", False, "找不到 pi 命令时填完整路径"),
    "OPENAI_API_KEY": ("codex", "OpenAI API Key", True, "Codex CLI 读取"),
    "OPENAI_BASE_URL": ("codex", "API Base URL", False, "兼容网关地址；留空用官方端点"),
    "CODEX_MODEL": ("codex", "模型 ID", False, "经桥传给 -c model=..."),
    "RABBIT_CLI_CODEX": ("codex", "codex 本地路径", False, "找不到 codex 命令时填完整路径"),
    "RABBIT_CLI_GEMINI": ("gemini", "gemini 本地路径", False, "找不到 gemini 命令时填完整路径"),
    "RABBIT_CLI_CODEBUDDY": ("codebuddy", "codebuddy 本地路径", False, "WorkBuddy CLI 路径；找不到时填完整路径"),
}

PROVIDERS = [
    ("dsh", "DeepSeek Harness", "DeepSeek V4 Flash 等 dsh 终端"),
    ("claude", "Claude", "Claude Review / Claude Code 共用同一份配置"),
    ("pi", "pi Agent", "pi CLI 的 provider / 模型"),
    ("codex", "Codex CLI", "OpenAI 兼容端点"),
    ("gemini", "Gemini CLI", "Google 账号或 API 端点"),
    ("codebuddy", "WorkBuddy CLI", "桌面版内置 CLI 通道"),
]

_LINE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$")


def read_env() -> dict[str, str]:
    """读取 .env 的键值对；不存在的键返回空串。"""
    values = {k: "" for k in FIELDS}
    if not ENV_PATH.exists():
        return values
    for raw in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _LINE.match(raw)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if key in values:
            values[key] = value.strip().strip('"').strip("'")
    return values


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:3]}***{value[-4:]}"


def snapshot() -> dict:
    """给前端的配置快照：密钥只回掩码 + 是否已配置。"""
    values = read_env()
    providers = []
    for pid, label, note in PROVIDERS:
        fields = []
        for key, (owner, field_label, secret, hint) in FIELDS.items():
            if owner != pid:
                continue
            raw = values.get(key, "")
            fields.append({
                "key": key,
                "label": field_label,
                "secret": secret,
                "configured": bool(raw),
                "masked": _mask(raw) if secret else raw,
                "hint": hint,
            })
        providers.append({"id": pid, "label": label, "note": note, "fields": fields})
    return {
        "path": str(ENV_PATH),
        "providers": providers,
        "note": "写入项目 .env（git 忽略）；重启桥后生效。留空表示保持原值。",
    }


def update(values: dict | None, remove: list[str] | None = None) -> dict:
    """白名单更新 .env，原子替换。非白名单键一律忽略。"""
    with _ENV_LOCK:
        current = read_env()
        drop = {str(k).strip() for k in (remove or []) if str(k).strip() in FIELDS}
        wanted: dict[str, str] = {}
        for k, raw_v in (values or {}).items():
            key = str(k).strip()
            if key not in FIELDS or key in drop or raw_v is None:
                continue
            value = str(raw_v).strip()
            # "留空表示保持原值"：空串不覆盖；掩码串不覆盖原密钥
            if not value:
                continue
            if FIELDS[key][2] and current.get(key) and value == _mask(current[key]):
                continue
            if len(value) > 8192:
                raise ValueError(f"{key} 过长（上限 8192 字符）")
            # .env 是行协议：值里塞 \n / \r 就能伪造出白名单之外的键
            # （实测 DEEPSEEK_MODEL=x\nPI_API_KEY=evil 会让 PI_API_KEY 凭空出现）。
            # 单个标量值不允许跨行，从源头拒掉，比读侧打补丁干净。
            if "\n" in value or "\r" in value:
                raise ValueError(f"{key} 的值不能包含换行符")
            wanted[key] = value

        lines: list[str] = []
        existing: set[str] = set()
        if ENV_PATH.exists():
            lines = ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[str] = []
        for raw in lines:
            m = _LINE.match(raw)
            if not m or m.group(1) not in FIELDS:
                out.append(raw)
                continue
            key = m.group(1)
            existing.add(key)
            if key in drop:
                continue
            if key in wanted:
                out.append(f"{key}={wanted[key]}")
            else:
                out.append(raw)
        for key, value in wanted.items():
            if key not in existing:
                out.append(f"{key}={value}")
        # 保证末尾换行，避免下一段注释粘在最后一个值上
        while out and not out[-1].strip():
            out.pop()
        payload = "\n".join(out) + "\n"

        ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(ENV_PATH.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            os.replace(tmp_name, ENV_PATH)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return snapshot()
