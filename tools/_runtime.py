"""零依赖运行时工具：.env、平台地址、免代理 HTTP、进程存活/树杀、CLI argv 定型。

为什么单独一个模块
------------------
`tools/probe_protocol.py` 只需要「把 .cmd shim 拆成 argv」这一件小事，此前却
`from tools import bridge_agent`，把 3000+ 行的桥模块（以及它依赖的
`concurrent.futures` 等标准库）一起拖进来。打包成 `RabbitAgents启动器.exe` 时
这些模块被排除在 PYZ 之外、只能运行时动态加载，于是探测按钮直接
`ModuleNotFoundError: No module named 'concurrent'`。

这里只放**纯标准库、无项目内依赖**的小工具：任何脚本（探针、启动器、桥、停止
脚本）都能安全导入，而不会互相牵出业务逻辑。边界：不发网络请求（除 opener
工厂）、不读写项目数据、不启动子进程（除显式 kill_tree 清理）。

约定：本模块**不得**导入 backend.* 或 tools.bridge_agent 等任何项目内模块。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"

# Windows 上 Popen/run 默认会弹控制台窗口；启动器本身是无窗口 exe，
# 每个子进程闪一下黑框在观感上就是「程序坏了」。
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


# ---------------------------------------------------------------- .env
def load_dotenv(env_path: "Path | str | None" = None,
                override: bool = False) -> dict[str, str]:
    """读取 .env 并注入 os.environ。

    不覆盖已有环境变量（`override=False`）：父进程/命令行显式给的値优先，
    这与桥、预检、平台三处的既有语义一致。返回解析到的原始键值（不管是否
    真的写入了 os.environ），供调用方自己再判断。
    """
    path = Path(env_path) if env_path else ROOT / ".env"
    values: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in raw.splitlines():
        if not line or line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip().strip('"').strip("'")
        values[key] = value
        if override or key not in os.environ:
            os.environ[key] = value
    return values


# ---------------------------------------------------------------- 平台地址
def _read_bridges_platform(bridges_path: "Path | None" = None) -> str:
    path = Path(bridges_path) if bridges_path else ROOT / "bridges.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("platform") or "").strip()


def platform_url(cli_arg: str = "", bridges_path: "Path | None" = None) -> str:
    """统一的平台地址解析，五处入口共用。

    优先级：显式参数 > RABBIT_BASE_URL > bridges.json["platform"] >
    RABBIT_HOST/RABBIT_PORT > 127.0.0.1:8000。

    为什么必须统一：桥把结果回报给哪个地址，和启动器/停止脚本去找哪个端口，
    必须是同一个答案。只改端口启动时（-—port 8123）过去会出现「平台在 8123、
    桥却仍报给 8000」的分裂。
    """
    for cand in (cli_arg, os.environ.get("RABBIT_BASE_URL", ""),
                 _read_bridges_platform(bridges_path)):
        url = str(cand or "").strip().rstrip("/")
        if url:
            return url if "://" in url else "http://" + url
    host = str(os.environ.get("RABBIT_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST
    try:
        port = int(str(os.environ.get("RABBIT_PORT") or DEFAULT_PORT).strip())
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    if host in ("0.0.0.0", "::", "[::]"):
        # 监听通配地址时，客户端要连回环地址（URL 里写 0.0.0.0 在 Windows 打不开）。
        host = DEFAULT_HOST
    return f"http://{host}:{port}"


def http_opener() -> urllib.request.OpenerDirector:
    """本机回环请求一律绕过系统代理。

    WorkBuddy 之类工具会往 HTTP_PROXY 塞自己的服务代理：即使有 NO_PROXY，
    每次也多花 80ms；没有 NO_PROXY 的机器上更会被劫持成 502，表现为
    「平台明明在跑，界面却说离线」。
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- 进程
def pid_alive(pid: int) -> bool:
    """PID 是否还活着。不做进程名/命令行匹配，避免误判别的进程。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok and code.value == 259)  # STILL_ACTIVE
    except Exception:  # noqa: BLE001 - 查不到就当已退出，别把清理逻辑卡住
        return False


def kill_tree(pid: int, timeout: float = 5.0) -> None:
    """收掉整棵进程树（尽力而为，永不抛异常）。

    为什么必须 /T：npm shim 下真正干活的是 `node` 子进程，只杀外层 `cmd`
    会把它留成孤儿 —— 孤儿继续占着 Worker 名额领任务，界面上就是「桥停了
    但 Agent 还在跑」。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0 or not pid_alive(pid):
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=max(1.0, float(timeout)),
                creationflags=CREATE_NO_WINDOW,
            )
            return
        try:
            os.killpg(os.getpgid(pid), 15)
        except (OSError, AttributeError):
            os.kill(pid, 15)
    except Exception:  # noqa: BLE001 - 清理失败不该盖掉调用方的原始错误
        return


