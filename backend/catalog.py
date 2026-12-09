"""Agent 应用目录 + 本机扫描 + 一键接入（分发给别人的第一步）。

为什么需要
----------
平台不内置任何执行器。别人 clone 下来 Agent 池是空的，建项目会被
`master.plan_project` 直接拒掉。过去只能靠人翻 README 手工写
`bridges.json`，门槛高且容易写错。这里把它做成：
目录 → 扫描本机装了什么 → 一键写进 bridges.json → 重启桥自动注册。

边界（刻意不做的事）
--------------------
- **不代下载、不代安装**。npm/安装包会写系统目录、可能要管理员权限，
  而且控制台是本机无鉴权 admin，让一个 HTTP 接口执行安装命令等于开口子。
  目录只给官方链接与安装提示，装完点「重新扫描」即可。
- **未适配的 CLI 不假装能接**。`bridge_agent.py` 目前只认
  dsh / codebuddy / claude / pi / codex / gemini 六种 provider；
  其它应用（CC Switch 里那一排）明确标 supported=False 与原因。
- 接入只写 `bridges.json`，用「同目录临时文件 + os.replace」原子替换，
  绝不写坏原配置；重启桥才生效，不在后台偷偷拉进程。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import db

ROOT = Path(__file__).resolve().parent.parent
BRIDGES_PATH = ROOT / "bridges.json"
PID_FILE = ROOT / "data" / "bridges.pid"
# 重启桥只允许执行仓库内这两个脚本，参数固定、不起 shell、不拼任何用户输入。
# 控制台是本机无鉴权 admin，这条白名单就是「不代下载/不代安装」的同一条边界：
# 能做的是重启自己的桥，不能是执行任意命令。
STOP_SCRIPT = ROOT / "tools" / "stop_all.py"
START_SCRIPT = ROOT / "tools" / "start_bridges.py"

# provider → bridge_agent.py 里**内置了调用协议**的
SUPPORTED_PROVIDERS = {"dsh", "codebuddy", "claude", "pi", "codex", "gemini"}

_GENERIC_MOD = None


def _generic():
    """按文件路径加载 tools/generic_provider.py。

    为什么不直接 `import`：backend 是包，tools 不是；两边共用同一份
    配置读写逻辑（不重复实现），又不能为此改 sys.path —— 用 importlib
    从路径加载最省事，且模块本身无副作用。
    """
    global _GENERIC_MOD
    if _GENERIC_MOD is None:
        path = ROOT / "tools" / "generic_provider.py"
        spec = importlib.util.spec_from_file_location("rabbit_generic_provider", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        _GENERIC_MOD = mod
    return _GENERIC_MOD


# install 里的每条命令都必须能在厂商官方文档/仓库里逐字找到。这些命令会被
# 用户粘进自己的终端执行 —— 编错一条就等于替别人写了条恶意脚本。查不到权威
# 出处的项宁可留空列表，也不要凑一条「看起来对」的命令。平台只负责把字符串
# 放进剪贴板，绝不下载、绝不执行。official 同理：只放官方安装文档/下载页，
# 不放 GitHub 搜索结果页（搜索页既不是官网也不是下载页）。
_CATALOG: list[dict] = [
    {"id": "claude-code", "name": "Claude Code", "provider": "claude", "cli": "claude",
     "icon": "claude", "desc": "代码审计、长上下文推理、多文件关联分析",
     "official": "https://docs.anthropic.com/en/docs/claude-code",
     "install": [
         {"label": "Windows PowerShell · 原生安装器（推荐）",
          "cmd": "irm https://claude.ai/install.ps1 | iex"},
         {"label": "WinGet", "cmd": "winget install Anthropic.ClaudeCode"},
         {"label": "npm · 旧方式，需 Node 18+",
          "cmd": "npm install -g @anthropic-ai/claude-code"},
     ],
     "install_hint": "装完运行 claude 登录，再点「重新扫描」；原生安装器不需要 Node.js。",
     "strengths": "代码审计、长上下文推理、多文件关联分析"},
    {"id": "deepseek-harness", "name": "DeepSeek Harness", "provider": "dsh", "cli": "dsh",
     "icon": "gpt", "desc": "命令行工具链、真实 TCP 扫描与漏洞验证、长任务稳定",
     "official": "https://github.com/deepseek-ai/deepseek-harness",
     "install": [{"label": "npm · 全局安装", "cmd": "npm install -g @deepseek-ai/dsh"}],
     "install_hint": "需要 Node.js；headless 需要 DEEPSEEK_API_KEY，装完点「重新扫描」。",
     "install_note": "版本迭代快，Node 版本要求以官方仓库 README 为准。",
     "strengths": "命令行工具链、真实 TCP 扫描与漏洞验证、长任务稳定"},
    {"id": "codex-cli", "name": "Codex CLI", "provider": "codex", "cli": "codex",
     "icon": "gpt", "desc": "OpenAI 无头编码 Agent，支持 JSON 事件流",
     "official": "https://github.com/openai/codex",
     "install": [{"label": "npm · 官方推荐", "cmd": "npm install -g @openai/codex"}],
     "install_hint": "装完运行 codex，用 ChatGPT 账号或 API key 登录。",
     "strengths": "OpenAI 无头编码 Agent，支持 JSON 事件流"},
    {"id": "gemini-cli", "name": "Gemini CLI", "provider": "gemini", "cli": "gemini",
     "icon": "gemini", "desc": "Google 无头编码 Agent，长上下文",
     "official": "https://geminicli.com/docs/get-started/",
     "install": [
         {"label": "npm · 全局安装", "cmd": "npm install -g @google/gemini-cli"},
         {"label": "npx · 免安装直接运行", "cmd": "npx @google/gemini-cli"},
     ],
     "install_hint": "装完运行 gemini，用 Google 账号登录。",
     "strengths": "Google 无头编码 Agent，长上下文"},
    {"id": "pi-agent", "name": "pi Agent", "provider": "pi", "cli": "pi",
     "icon": "pi", "desc": "侦察调研、资料归纳与摘要，单任务出活快",
     "official": "https://pi.dev/",
     "install": [
         {"label": "Windows PowerShell · 官方安装器",
          "cmd": 'powershell -c "irm https://pi.dev/install.ps1 | iex"'},
         {"label": "npm · 需 Node 22+",
          "cmd": "npm install -g --ignore-scripts @earendil-works/pi-coding-agent"},
     ],
     "install_hint": "Windows 常见位置 ~/.pi/agent/bin/pi.cmd；装完点「重新扫描」。",
     "install_note": "npm 包现名 @earendil-works/pi-coding-agent，旧名 @mariozechner/pi-coding-agent 已弃用。",
     "strengths": "侦察调研、资料归纳与摘要，单任务出活快"},
    {"id": "workbuddy-cli", "name": "WorkBuddy CLI", "provider": "codebuddy", "cli": "codebuddy",
     "icon": "grid", "desc": "WorkBuddy 终端 CLI（本机需可直连，部分环境不可用）",
     "official": "https://www.workbuddy.cn/docs/cli/installation",
     "install": [
         {"label": "npm · 稳定版", "cmd": "npm install -g @tencent-ai/codebuddy-code"},
         {"label": "Windows PowerShell · 原生二进制（Beta）",
          "cmd": "irm https://www.codebuddy.cn/cli/install.ps1 | iex"},
     ],
     "install_hint": "装完 codebuddy --version 验证，首次运行需登录；CLI 自身不落盘 token。",
     "install_note": "原生二进制仍是 Beta，优先用 npm；WorkBuddy 桌面版也自带 CLI。",
     "strengths": "WorkBuddy 终端 CLI（本机需可直连，部分环境不可用）"},
    # ---- 以下 CLI 桥没有内置调用协议，但可以走通用通道（自己填命令） ----
    # 收录判据只有一条：有没有非交互的执行入口 + 可读 stdout。GUI 客户端接不进来，
    # 干脆不进目录 —— 2026-11-12 移除了 Claude Desktop 那张只写「接不了」的占位卡片。
    # 真要再加 GUI 类条目，记得它会被 list_all() 标成硬拒、add_generic() 也会拦。
    {"id": "opencode", "name": "OpenCode", "provider": None, "cli": "opencode",
     "icon": "gpt", "desc": "开源终端编码 Agent",
     "official": "https://opencode.ai/docs/",
     "install": [{"label": "npm · OpenCode v2", "cmd": "npm install -g @opencode/cli"}],
     "install_hint": "装完运行 opencode，再点「重新扫描」。",
     "install_note": "旧版 v1 包名叫 opencode-ai；官网当前主推 @opencode/cli。Windows 包管理器（choco/scoop）v2 不支持。",
     "strengths": "开源终端编码 Agent",
     "extra_dirs": ["~/.opencode/bin"],
     "can_generic": True, "generic_bin": "opencode"},
    {"id": "openclaw", "name": "OpenClaw", "provider": None, "cli": "openclaw",
     "icon": "gpt", "desc": "终端 Agent",
     "official": "https://openclaw.ai/install",
     "install": [
         {"label": "Windows PowerShell · 官方安装器",
          "cmd": 'powershell -c "irm https://openclaw.ai/install.ps1 | iex"'},
         {"label": "npm · 已有 Node 24+", "cmd": "npm i -g openclaw"},
         {"label": "WSL2 / Linux · 官方脚本",
          "cmd": "curl -fsSL https://openclaw.ai/install.sh | bash"},
     ],
     "install_hint": "安装器会装 Node 并启动 openclaw onboard；Windows 也可走 WSL2。",
     "strengths": "终端 Agent",
     "can_generic": True, "generic_bin": "openclaw"},
    {"id": "hermes", "name": "Hermes", "provider": None, "cli": "hermes",
     "icon": "gpt", "desc": "终端 Agent",
     "official": "https://hermes-agent.nousresearch.com/docs/zh-Hans/getting-started/installation",
     "install": [
         {"label": "Windows PowerShell · 原生安装器",
          "cmd": "iex (irm https://hermes-agent.nousresearch.com/install.ps1)"},
         {"label": "WSL2 / Linux · 官方脚本",
          "cmd": "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash"},
     ],
     "install_hint": "装完重开终端让 PATH 生效，再 hermes --version 验证。",
     "strengths": "终端 Agent",
     "can_generic": True, "generic_bin": "hermes"},
    {"id": "grok-build", "name": "Grok Build", "provider": None, "cli": "grok",
     "icon": "grok", "desc": "xAI 终端 Agent",
     "official": "https://x.ai/cli",
     "install": [
         {"label": "Windows PowerShell · 官方安装器",
          "cmd": "irm https://x.ai/cli/install.ps1 | iex"},
         {"label": "WSL / Linux / macOS · 官方脚本",
          "cmd": "curl -fsSL https://x.ai/cli/install.sh | bash"},
     ],
     "install_hint": "需要 SuperGrok / X Premium Plus 订阅；装完运行 grok-build。",
     "install_note": "官方命令名是 grok-build（部分安装同时给 grok 别名）。扫描会同时探测 grok 与 grok-build。",
     "strengths": "xAI 终端 Agent",
     "cli_aliases": ["grok-build"],
     "extra_dirs": ["~/.grok/bin"],
     "can_generic": True, "generic_bin": "grok"},
    {"id": "minimax-code", "name": "MiniMax Code", "provider": None, "cli": "mcode",
     "icon": "gpt", "desc": "MiniMax 编码 Agent",
     "official": "https://agent.minimax.io/docs/cli/quick-start",
     "install": [
         {"label": "Windows PowerShell · 官方安装器",
          "cmd": "irm https://filecdn.minimax.chat/public/install.ps1 | iex"},
         {"label": "npm · 需 Node 22.19+", "cmd": "npm install -g @minimax-ai/code"},
     ],
     "install_hint": "装完运行 mcode login；无头入口是 mcode exec。",
     "install_note": "官方 CLI 命令名是 mcode（扫描同时兼容旧别名 minimax）；通用通道参数填 exec。",
     "strengths": "MiniMax 编码 Agent",
     "cli_aliases": ["minimax"],
     "can_generic": True, "generic_bin": "mcode"},
    {"id": "antigravity", "name": "Antigravity", "provider": None, "cli": "agy",
     "icon": "antigravity", "desc": "Google Antigravity CLI（无头编码 Agent）",
     "official": "https://antigravity.google/docs/cli/headless",
     "install": [
         {"label": "Windows PowerShell · 官方安装器",
          "cmd": "irm https://antigravity.google/cli/install.ps1 | iex"},
         {"label": "macOS / Linux / WSL · 官方安装器",
          "cmd": "curl -fsSL https://antigravity.google/cli/install.sh | bash"},
     ],
     "install_hint": "Windows 默认装到 %LOCALAPPDATA%\\agy\\bin；装完先跑一次 agy 登录，"
                     "无头模式用 agy -p \"...\"（纯文本走 stdout）。",
     "install_note": "IDE 的 Antigravity.exe 是 GUI，不能无头接任务；能接桥的是独立的 agy CLI。"
                     " 通用通道填 bin=agy、args=-p、prompt_via=argv 即可。",
     "strengths": "Google Antigravity CLI：长上下文编码与终端任务",
     "can_generic": True, "generic_bin": "agy"},
    {"id": "qwen-code", "name": "Qwen Code", "provider": None, "cli": "qwen",
     "icon": "gpt", "desc": "通义千问终端编码 Agent（Gemini CLI 衍生）",
     "official": "https://github.com/QwenLM/qwen-code",
     "install": [{"label": "npm · 需 Node 20+", "cmd": "npm install -g @qwen-code/qwen-code@latest"}],
     "install_hint": "装完运行 qwen 登录；无头模式用 qwen -p \"...\"。",
     "install_note": "通用通道填 bin=qwen、args=-p、prompt_via=argv 即可。",
     "strengths": "通义千问终端编码 Agent，中文语境与长上下文",
     "can_generic": True, "generic_bin": "qwen"},
    {"id": "aider", "name": "Aider", "provider": None, "cli": "aider",
     "icon": "gpt", "desc": "开源终端结对编程 Agent，支持多家模型",
     "official": "https://aider.chat/docs/install.html",
     "install": [
         {"label": "pip · 官方安装器", "cmd": "python -m pip install aider-install"},
         {"label": "安装器第二步", "cmd": "aider-install"},
     ],
     "install_hint": "装完配置模型 API key；无头模式用 aider --message \"...\" --yes-always。",
     "install_note": "aider-install 会把 aider 装进独立环境（常见在 ~/.local/bin）。",
     "strengths": "开源终端结对编程 Agent，多模型、Git 感知",
     "can_generic": True, "generic_bin": "aider"},
]

TERMINAL_PREFIX = "catalog-"


# WorkBuddy 桌面版的安装根目录。旧代码只看
# %LOCALAPPDATA%\Programs\WorkBuddy，本机装在 E:\软件\WorkBuddy 就永远扫不到，
# 界面上一直显示「WorkBuddy CLI 未安装」——其实 CLI 就在安装目录里。
# 这里从注册表卸载项取 DisplayIcon/InstallLocation（最可靠，跨盘符），
# 再补几个常见位置 + 显式环境变量，全部只做 is_file，不执行任何东西。
_WORKBUDDY_ENV = "RABBIT_WORKBUDDY_HOME"


def _uninstall_roots(*names: str) -> list[Path]:
    """从卸载注册表项里取安装根目录（DisplayIcon 所在目录 / InstallLocation）。"""
    try:
        import winreg
    except ImportError:  # 非 Windows
        return []
    wanted = tuple(n.lower() for n in names)
    subkeys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    out: list[Path] = []
    for hive, sub in subkeys:
        try:
            parent = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        with parent:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(parent, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(parent, name) as k:
                        try:
                            display = str(winreg.QueryValueEx(k, "DisplayName")[0])
                        except OSError:
                            continue
                        if not any(w in display.lower() for w in wanted):
                            continue
                        for value_name in ("InstallLocation", "DisplayIcon"):
                            try:
                                raw = str(winreg.QueryValueEx(k, value_name)[0]).strip()
                            except OSError:
                                continue
                            raw = raw.strip('"')
                            if not raw:
                                continue
                            p = Path(raw.split(",", 1)[0].strip())
                            # DisplayIcon 指向 ...\WorkBuddy.exe，根目录是它的父目录
                            root = p if p.is_dir() else p.parent
                            if root.is_dir():
                                out.append(root)
                except OSError:
                    continue
    return out


def workbuddy_roots() -> list[Path]:
    """WorkBuddy 桌面版的候选安装根目录（去重、保序）。"""
    roots: list[Path] = []
    configured = (os.environ.get(_WORKBUDDY_ENV) or "").strip()
    if configured:
        roots.append(Path(configured))
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        roots.append(Path(local) / "Programs" / "WorkBuddy")
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = (os.environ.get(env_key) or "").strip()
        if base:
            roots.append(Path(base) / "WorkBuddy")
    roots.extend(_uninstall_roots("workbuddy", "codebuddy"))
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        key = str(r).lower()
        if key and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _extra_paths(entry_id: str) -> list[Path]:
    """各 CLI 的「不在 PATH 上」的常见安装位置。"""
    home = Path.home()
    paths: list[Path] = []
    if entry_id == "pi-agent":
        paths.append(home / ".pi" / "agent" / "bin" / "pi.cmd")
        paths.append(home / ".pi" / "agent" / "bin" / "pi")
    if entry_id == "claude-code":
        # 原生安装器（irm https://claude.ai/install.ps1）默认落在这里，不写 PATH
        paths.append(home / ".local" / "bin" / "claude.exe")
        paths.append(home / ".local" / "bin" / "claude")
    if entry_id == "deepseek-harness":
        local = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local:
            paths.append(Path(local) / "Programs" / "DeepSeek Harness" / "DeepSeek Harness.exe")
        # 本项目早期分发时桌面版装在 D:\dsh，preflight 也认这个位置；
        # 这里补上，避免「桌面版明明装了、目录却显示未安装」。
        paths.append(Path(r"D:\dsh\DeepSeek Harness.exe"))
    if entry_id == "workbuddy-cli":
        for root in workbuddy_roots():
            bin_dir = root / "resources" / "app.asar.unpacked" / "cli" / "bin"
            paths.extend((bin_dir / "codebuddy", bin_dir / "codebuddy.cmd",
                          bin_dir / "codebuddy.exe"))
    if entry_id == "antigravity":
        # 官方 Windows 安装器默认落点：%LOCALAPPDATA%\agy\bin\agy.exe。
        # IDE 安装目录不提供 CLI（Antigravity.exe 是 GUI），别把 GUI 当 CLI。
        local = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local:
            paths.append(Path(local) / "agy" / "bin" / "agy.exe")
            paths.append(Path(local) / "agy" / "bin" / "agy.cmd")
        roaming = (os.environ.get("APPDATA") or "").strip()
        if roaming:
            paths.append(Path(roaming) / "antigravity" / "bin" / "agy.cmd")
        paths.append(home / ".local" / "bin" / "agy")
    # 通用包管理器 / 独立安装器目录：刚装完还没刷新 PATH（资源管理器未重启）时，
    # which() 找不到，但文件已经在这些目录里了。只做 is_file，不执行。
    entry = next((e for e in _CATALOG if e.get("id") == entry_id), None)
    if entry:
        names = _cli_names(entry)
        dirs = _package_manager_dirs()
        for raw in entry.get("extra_dirs") or []:
            dirs.insert(0, Path(os.path.expanduser(str(raw))))
        for d in dirs:
            for name in names:
                for suffix in _EXE_SUFFIXES:
                    paths.append(d / f"{name}{suffix}")
    return paths


_EXE_SUFFIXES = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)


def _cli_names(entry: dict) -> list[str]:
    """目录项的全部命令名：主命令 + 官方别名（如 grok / grok-build、mcode / minimax）。"""
    names: list[str] = []
    for n in [entry.get("cli"), entry.get("generic_bin"), *(entry.get("cli_aliases") or [])]:
        n = str(n or "").strip()
        if n and n not in names:
            names.append(n)
    return names


def _package_manager_dirs() -> list[Path]:
    """WinGet / Scoop / pnpm / Bun / Volta / pipx(~/.local/bin) 的全局 bin 目录。

    这些目录都不一定在 PATH 上（尤其刚装完、资源管理器还没重启时），所以扫描
    不能只靠 shutil.which —— 否则网页端和启动器会一起显示「未安装」。
    """
    home = Path.home()
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    dirs: list[Path] = []
    if local:
        dirs.append(Path(local) / "Microsoft" / "WinGet" / "Links")
        dirs.append(Path(local) / "pnpm")
        dirs.append(Path(local) / "Volta" / "bin")
    scoop = (os.environ.get("SCOOP") or "").strip()
    dirs.append((Path(scoop) if scoop else home / "scoop") / "shims")
    pnpm_home = (os.environ.get("PNPM_HOME") or "").strip()
    if pnpm_home:
        dirs.append(Path(pnpm_home))
    # Bun / Volta 支持自定义安装根目录；只看默认 ~/.bun、~/.volta 会漏掉改过目录的机器。
    bun = (os.environ.get("BUN_INSTALL") or "").strip()
    dirs.append((Path(bun) if bun else home / ".bun") / "bin")
    volta = (os.environ.get("VOLTA_HOME") or "").strip()
    dirs.append((Path(volta) if volta else home / ".volta") / "bin")
    dirs.append(home / ".cargo" / "bin")
    dirs.append(home / ".local" / "bin")
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


# shim 里的入口相对路径：npm 写 %~dp0、pnpm 写 %basedir%、少数生成器写 %dp0%。
# 带引号的形式允许空格（装在 "C:\Program Files\..." 下的 shim 就是这样）；
# 不带引号的形式按 cmd 的分隔符截断。两种都要认，否则会漏判空壳。
_SHIM_QUOTED_REF_RE = re.compile(
    r'"%(?:~dp0|dp0%|dp0|basedir%)([^"\r\n]+)"', re.IGNORECASE)
_SHIM_REF_RE = re.compile(
    r"%(?:~dp0|dp0%|dp0|basedir%)([^\"'\r\n\t ;|&<>]*)", re.IGNORECASE)


def cli_usable(path: Path | str) -> bool:
    """候选文件是否真能执行：存在，且 .cmd/.bat 包装指向的入口也还在。

    npm 卸载不干净时会留下空壳 `xxx.cmd`，里面引用的 node_modules/.../cli.js
    已经被删掉 —— 只看 is_file 会把它当成「已安装」，直到派单才报错。
    解析不出引用（自写脚本 / 直接转发）时按可用处理，宁可放过不误杀。
    """
    p = Path(path)
    try:
        if not p.is_file():
            return False
    except OSError:
        return False
    if p.suffix.lower() not in (".cmd", ".bat"):
        return True
    try:
        text = p.read_text(encoding="utf-8", errors="replace")[:8192]
    except OSError:
        return True
    rels: list[str] = []
    for match in _SHIM_QUOTED_REF_RE.finditer(text):
        rels.append(match.group(1))
    for match in _SHIM_REF_RE.finditer(text):
        rels.append(match.group(1))
    targets: list[Path] = []
    for raw in rels:
        rel = raw.strip().strip('"').lstrip("\\/")
        low = rel.lower()
        if not low.endswith((".js", ".cjs", ".mjs", ".exe")):
            continue
        if os.path.basename(low.replace("\\", "/")) == "node.exe":
            continue  # npm shim 先找同目录 node.exe，找不到再用 PATH 上的 node
        cand = p.parent / rel.replace("\\", "/")
        if cand not in targets:
            targets.append(cand)
    if not targets:
        return True
    return any(t.is_file() for t in targets)


def _env_cli_value(provider: str) -> str:
    """RABBIT_CLI_<PROVIDER>：进程环境优先，其次项目 .env（控制台「本地路径」写在这里）。

    直接双击启动器时 .env 并没有被加载进 os.environ，只看环境变量就会漏掉
    用户手工配好的路径。
    """
    key = f"RABBIT_CLI_{provider.upper()}"
    val = (os.environ.get(key) or "").strip()
    if val:
        return val
    try:
        from . import api_config
        return str(api_config.read_env().get(key) or "").strip()
    except Exception:  # noqa: BLE001 - .env 读不到不影响其它候选
        return ""


def _npm_bin_dir() -> Path | None:
    """npm 全局 bin 目录（%APPDATA%\\npm）。没有 APPDATA 就返回 None。"""
    appdata = (os.environ.get("APPDATA") or "").strip()
    return Path(appdata) / "npm" if appdata else None


def cli_candidates(entry: dict) -> list[Path]:
    """一个目录项的所有候选可执行文件，按优先级排列（去重、保序）。

    顺序：Agent 池里配的本地路径 → PATH → npm 全局 bin → 各 CLI 的安装习惯。
    发现层（discovery）与平台扫描（scan_provider）都走这一份，避免两边
    各写一套、某一边扫不到就显示「未安装」。
    """
    provider = str(entry.get("provider") or "").strip().lower()
    out: list[Path] = []
    if provider:
        configured = _env_cli_value(provider)
        if configured:
            out.append(Path(configured))
    names = _cli_names(entry)
    for cli in names:
        found = shutil.which(cli)
        if found:
            out.append(Path(found))
    npm_dir = _npm_bin_dir()
    if npm_dir is not None:
        for cli in names:
            for suffix in (".cmd", ".exe", ""):
                out.append(npm_dir / f"{cli}{suffix}")
    out.extend(_extra_paths(str(entry.get("id") or "")))
    seen: set[str] = set()
    unique: list[Path] = []
    for p in out:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def _find_cli(entry: dict) -> str:
    for cand in cli_candidates(entry):
        if cli_usable(cand):
            return str(cand)
    return ""


def _load() -> dict:
    try:
        data = json.loads(BRIDGES_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"platform": "http://127.0.0.1:8000", "terminals": []}
    except json.JSONDecodeError as exc:
        raise ValueError(f"bridges.json 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("bridges.json 顶层必须是对象")
    data.setdefault("terminals", [])
    return data


import threading
import tempfile

_CFG_LOCK = threading.RLock()


def _save(data: dict) -> None:
    """原子替换：同目录临时文件 + os.replace，避免写一半把配置弄坏。"""
    with _CFG_LOCK:
        BRIDGES_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=BRIDGES_PATH.name + ".", suffix=".tmp", dir=str(BRIDGES_PATH.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            os.replace(tmp_name, BRIDGES_PATH)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def snapshot_config() -> str | None:
    """读 bridges.json 原文，供调用方在写失败时整体回滚。

    Agent API 一次操作要同时改 DB 和本地桥配置，两边没有事务。
    先留一份原文，失败就 restore_config 回去 —— 宁可回到旧状态，
    也不能留下「DB 改了、桥配置没改」这种重启后会复活的半残。
    """
    try:
        return BRIDGES_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None  # 读不到就没有可靠的回滚基线，交给调用方判断


def restore_config(snapshot: str | None) -> None:
    """把 bridges.json 恢复到 snapshot。None 表示原本不存在，直接删。"""
    if snapshot is None:
        try:
            BRIDGES_PATH.unlink()
        except OSError:
            pass
        return
    try:
        BRIDGES_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = BRIDGES_PATH.with_name(BRIDGES_PATH.name + ".rollback-tmp")
        tmp.write_text(snapshot, encoding="utf-8")
        os.replace(tmp, BRIDGES_PATH)
    except OSError:
        pass  # 回滚失败不能把异常甩出去盖掉原始错误


def save_config(cfg: dict) -> None:
    """原子写回 bridges.json（同目录临时文件 + os.replace）。"""
    _save(dict(cfg))


def _terminal_for(entry: dict) -> dict:
    return {
        "id": TERMINAL_PREFIX + entry["id"],
        "provider": entry["provider"],
        "name": entry["name"],
        "concurrency": 2,
        "accept": "read,write,exec",
        "strengths": entry.get("strengths") or entry["desc"],
        "catalog_id": entry["id"],
    }


def catalog() -> list[dict]:
    return [dict(item) for item in _CATALOG]


def scan_provider(provider: str) -> dict:
    """单 Agent 扫描：本地是否有该 provider 的可执行文件。不调模型、不发包。"""
    provider = str(provider or "").strip().lower()
    entry = next((e for e in _CATALOG if str(e.get("provider") or "") == provider), None)
    if not entry:
        return {"ok": False, "provider": provider, "path": "",
                "hint": f"目录里没有 provider={provider} 的条目"}
    path = _find_cli(entry)
    return {
        "ok": bool(path),
        "provider": provider,
        "name": entry.get("name") or provider,
        "path": path,
        "hint": "" if path else (
            f"在 PATH 和常见安装位置都没找到 {entry.get('cli') or provider}；"
            f"可在该 Agent 的「API 配置 → 本地路径」里填完整路径"
        ),
    }


def list_all() -> dict:
    """目录 + 本机扫描 + 已接入状态，一次返回给控制台。"""
    try:
        cfg = _load()
    except ValueError:
        cfg = {"terminals": []}
    try:
        generic_rows = _generic().list_all()["providers"]
        generic_ids = {p["id"] for p in generic_rows if p.get("valid")}
        # 「改参数」要拿已存的值预填。只回一个 generic_added 布尔的话，
        # 表单只能拿目录里的静态默认值，点一次保存就把用户填过的参数洗掉。
        generic_by_id = {p["id"]: p for p in generic_rows if p.get("valid")}
        generic_error = ""
    except Exception as exc:  # noqa: BLE001 - 配置坏了不该让整个面板 500
        generic_ids, generic_by_id, generic_error = set(), {}, str(exc)
    terminals = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    out = []
    for entry in _CATALOG:
        provider = entry.get("provider")
        supported = bool(provider and provider in SUPPORTED_PROVIDERS)
        can_generic = bool(not supported and entry.get("can_generic"))
        mine = [t for t in terminals
                if t.get("catalog_id") == entry["id"] or t.get("id") == TERMINAL_PREFIX + entry["id"]]
        # 同 provider 的手工终端也算「已有接入」，避免重复加一台一样的
        same_provider = [t for t in terminals
                         if provider and str(t.get("provider") or "") == provider]
        item = {
            **entry,
            "supported": supported,
            "can_generic": can_generic,
            "generic_added": entry["id"] in generic_ids,
            "generic_config": generic_by_id.get(entry["id"]),
            # 兜底分支：当前目录里每一项都能走通用通道，走不到这里。
            # 留着是为了以后万一又收了个没有非交互入口的条目，别显示过时的 GUI 文案。
            "reason": "" if supported else (
                "" if can_generic else
                "没有非交互执行入口，命令通道接不了（只能人工操作）"),
            "path": _find_cli(entry),
            "added": bool(mine),
            "terminals": [str(t.get("id") or "") for t in mine],
            # 「改参数」要连并发 / accept 一起预填，光有 id 列表不够
            "linked_terminal": next(
                (t for t in terminals if t.get("id") == TERMINAL_PREFIX + entry["id"]), None),
            "same_provider_terminals": [str(t.get("id") or "") for t in same_provider],
        }
        item["installed"] = bool(item["path"])
        out.append(item)
    # 目录外手工接入的通用 CLI（custom-*）：它们只在 generic_providers.json 里，
    # 不出现在 _CATALOG 中。不补这一段，网页端就只能看见、无法编辑/删除。
    known = {str(e.get("id") or "") for e in _CATALOG}
    for gid, cfgp in generic_by_id.items():
        if gid in known:
            continue
        mine = [t for t in terminals if t.get("generic_id") == gid or t.get("id") == TERMINAL_PREFIX + gid]
        path = str(cfgp.get("bin_resolved") or cfgp.get("bin") or "")
        installed = bool(path and cli_usable(path))
        out.append({
            "id": gid,
            "name": str(cfgp.get("name") or gid),
            "desc": "目录外 CLI（通用通道）",
            "official": "",
            "provider": "",
            "supported": False,
            "can_generic": True,
            "generic_added": True,
            "generic_config": cfgp,
            "custom": True,
            "reason": "",
            "path": path,
            "installed": installed,
            "added": bool(mine),
            "terminals": [str(t.get("id") or "") for t in mine],
            "linked_terminal": next(
                (t for t in terminals if t.get("id") == TERMINAL_PREFIX + gid), None),
            "same_provider_terminals": [],
        })
    return {
        "catalog": out,
        "supported_count": sum(1 for x in out if x["supported"]),
        "installed_count": sum(1 for x in out if x["installed"]),
        "generic_count": len(generic_ids),
        "generic_error": generic_error,
        "bridges_path": str(BRIDGES_PATH),
        "restart_hint": "python tools/start_bridges.py --headless  （或在 RabbitAgents启动器 里点「启动桥服务」）",
    }


def _split_args(text: str) -> list[str]:
    """按空白切参数，支持双引号包裹（`"a b"` 算一个）。

    刻意不解析反斜杠转义：Windows 路径里的 `\\` 太常见，按转义处理只会切错。
    """
    out: list[str] = []
    buf: list[str] = []
    quote = False
    for ch in str(text or ""):
        if ch == '"':
            quote = not quote
        elif ch.isspace() and not quote:
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def add(entry_id: str, force: bool = False) -> dict:
    entry = next((x for x in _CATALOG if x["id"] == entry_id), None)
    if not entry:
        raise ValueError(f"目录里没有这个 Agent：{entry_id}")
    provider = entry.get("provider")
    if not provider or provider not in SUPPORTED_PROVIDERS:
        if entry.get("can_generic"):
            raise ValueError(f"「{entry['name']}」没有内置调用协议，请用通用通道接入"
                             f"（POST /api/agent-catalog/generic，带 bin / args）")
        raise ValueError(f"「{entry['name']}」接不了：{entry['desc']}（{entry['official']}）")
    cfg = _load()
    terminals = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    tid = TERMINAL_PREFIX + entry_id
    existing = next((t for t in terminals if t.get("id") == tid), None)
    if existing:
        return {"terminal": existing, "created": False, "hint": "该 Agent 已在 bridges.json，重启桥即可生效"}
    # 同 provider 的手工终端不算「这个目录项已接入」（id 不同），但再点一次接入
    # 就会多起一条桥：同一个 CLI 出现两个 Worker 抢任务。默认拦下，让用户明确选。
    duplicates = [str(t.get("id") or "") for t in terminals
                  if provider and str(t.get("provider") or "") == provider
                  and t.get("id") != tid]
    if duplicates and not force:
        return {
            "needs_confirm": True,
            "duplicates": duplicates,
            "hint": (f"bridges.json 里已有 {len(duplicates)} 条 {provider} 终端："
                     f"{'、'.join(duplicates)}。再接入会多起一条桥，同一 CLI 会有两个 Worker 抢任务。"
                     "若只是想让现有终端生效，直接点「重启桥」即可。"),
        }
    term = _terminal_for(entry)
    cfg["terminals"] = terminals + [term]
    _save(cfg)
    return {
        "terminal": term,
        "created": True,
        "duplicates": duplicates,
        "hint": ("已写入 bridges.json。点「重启桥」让全部终端重新注册；"
                 "或运行 `python tools/start_bridges.py --only " + tid + " --headless`。"),
        "command": f"python tools/start_bridges.py --only {tid} --headless",
        "installed": bool(_find_cli(entry)),
    }


def add_generic(entry_id: str, payload: dict) -> dict:
    """用通用通道接入一个没有内置协议的 CLI。

    写两处：`generic_providers.json`（桥怎么执行）+ `bridges.json`（平台起哪个终端）。
    顺序是先配置后终端 —— 反过来的话，启动器可能先拉到这个终端，而它读不到
    配置，表现为「桥起来了、平台显示在线、但一条任务也跑不成」。
    """
    entry = next((x for x in _CATALOG if x["id"] == entry_id), None)
    if not entry:
        raise ValueError(f"目录里没有这个 Agent：{entry_id}")
    if not entry.get("can_generic"):
        raise ValueError(f"「{entry['name']}」没有非交互执行入口：{entry['desc']}")

    payload = payload if isinstance(payload, dict) else {}
    args = payload.get("args")
    if isinstance(args, str):
        args = _split_args(args)
    if args is None:
        args = []
    gid = entry["id"]
    # 「改参数」只提交表单里有的字段；没提交的（cwd/env/notes）必须沿用旧值，
    # 否则保存一次就被静默清空。前端会把表单值全带上来，这里再兜一层。
    try:
        saved = _generic().load(gid)
    except ValueError:
        saved = {}
    def carry(key: str, default):
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
        old = saved.get(key)
        return default if old in (None, "") else old
    try:
        clean = _generic().save(gid, {
            "name": entry["name"],
            "bin": str(payload.get("bin") or entry.get("generic_bin") or entry.get("cli") or ""),
            "args": args,
            "prompt_via": payload.get("prompt_via") or "argv",
            "output": payload.get("output") or "text",
            "text_path": payload.get("text_path") if "text_path" in payload else (saved.get("text_path") or ""),
            "cwd": carry("cwd", ""),
            "env": carry("env", {}),
            "notes": carry("notes", ""),
        })
    except ValueError as exc:
        raise ValueError(f"通用通道配置不合法：{exc}") from exc
    resolved = _generic().resolve_bin(clean)

    cfg_bridges = _load()
    terminals = [t for t in (cfg_bridges.get("terminals") or []) if isinstance(t, dict)]
    tid = TERMINAL_PREFIX + gid
    old_term = next((t for t in terminals if t.get("id") == tid), {}) or {}
    term = {
        "id": tid,
        "provider": "generic",
        "generic_id": gid,
        "name": entry["name"],
        "concurrency": max(1, int(payload.get("concurrency") or old_term.get("concurrency") or 2)),
        "accept": str(payload.get("accept") or old_term.get("accept") or "read,write,exec"),
        "strengths": entry.get("strengths") or entry.get("desc") or "",
        "catalog_id": entry["id"],
    }
    created = not any(t.get("id") == tid for t in terminals)
    cfg_bridges["terminals"] = ([term if t.get("id") == tid else t for t in terminals]
                                if not created else terminals + [term])
    _save(cfg_bridges)

    hint = ("已写入通用通道配置。"
            + ("" if resolved else f"注意：找不到可执行文件「{clean['bin']}」，先装好它或把 bin 改成完整路径。")
            + f" 重启桥后生效：`python tools/start_bridges.py --only {tid} --headless`")
    return {
        "terminal": term,
        "config": clean,
        "resolved": resolved,
        "installed": bool(resolved),
        "created": created,
        "hint": hint,
        "command": f"python tools/start_bridges.py --only {tid} --headless",
        "config_path": str(_generic().PROVIDERS_PATH),
    }


CUSTOM_PREFIX = "custom-"


def add_custom_generic(bin_path: str, payload: dict | None = None, name: str = "") -> dict:
    """接入一个**目录外**的 CLI（启动器「手动填写可执行文件」探测成功后走这里）。

    与 add_generic 的区别只是没有目录条目：id 由可执行文件名生成（custom-<名>），
    同样先写 generic_providers.json、再写 bridges.json，桥按 provider=generic 拉起。
    """
    payload = dict(payload or {})
    bin_path = str(bin_path or payload.get("bin") or "").strip()
    if not bin_path:
        raise ValueError("缺少可执行文件（bin）")
    stem = Path(bin_path.replace("\\", "/")).name
    stem = re.sub(r"\.(exe|cmd|bat|ps1)$", "", stem, flags=re.IGNORECASE) or stem
    gid = CUSTOM_PREFIX + _slug(stem)
    display = str(name or payload.get("name") or stem).strip()[:60] or stem
    args = payload.get("args")
    if isinstance(args, str):
        args = _split_args(args)
    # 重复探测同一个 CLI（比如先写错参数、改完再写一次）不能把上次填的 cwd / env /
    # notes 洗掉 —— 与 add_generic 的「改参数」保持同一套语义。
    try:
        saved = _generic().load(gid)
    except ValueError:
        saved = {}

    def carry(key: str, default):
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
        old = saved.get(key)
        return default if old in (None, "") else old

    try:
        clean = _generic().save(gid, {
            "name": display,
            "bin": bin_path,
            "args": args if args is not None else (saved.get("args") or []),
            "prompt_via": payload.get("prompt_via") or saved.get("prompt_via") or "argv",
            "output": payload.get("output") or saved.get("output") or "text",
            "text_path": payload.get("text_path") if "text_path" in payload else (saved.get("text_path") or ""),
            "cwd": carry("cwd", ""),
            "env": carry("env", {}),
            "notes": carry("notes", "启动器手动探测接入（目录外 CLI）"),
        })
    except ValueError as exc:
        raise ValueError(f"通用通道配置不合法：{exc}") from exc
    resolved = _generic().resolve_bin(clean)
    cfg_bridges = _load()
    terminals = [t for t in (cfg_bridges.get("terminals") or []) if isinstance(t, dict)]
    tid = TERMINAL_PREFIX + gid
    old_term = next((t for t in terminals if t.get("id") == tid), {}) or {}
    term = {
        "id": tid,
        "provider": "generic",
        "generic_id": gid,
        "name": display,
        "concurrency": max(1, int(payload.get("concurrency") or old_term.get("concurrency") or 2)),
        "accept": str(payload.get("accept") or old_term.get("accept") or "read,write,exec"),
        "strengths": str(payload.get("strengths") or old_term.get("strengths") or "目录外终端 Agent（通用通道）"),
    }
    created = not old_term
    cfg_bridges["terminals"] = ([term if t.get("id") == tid else t for t in terminals]
                                if not created else terminals + [term])
    _save(cfg_bridges)
    return {
        "terminal": term, "config": clean, "resolved": resolved,
        "installed": bool(resolved), "created": created,
        "command": f"python tools/start_bridges.py --only {tid} --headless",
    }


def _slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "-", str(text or "").strip()).strip("-")
    return (s or "agent").lower()[:40]


def _catalog_id_for_provider(provider: str) -> str:
    return next((str(e["id"]) for e in _CATALOG
                 if str(e.get("provider") or "") == str(provider or "")), "")


def upsert_terminal_for_worker(name: str, provider: str, concurrency: int = 2,
                               accept: str = "read,write,exec", strengths: str = "") -> dict:
    """Agent 池新增/编辑时同步写 bridges.json。

    与「发现与接入」的区别：这里是从 Agent 侧发起的，必须让本地桥配置
    跟平台里的 Agent 一一对应，否则删了会复活、改了名字会留下旧卡。
    """
    name = str(name or "").strip()
    provider = str(provider or "").strip().lower()
    if not name:
        raise ValueError("name 必填")
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(f"provider 只支持：{', '.join(sorted(SUPPORTED_PROVIDERS))}")
    cfg = _load()
    terminals = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    catalog_id = _catalog_id_for_provider(provider)
    target = next((t for t in terminals
                   if str(t.get("name") or "").strip() == name
                   and str(t.get("provider") or "").strip().lower() == provider), None)
    if target is not None:
        target["concurrency"] = max(1, min(64, int(concurrency or 2)))
        target["accept"] = accept or "read,write,exec"
        target["strengths"] = strengths or ""
        if catalog_id:
            target["catalog_id"] = catalog_id
        _save(cfg)
        return {"created": False, "updated": True, "id": str(target.get("id") or "")}

    base_id = f"agent-{_slug(name)}-{provider}"
    tid = base_id
    n = 2
    while any(str(t.get("id") or "") == tid for t in terminals):
        tid = f"{base_id}-{n}"
        n += 1
    terminals.append({
        "id": tid, "provider": provider, "name": name,
        "concurrency": max(1, min(64, int(concurrency or 2))),
        "accept": accept or "read,write,exec",
        "strengths": strengths or "",
        **({"catalog_id": catalog_id} if catalog_id else {}),
    })
    cfg["terminals"] = terminals
    _save(cfg)
    return {"created": True, "updated": False, "id": tid}


def remove_terminal_by_worker(name: str, endpoint: str = "") -> dict:
    """删除 Agent 时同步移除 bridges.json 里的终端配置。

    只删 agents/workers 表不够：桥看护进程还按照旧 bridges.json 重启终端，
    一重启就重新注册，界面上表现为「删了又活」。这里按 (provider, name) 匹配，
    避免两个同名但 provider 不同的终端被误删。
    """
    target_name = str(name or "").strip()
    provider = ""
    if "://" in str(endpoint or ""):
        provider = str(endpoint).split("://", 1)[1].split("/", 1)[0].strip().lower()
    if not target_name and not provider:
        return {"removed": False}
    try:
        cfg = _load()
    except ValueError:
        return {"removed": False}
    terminals = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    kept: list[dict] = []
    dropped: list[dict] = []
    for term in terminals:
        same_name = str(term.get("name") or "").strip() == target_name
        same_provider = bool(provider) and str(term.get("provider") or "").strip().lower() == provider
        if (same_name and same_provider) or (same_name and not provider and not term.get("provider")):
            dropped.append(term)
        else:
            kept.append(term)
    if not dropped:
        return {"removed": False}
    cfg["terminals"] = kept
    _save(cfg)
    return {"removed": True, "ids": [str(t.get("id") or "") for t in dropped]}


def remove(entry_id: str) -> dict:
    entry_id = str(entry_id or "").strip()
    entry = next((x for x in _CATALOG if x["id"] == entry_id), None)
    if not entry and not entry_id.startswith(CUSTOM_PREFIX):
        raise ValueError(f"目录里没有这个 Agent：{entry_id}")
    # 目录外接入（custom-xxx）没有目录条目，但它在 bridges.json 与
    # generic_providers.json 里都是实体 —— 只认目录就会「接得进、删不掉」。
    cfg = _load()
    terminals = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    tid = TERMINAL_PREFIX + entry_id
    kept = [t for t in terminals if t.get("id") != tid]
    dropped = next((t for t in terminals if t.get("id") == tid), None) or {}
    has_term = len(kept) != len(terminals)
    if has_term:
        cfg["terminals"] = kept
        _save(cfg)
    # 通用通道的接入项同时把配置清掉，否则重加时留着上次填错的参数，
    # 让人以为「改了没生效」。bridges.json 里没终端但配置还在（半途失败留下的
    # 孤儿）也一并清掉，否则 UI 永远显示「已接入」却删不掉。
    generic_removed = False
    if dropped.get("provider") == "generic" or not has_term:
        try:
            generic_removed = _generic().remove(str(dropped.get("generic_id") or entry_id))
        except Exception:  # noqa: BLE001 - 配置坏了不影响移除终端
            generic_removed = False
    if not has_term and not generic_removed:
        return {"removed": False, "hint": "bridges.json 里没有这个接入项"}
    return {
        "removed": True, "id": tid, "generic_removed": generic_removed,
        "hint": ("已移除" + ("（含遗留的通用通道配置）" if not has_term else "")
                 + "；重启桥后 Agent 池里的对应终端会转为离线"),
    }


def _active_task_count() -> int:
    try:
        rows = db.q("SELECT COUNT(*) AS n FROM tasks "
                    "WHERE status IN ('Assigned','Running','Retrying','Waiting Approval')")
        return int(rows[0]["n"]) if rows else 0
    except Exception:  # noqa: BLE001 - 库没就绪不该让重启接口 500
        return 0


def restart_bridges(force: bool = False) -> dict:
    """把 bridges.json 里的终端全部重新注册：先停桥，再拉起看护进程。

    为什么是「全停 + 全起」而不是只热插新增的一条：
    `start_bridges.py` 一启动就写 `data/bridges.pid`，同时存在两个看护进程
    会互相覆盖 pidfile，`stop_all.py` 只能看到最后写的那个 —— 残留的桥就再也停不掉。
    所以整体重启才是确定行为。

    安全边界（与「不代下载/不代安装」同一条线）：
    - 只执行仓库内 `stop_all.py --bridges` / `start_bridges.py --headless --no-autostart`
    - argv 全是固定字符串，**没有任何用户输入进入命令行**，shell=False、cwd 固定
    - `--bridges` 只杀看护进程树，绝不碰平台进程（见 stop_all.main）
    - 有在飞任务时默认拒绝，需前端确认后带 force 再来
    """
    cfg = _load()
    terms = [t for t in (cfg.get("terminals") or []) if isinstance(t, dict)]
    if not terms:
        return {"started": False, "hint": "bridges.json 里没有终端，先接入一个再重启桥"}
    active = _active_task_count()
    if active and not force:
        return {
            "needs_confirm": True, "active_tasks": active,
            "hint": (f"还有 {active} 个任务在执行/待派。停桥会让它们的回报丢失，"
                     "只能等租约到期由平台回收。确认现在重启？"),
        }
    had_supervisor = PID_FILE.exists()
    try:
        stop = subprocess.run(
            [sys.executable, str(STOP_SCRIPT), "--bridges"],
            cwd=str(ROOT), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=20,
        )
        stopped = stop.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"started": False, "stopped": False,
                "hint": f"停桥失败（{type(exc).__name__}），未启动新桥，原状态保留"}
    if had_supervisor and not stopped:
        return {"started": False, "stopped": False,
                "hint": f"停桥退出码 {stop.returncode}，未启动新桥以避免双看护进程冲突"}

    log = ROOT / "data" / "logs" / "bridge-restart.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        fh = log.open("a", encoding="utf-8")
    except OSError as exc:
        return {"started": False, "stopped": stopped, "hint": f"打不开桥日志：{exc}"}
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(START_SCRIPT), "--headless", "--no-autostart"],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
            close_fds=True, creationflags=flags,
        )
    except OSError as exc:
        return {"started": False, "stopped": stopped, "hint": f"启动桥失败：{exc}"}
    finally:
        fh.close()
    try:
        db.audit("operator", "bridge.restart", "bridges",
                 {"terminals": len(terms), "active_tasks": active, "pid": proc.pid})
    except Exception:  # noqa: BLE001 - 审计失败不该否定已完成的重启
        pass
    return {
        "started": True, "stopped": stopped, "pid": proc.pid,
        "terminals": len(terms), "had_supervisor": had_supervisor,
        "hint": (f"已按 bridges.json 重启 {len(terms)} 条桥（看护 PID {proc.pid}）。"
                 "等几秒桥会自己重新注册进 Agent 池；日志 data/logs/bridge-restart.log"),
    }