# ---------------------------------------------------------------- CLI argv
# shim 里的 Node 入口：npm 与 pi 自带启动器都写成 "%~dp0<相对路径>.js"，
# 少数生成器写成 %dp0%，pnpm 用 %basedir%。三种都认。
_SHIM_ENTRY_RE = re.compile(r"%(?:~dp0|dp0%|dp0|basedir%)([^\"'\r\n\t ;|&<>]*)",
                            re.IGNORECASE)
# 带引号的形式允许空格（装在 "C:\Program Files\..." 下的 shim 就是这样）。
_SHIM_QUOTED_ENTRY_RE = re.compile(r'"%(?:~dp0|dp0%|dp0|basedir%)([^"\r\n]+)"',
                                   re.IGNORECASE)
_SHIM_NODE_RE = re.compile(r"SET\s+\"?node=(?P<v>[^\"\r\n]+)\"?", re.IGNORECASE)


def shim_entry_argv(bin_: str) -> list[str]:
    """把 .cmd/.bat shim 还原成 `node <入口.js>` / `<入口.exe>` 直调。

    为什么必须绕开 cmd.exe（2026-11-09 实测）
    ----------------------------------------
    `cmd /c 某.cmd -p "提示词"` 这条路上，提示词还要过 cmd.exe 一遍解析，
    而 cmd **不认跨行参数**：字符串里的换行被当作命令结束，后面的内容直接丢。
    桥的提示词第二行就是空行，于是外部 Agent 只收到第一行，项目/授权范围/
    验收标准全部丢失 —— 表现是 Agent 回一句「不知道要做什么」。

    直接 `node <入口.js> [...]` 让参数原样进 CreateProcess，不经过 shell，
    换行、引号、`&` `|` `^` `(` `)` 都不再有特殊含义。

    只有「shim 是真实文件 + 入口文件存在 + 找得到 node（或 exe 入口）」同时
    成立才返回直调 argv；任何一条不成立都返回 [] 让调用方回落 cmd /c ——
    解析失败绝不能变成「CLI 起不来」。
    """
    if os.name != "nt" or not str(bin_).lower().endswith((".cmd", ".bat")):
        return []
    shim = Path(bin_)
    try:
        if not shim.is_file():
            return []
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    refs: list[str] = []
    for match in _SHIM_QUOTED_ENTRY_RE.finditer(text):
        refs.append(match.group(1))
    for match in _SHIM_ENTRY_RE.finditer(text):
        refs.append(match.group(1))

    def entry_of(raw: str) -> Path:
        rel = raw.strip().strip('"').lstrip("\\/")
        return shim.parent / rel.replace("\\", "/")

    # 先认原生 .exe 入口：新版 Claude Code 的 .cmd 直接指向 claude.exe。
    # 这类 shim 不需要 node，更不该套 cmd /c —— 直调 exe 能把命令行上限
    # 从 cmd.exe 的 8191 提到 CreateProcess 的 32767，也顺带消掉二次解析。
    # 必须放在下面 node 检查之前：exe shim 里根本没有 SET node=。
    for raw in refs:
        rel = raw.strip().strip('"').lstrip("\\/")
        if not rel.lower().endswith(".exe"):
            continue
        if os.path.basename(rel.replace("\\", "/")).lower() == "node.exe":
            continue
        entry = entry_of(raw)
        try:
            if entry.is_file():
                return [str(entry)]
        except OSError:
            continue

    node = ""
    m = _SHIM_NODE_RE.search(text)
    if m:
        cand = m.group("v").strip()
        # shim 里既可能写死绝对路径，也可能就是 `node` 本身（pi.cmd 是后者）
        node = cand if os.path.isabs(cand) and Path(cand).is_file() else ""
    node = node or shutil.which("node") or ""
    if not node:
        return []
    for raw in refs:
        rel = raw.strip().strip('"').lstrip("\\/")
        if not rel.lower().endswith((".js", ".cjs", ".mjs")):
            continue
        entry = entry_of(raw)
        try:
            if entry.is_file():
                return [node, str(entry)]
        except OSError:
            continue
    return []


def cli_argv(bin_: str) -> list[str]:
    """把要执行的 CLI 定型成 argv（shim 直调优先，其次 cmd /c 包一层）。

    npm shim 直接进 subprocess 参数列表在不同 Python/Node 组合下行为不一致，
    所以拆不出来时仍回落 `cmd /c`：确定性优先于少一层 shell。
    """
    if os.name == "nt" and str(bin_).lower().endswith((".cmd", ".bat")):
        direct = shim_entry_argv(bin_)
        if direct:
            return direct
        return ["cmd", "/c", bin_]
    return [bin_]
