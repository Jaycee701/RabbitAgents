#!/usr/bin/env python3
"""一键启动 / 守护所有终端桥 —— 面向最终用户的交互入口。

为什么不是「起完就退出」
------------------------
早期版本只是把四个桥的子进程拉起来就 return，用户双击完窗口一关，
桥就跟着死了；就算不关，某个终端崩了也没人知道、更不会重启。
发布出去的话，用户看到的现象是「Agent 池里四个终端过一会儿全变离线」，
而他什么都没做错。

所以这里做成一个**常驻看护进程**：
  1. 交互式预检（Python/平台可达/每个终端 CLI 是否装了、登了）
  2. 按 bridges.json 拉起所有桥
  3. 每隔几秒检查子进程，挂了自动重启（带退避，避免疯狂重启刷日志）
  4. 单键操作：r 重启某个 / s 看状态 / q 退出
  5. Ctrl+C 或 q 退出时，把所有子进程一并收掉

界面刻意做成「终端仪表盘」而不是后台服务：这套工具的用户是安全工程师，
他们习惯看得见进程、随时能停。真要无人值守，看 --headless。

用法
----
    python tools/start_bridges.py                 # 交互式看护（推荐，双击 start-bridges.bat）
    python tools/start_bridges.py --headless      # 无界面常驻（日志写文件）
    python tools/start_bridges.py --check         # 只做预检，不启动
    python tools/start_bridges.py --only dsh-exe,pi-res
    python tools/start_bridges.py --dry-run       # 只打印将执行的命令
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

try:  # 作为包导入（tests: from tools import start_bridges）
    from . import generic_provider
    from . import _runtime as _rt
except ImportError:  # 作为脚本运行（python tools/start_bridges.py）
    import generic_provider  # type: ignore[no-redef]
    import _runtime as _rt  # type: ignore[no-redef]

# Windows 控制台默认 GBK：中文提示能打，但 ✓ 这类符号会直接抛
# UnicodeEncodeError —— 而它在「启动第 N 个桥」的循环里，一崩就把
# 后面的终端全掐死（曾经表现为「四个终端只有 dsh 上线」）。
# 统一走 UTF-8 + errors=replace：宁可显示成 ?，也不能让启动器挂掉。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_project_dotenv() -> None:
    """和 bridge_agent 同一份本地配置：Agent 池填的 CLI 路径要先被预检看到。"""
    path = ROOT / ".env"
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$", raw)
            if not m:
                continue
            key, value = m.group(1), m.group(2).strip().strip('"').strip("'")
            if key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_project_dotenv()
BRIDGES = ROOT / "bridges.json"
# 运行时数据目录：默认项目 data/；启动器在项目目录不可写时用 RABBIT_DATA_DIR
# 指到用户目录。平台（backend.config）读同一个变量 —— 两边必须一致，
# 否则 pidfile / 日志 / 数据库各写各的，stop_all 找不到进程。
DATA_DIR = Path(os.environ.get("RABBIT_DATA_DIR") or (ROOT / "data"))
LOG_DIR = DATA_DIR / "logs"
# 看护进程 PID 文件：headless/silent 启动没有窗口按键，stop_all.py 靠它
# 定向停止（只杀我们自己写的 PID，绝不按进程名批量杀）。
PID_FILE = DATA_DIR / "bridges.pid"

# 本地请求一律绕过系统代理：WorkBuddy 会往 HTTP_PROXY 塞自己的服务代理，
# 不绕过的话连本机端口都会被劫持（见 bridge_agent.clean_env 的同款说明）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# bridges.json 终端字段 → 桥命令行参数的映射。
# 2026-11-12 起不再有 affinity / skills：平台不给 Agent 打技能标签，
# 分工由主 Agent 读 strengths 自然语言描述自行研判。
FIELD_FLAGS = {
    "accept": "--accept",
    "strengths": "--strengths",
    "dsh_bin": "--dsh-bin",
    "cb_bin": "--cb-bin",
    "cb_tools": "--cb-tools",
    "cb_port": "--cb-port",
    "claude_tools": "--claude-tools",
    "claude_model": "--claude-model",
    "claude_session": "--claude-session",
    "claude_bin": "--claude-bin",
    "pi_bin": "--pi-bin",
    "pi_model": "--pi-model",
    "pi_tools": "--pi-tools",
    "codex_bin": "--codex-bin",
    "codex_sandbox": "--codex-sandbox",
    "codex_session": "--codex-session",
    "gemini_bin": "--gemini-bin",
    "gemini_model": "--gemini-model",
    "gemini_approval": "--gemini-approval",
    "gemini_session": "--gemini-session",
    "generic_id": "--generic-id",
    "session_mode": "--session-mode",
    "idle_timeout": "--idle-timeout",
    # 以下是预检认识、但以前没传给桥的字段 —— 用户在 bridges.json 里配了
    # dsh_exe / codex_model 也白配，因为 build_command 根本不带这些参数。
    "dsh_exe": "--dsh-exe",
    "dsh_mode": "--dsh-mode",
    "dsh_cli_js": "--dsh-cli-js",
    "dsh_json": "--dsh-json",
    "dsh_permission": "--dsh-permission",
    "max_turns": "--max-turns",
}
BOOL_FLAGS = {"pi_no_session": "--pi-no-session", "claude_ask": "--claude-ask"}

# provider → 预检时用来确认 CLI 存在的可执行名
PROVIDER_CLI = {"dsh": "dsh", "codebuddy": "codebuddy", "claude": "claude", "pi": "pi",
                "codex": "codex", "gemini": "gemini"}
# 与 Agent 池「API 配置 → 本地路径」一一对应；预检和 bridge_agent 必须同一套口径
CLI_PATH_ENV = {p: f"RABBIT_CLI_{p.upper()}" for p in PROVIDER_CLI}

# WorkBuddy 的 CLI 装在桌面版安装目录里，且本机路径含中文（E:\软件\WorkBuddy），
# 所以候选路径必须放在 Python 里探测 —— 与 tools/msgs.py 的 CB_CANDIDATES 同源。
CB_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "WorkBuddy"
    / "resources" / "app.asar.unpacked" / "cli" / "bin" / "codebuddy",
    Path(r"C:\Program Files\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
    Path(r"E:\软件\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
]


def _find_codebuddy() -> str:
    """找 WorkBuddy 桌面版内置的 codebuddy CLI。

    候选顺序交给 backend.catalog（与 Agent 池扫描/启动器同一份清单）：
    它读卸载注册表拿到真实安装根目录，跨盘符也找得到。下面的写死路径
    只作为 catalog 不可用时的兜底。
    """
    try:
        from backend import catalog as _catalog

        path = _catalog.scan_provider("codebuddy").get("path") or ""
        if path:
            return str(path)
    except Exception:  # noqa: BLE001 - 探测失败不该拦住预检
        pass
    found = shutil.which("codebuddy.cmd") or shutil.which("codebuddy")
    if found:
        return found
    for cand in CB_CANDIDATES:
        if cand.is_file():
            return str(cand)
    return ""


def _generic_bin(generic_id: str) -> str:
    """generic 终端的可执行文件路径。

    配置坏了不抛异常：预检的职责是「告诉你哪里不对」，不是把启动器打断。
    真正的强校验在 bridge_agent 启动时（那边会拒绝启动并说清原因）。
    """
    if not generic_id:
        return ""
    try:
        return generic_provider.resolve_bin(generic_provider.load(generic_id))
    except ValueError:
        return ""

# 自动重启的退避序列（秒）。连续崩溃时逐级拉长，避免把日志刷爆。
BACKOFF = (3, 8, 20, 45, 60)

GREEN, RED, YELLOW, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m")


def _color_ok() -> bool:
    """Windows 10+ 的 conhost 支持 ANSI，但老版本和无 TTY 时不支持。"""
    if os.environ.get("NO_COLOR"):
        return False
    if os.name != "nt":
        return sys.stdout.isatty()
    return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM")
                or sys.stdout.isatty())


USE_COLOR = _color_ok()
# 行尾清除序列：短行覆盖长行时擦掉残影（render 重画用）。
# 无 TTY（重定向到文件/管道）时不发 ANSI 转义。
CLEAR_EOL = "\033[K" if sys.stdout.isatty() else ""


def c(text: str, color: str) -> str:
    return f"{color}{text}{RESET}" if USE_COLOR else text


# ---------------- 配置与命令 ----------------
def load_config() -> dict:
    try:
        return json.loads(BRIDGES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"{c('[x]', RED)} 找不到 {BRIDGES}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{c('[x]', RED)} {BRIDGES.name} 不是合法 JSON：{exc}")


def term_key(t: dict) -> tuple[str, str]:
    return (str(t.get("provider") or ""), str(t.get("name") or t.get("id") or ""))


def dedupe_terms(raw: list[dict], only: set[str] | None = None) -> list[dict]:
    """按 (provider, name) 去重；同名终端会造成两个 Worker 抢同一队列。"""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for t in raw or []:
        key = term_key(t)
        if key in seen:
            print(c(f"  [!] 跳过重复终端：{key[1]}（provider={key[0]}）", YELLOW))
            continue
        seen.add(key)
        if not only or str(t.get("id") or t.get("provider")) in only:
            out.append(t)
    return out


def sync_removed_terms(bridges: list["Bridge"]) -> list[str]:
    """看护运行中若 bridges.json 删了终端，停掉对应进程并从看护列表移除。

    否则用户在 Agent 池删掉一个 Agent 后，旧桥进程仍在内存里，崩了还会被重启、
    重新注册 —— 表现就是「删了又显示在线」。新增终端仍走重启桥，不在热同步范围。
    """
    try:
        cfg = load_config()
    except SystemExit:
        return []
    desired = {term_key(t) for t in dedupe_terms(cfg.get("terminals") or [])}
    removed: list[str] = []
    for b in list(bridges):
        if term_key(b.term) not in desired:
            removed.append(b.name)
            b.stop()
            bridges.remove(b)
    if removed:
        print(c(f"\n  [!] 配置中已删除：{', '.join(removed)}；已停止对应桥", YELLOW))
    return removed


def build_command(term: dict, python: str, timeout: int, platform: str = "") -> list[str]:
    provider = str(term.get("provider") or "").strip()
    if not provider:
        raise ValueError(f"终端 {term.get('id')} 缺 provider")
    cmd = [python, "-u", str(ROOT / "tools" / "bridge_agent.py"),
           "--provider", provider,
           "--name", str(term.get("name") or ""),
           "--concurrency", str(int(term.get("concurrency") or 1)),
           "--timeout", str(timeout)]
    # 平台地址必须传给桥：监听端口改过（--port 8123）时，以前桥仍向 8000 回报，
    # 表现为「平台在跑、终端却一直离线」。
    if str(platform or "").strip():
        cmd += ["--base", str(platform).strip().rstrip("/")]
    for key, flag in FIELD_FLAGS.items():
        value = term.get(key)
        if value not in (None, ""):
            cmd += [flag, str(value)]
    for key, flag in BOOL_FLAGS.items():
        if term.get(key):
            cmd.append(flag)
    return [part for part in cmd if part != ""]


# ---------------- 预检 ----------------
def _http(url: str, timeout: float = 4.0) -> tuple[int, str]:
    try:
        with _OPENER.open(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def worker_status(platform: str) -> dict[str, dict]:
    """从平台拉 Worker 真实现状，按 name 建索引。

    这是「在线」的唯一可信来源：Worker 由 bridge_agent 启动后注册，
    平台侧 sweep_stale() 会按心跳超时把它们标 offline。进程活着但没注册 /
    心跳掉了，都不能算在线。拉不到就返回空字典（面板会显示「未注册」，
    比假装 6/6 在线诚实得多）。
    """
    try:
        code, body = _http(f"{platform}/api/workers", timeout=3)
    except Exception:  # noqa: BLE001 - 网络抖动不该让看护循环挂掉
        return {}
    if code != 200:
        return {}
    try:
        rows = json.loads(body).get("workers") or []
    except (ValueError, AttributeError):
        return {}
    return {str(r.get("name") or ""): r for r in rows if isinstance(r, dict)}


def preflight(cfg: dict, terms: list[dict], platform: str) -> list[dict]:
    """跑一遍「能不能起来」的检查，返回每项的 {ok, label, detail, hint}。

    这里不调模型、不产生任何费用：只查平台 HTTP 与 CLI 可执行文件是否存在。
    真正的登录态由 check_ready.py 负责（那个会真跑一次 CLI，有成本）。
    """
    rows: list[dict] = []

    # Python 版本（桥依赖 3.10+ 的语法）
    v = sys.version_info
    ok_py = v >= (3, 10)
    rows.append({"ok": ok_py, "label": "Python",
                 "detail": f"{v.major}.{v.minor}.{v.micro}",
                 "hint": "" if ok_py else "需要 Python 3.10 或更高版本"})

    # 平台可达
    code, body = _http(f"{platform}/api/health")
    ok_platform = False
    if code == 200:
        try:
            ok_platform = bool(json.loads(body).get("ok"))
        except (ValueError, AttributeError):
            # 老口径兜底：紧凑/带空格的 JSON 都能认，别因为格式差异误判没起
            ok_platform = '"ok":true' in body.replace(" ", "").lower()
    rows.append({"ok": ok_platform, "label": "平台",
                 "detail": platform if ok_platform else f"连不上（{code or body[:40]}）",
                 "hint": "" if ok_platform else "先启动平台：双击 RabbitAgents启动器.exe（或 python run.py）"})

    # 每个终端的 CLI 是否装了
    for term in terms:
        provider = str(term.get("provider") or "")
        # codebuddy 的路径字段叫 cb_bin（对应 --cb-bin），其余是 <provider>_bin
        bin_override = str(term.get(f"{provider}_bin") or term.get("cb_bin") or "").strip()
        env_path = (os.environ.get(CLI_PATH_ENV.get(provider, "")) or "").strip()
        # 显式配置优先；路径必须真实存在，否则别拿一个不存在的字符串骗过预检
        cli = ""
        for candidate in (bin_override, env_path):
            if candidate and Path(candidate).is_file():
                cli = candidate
                break
        if not cli:
            cli = shutil.which(PROVIDER_CLI.get(provider, provider))
        if not cli and provider == "generic":
            # generic 没有固定可执行名：从 generic_providers.json 里那条配置取 bin。
            cli = _generic_bin(str(term.get("generic_id") or ""))
        if not cli and provider == "codebuddy":
            cli = _find_codebuddy()
        if not cli and provider == "pi":
            cand = Path.home() / ".pi" / "agent" / "bin" / "pi.cmd"
            cli = str(cand) if cand.is_file() else ""
        if not cli and provider == "dsh":
            # dsh 有两条路：PATH 上的 npm CLI，或桌面运行时（exe + asar 里的 cli.js）。
            # 只查 PATH 会把「装了桌面版但没配 PATH」误判成没装。
            exe = str(term.get("dsh_exe") or "").strip()
            if exe and Path(exe).is_file():
                cli = exe
            else:
                for cand in (Path(r"D:\dsh\DeepSeek Harness.exe"),
                             Path(os.environ.get("LOCALAPPDATA", "")) / "Programs"
                             / "DeepSeek Harness" / "DeepSeek Harness.exe"):
                    if cand.is_file():
                        cli = str(cand)
                        break
        label = str(term.get("name") or term.get("id"))
        rows.append({"ok": bool(cli), "label": label,
                     "detail": cli or f"找不到 {PROVIDER_CLI.get(provider, provider)} 命令",
                     "hint": "" if cli else (
                         f"generic_providers.json 里 {term.get('generic_id') or '（未填 generic_id）'}"
                         f" 的 bin 找不到；装好该 CLI 或把 bin 写成完整路径"
                         if provider == "generic" else
                         f"安装该 CLI；或在 Agent 池该 Agent 的「API 配置 → 本地路径」填完整路径"
                         f"（等价于 bridges.json 的 {provider}_bin）")})
    return rows


def print_preflight(rows: list[dict]) -> bool:
    print()
    print(c("  启动前检查", BOLD))
    print(c("  " + "-" * 58, DIM) + CLEAR_EOL)
    for row in rows:
        mark = c(" OK ", GREEN) if row["ok"] else c(" !! ", YELLOW)
        print(f"  [{mark}] {row['label']:<22}{c(row['detail'][:60], DIM)}")
        if not row["ok"] and row.get("hint"):
            print(f"          {c('→ ' + row['hint'], YELLOW)}")
    return all(row["ok"] for row in rows)


# ---------------- 看护 ----------------
class Bridge:
    """一条桥的运行状态。"""

    def __init__(self, term: dict, cmd: list[str], timeout: int, no_window: bool = False):
        self.term = term
        self.cmd = cmd
        self.timeout = timeout
        # headless 启动时子进程不能再开控制台窗口：API 的重启桥走 DETACHED_PROCESS，
        # 子进程没有可继承的窗口，Windows 会为每条桥新开一个黑框（2026-11-13 实测）。
        self.no_window = no_window
        self.proc: subprocess.Popen | None = None
        self.started_at = 0.0
        self.restarts = 0
        self.next_start = 0.0        # 退避：到这个时刻才允许重启
        self.last_exit = ""
        self._death_noted = False    # 同一次死亡只记一次日志/退避
        self.log = None
        self.log_path = LOG_DIR / f"bridge-{term.get('id') or term.get('provider')}.log"

    @property
    def name(self) -> str:
        return str(self.term.get("name") or self.term.get("id") or "?")

    @property
    def alive(self) -> bool:
        """进程还活着 —— 注意这不等于「在平台上可用」。

        2026-12-03 以前面板把这一项显示成「在线」，结果对方机器上 dsh / pi
        的 CLI 根本找不到，桥进程却在（接到活才去找 CLI，或卡在轮询），
        面板照样报 6/6 在线 —— 一眼看去一切正常，实际一条任务都跑不成。
        真正的「在线」由 worker_status() 按 Worker 心跳判定，见 state_of()。
        """
        return self.proc is not None and self.proc.poll() is None

    def state_of(self, workers: dict[str, dict]) -> str:
        """返回带颜色的状态文字。进程存活 + Worker 心跳在线 = 真正可用。"""
        if not self.alive:
            label = "重启中" if time.time() < self.next_start else "已停止"
            return c(label, YELLOW if "重启中" in label else RED)
        row = workers.get(self.name)
        if not row:
            # 进程活着但平台没这个 Worker：可能还在注册，也可能 CLI 缺失导致
            # 启动阶段就退了又被看护拉起 —— 一律按「未注册」显示，绝不报在线
            return c("未注册", YELLOW)
        if str(row.get("status") or "") != "online":
            return c("心跳丢失", YELLOW)
        return c("在线", GREEN)

    def uptime(self) -> str:
        if not self.alive or not self.started_at:
            return "-"
        sec = int(time.time() - self.started_at)
        if sec < 60:
            return f"{sec}s"
        if sec < 3600:
            return f"{sec // 60}m{sec % 60:02d}s"
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"

    def start(self, env: dict) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        # 桥的日志同时进终端和文件：终端里看得见实时状态，文件里留档可回溯。
        # 不用 PIPE —— 没人读的话管道缓冲会写满，把桥卡死（这是真踩过的坑）。
        #
        # 重启路径（check() 退避后端 → start()）不会经过 stop()，直接覆盖
        # self.log 会让旧句柄失去引用、永不关闭。看护进程长跑时崩几次就泄漏几个 fd。
        if getattr(self, "log", None):
            try:
                self.log.close()
            except OSError:
                pass
        self.log = open(self.log_path, "a", encoding="utf-8", errors="replace")
        self.log.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} 启动 =====\n")
        self.log.flush()
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
            if self.no_window:
                flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(self.cmd, cwd=str(ROOT), env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT,
                                     creationflags=flags)
        self.started_at = time.time()

    def check(self, env: dict) -> str | None:
        """检查并驱动状态机。返回 'restarted' / 'died' / None。

        状态只有三种：活着 / 等退避 / 该起了。这个函数**负责把该起的起起来**，
        不要把「判断」和「启动」拆到两个地方做 —— 早期版本 check() 只设置
        next_start 就返回，主循环另外再判断一次是否 start，两处条件对不齐，
        结果桥被杀了却不重启（用户看到的是「终端莫名变离线，重启启动器才恢复」）。
        """
        if self.alive:
            # 稳定跑过 5 分钟就把退避计数清零：否则一个跑了几小时的桥偶发崩一次，
            # 下次重启仍按「第 5 次」的 60s 退避，像是永远在崩溃循环里。
            if (self.restarts and not self._death_noted
                    and (time.time() - float(getattr(self, "started_at", 0) or 0)) >= 300):
                self.restarts = 0
            return None
        if self.proc is None:
            # 还没起过（首轮或手动重置后）
            self.start(env)
            return "restarted"
        # 上一次启动的进程已退出
        if not self._death_noted:
            code = self.proc.returncode
            wait = BACKOFF[min(self.restarts, len(BACKOFF) - 1)]
            self.restarts += 1
            self.last_exit = f"exit {code}"
            self.next_start = time.time() + wait
            self._death_noted = True
            print(f"\n  {c('[!]', YELLOW)} {self.name} 退出（{self.last_exit}），"
                  f"{wait}s 后重启（第 {self.restarts} 次）｜日志 {self.log_path.name}")
            return "died"
        if time.time() < self.next_start:
            return None
        # 退避时间到 → 重新拉起
        self.start(env)
        self._death_noted = False
        print(f"  {c('[+]', GREEN)} {self.name} 已重新拉起")
        return "restarted"

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            # 先 taskkill /T 收掉整棵进程树：npm shim 下真正干活的是 node 子进程，
            # 只 terminate 外层 cmd 会把它留成孤儿，继续占着 Worker 名额。
            # 单独包一层：taskkill 不在 / 被安全软件拦时，仍要走到下面的
            # terminate/kill 兜底，不能因为一条命令失败就放弃停止。
            pid = getattr(self.proc, "pid", None)
            if os.name == "nt" and pid:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                    )
                except Exception:  # noqa: BLE001
                    pass
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    wait = getattr(self.proc, "wait", None)
                    if callable(wait):
                        wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    if self.proc.poll() is None:
                        self.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if getattr(self, "log", None):
            try:
                self.log.close()
            except Exception:  # noqa: BLE001
                pass


def render(cfg_platform: str, bridges: list[Bridge], platform_ok: bool,
           workers: dict[str, dict] | None = None) -> None:
    """重画仪表盘。不用清屏，把光标移回上次的起始行再覆盖 —— 用户往上翻还能看到历史。

    2026-12-03：在线数改为按 Worker 心跳判定，不再是「子进程还活着」。
    进程活着但平台没这个 Worker / 心跳丢失，一律不算在线 —— 这正是
    「预检报 dsh/pi 找不到，面板却显示 6/6 在线」那类假象的根治。

    2026-11-18：旧版本状态行比现在长（带 CLI 路径），短行覆盖时长行尾部会露出来，
    看起来就是「没对齐 / 时间和路径粘在一起」。每行打印后清到行尾，杜绝残影。
    """
    workers = workers or {}
    lines = 4 + len(bridges)
    if sys.stdout.isatty():
        sys.stdout.write(f"\033[{lines}A")
    online = sum(1 for b in bridges
                 if b.state_of(workers) == c("在线", GREEN))
    head = f"  RabbitAgents 终端桥  {online}/{len(bridges)} 已连接"
    print(c(head.ljust(58), BOLD) + CLEAR_EOL)
    print(c("  " + "-" * 58, DIM) + CLEAR_EOL)
    for b in bridges:
        state = b.state_of(workers)
        # 标记跟着状态走：在线实心绿，未注册/心跳丢失空心黄，停止红
        if state == c("在线", GREEN):
            mark = c("[●]", GREEN)
        elif state in (c("未注册", YELLOW), c("心跳丢失", YELLOW), c("重启中", YELLOW)):
            mark = c("[…]", YELLOW)
        else:
            mark = c("[×]", RED)
        name = b.name[:18]
        print(f"  {mark} {name:<19}{state:<16}{c('运行 ' + b.uptime(), DIM)}" + CLEAR_EOL)
    print(c("  " + "-" * 58, DIM) + CLEAR_EOL)
    plat = c(f"平台 {cfg_platform}", GREEN if platform_ok else RED)
    print(f"  {plat}   {c('r 重启全部   s 刷新   q 退出', DIM)}" + CLEAR_EOL)


def run_supervised(cfg: dict, bridges: list[Bridge], args) -> int:
    # 与 main() 同一个解析口径：--platform > bridges.json > RABBIT_BASE_URL > 默认。
    platform = str(_rt.platform_url(getattr(args, "platform", ""), BRIDGES)
                   or cfg.get("platform") or "http://127.0.0.1:8000")
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    for b in bridges:
        b.start(env)
    _write_pidfile(bridges)
    print()
    print(c("  已启动 " + str(len(bridges)) + " 条桥。日志在 data/logs/。Ctrl+C 或 q 退出。", DIM))
    print()

    last_platform_check = 0.0
    platform_ok = True
    workers: dict[str, dict] = {}
    try:
        while True:
            sync_removed_terms(bridges)
            for b in bridges:
                if b.check(env):
                    # 重启/重建后的 PID 与列表要同步落盘，否则 stop_all 拿着旧
                    # pid 文件去杀，会留下一批仍在领任务的孤儿桥。
                    _write_pidfile(bridges)
            now = time.time()
            if now - last_platform_check > 10:
                code, _ = _http(f"{platform}/api/health", timeout=3)
                platform_ok = code == 200
                # 和平台健康检查同一节拍拉 Worker 状态：面板「在线」按心跳算，
                # 不是按进程存活算。10s 一次足够跟上 20s 的心跳周期。
                workers = worker_status(platform)
                last_platform_check = now
            if sys.stdout.isatty():
                render(platform, bridges, platform_ok, workers)
            if _key_pressed():
                if os.name == "nt":
                    import msvcrt

                    # msvcrt.kbhit() 只探测有没有键；真正读键必须用 getwch()。
                    # 用 sys.stdin.read(1) 会阻塞到回车，整个看护循环（健康检查、
                    # 崩溃重启、界面刷新）都跟着卡死。
                    key = msvcrt.getwch().lower()
                else:
                    key = sys.stdin.read(1).lower()
                if key == "q":
                    break
                if key == "s":
                    # 立即刷新：以前这个键写在帮助里却没实现，按下去毫无反应。
                    last_platform_check = 0.0
                    continue
                if key == "r":
                    for b in bridges:
                        b.stop()
                        b.proc = None
                        b.restarts = 0
                        b.next_start = 0.0
                        b.start(env)
                    _write_pidfile(bridges)
                    print(c("  已重启全部桥", GREEN))
            time.sleep(1.0)
    except KeyboardInterrupt:
        print()
        print(c("  正在停止所有桥…", YELLOW))
    finally:
        for b in bridges:
            b.stop()
        _clear_pidfile()
        print(c("  已全部停止。", GREEN))
    return 0


def _pid_alive(pid: int) -> bool:
    """PID 是否存活（跨平台；Windows 不再 shell 到 tasklist 等几秒）。"""
    try:
        return _rt.pid_alive(pid)
    except Exception:  # noqa: BLE001 - 极端环境下退回 tasklist
        pass
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10,
            encoding="utf-8", errors="replace",
        ).stdout or ""
        return f'"{pid}"' in out
    except (OSError, subprocess.SubprocessError):
        return False


def _running_supervisor() -> int:
    """已在运行的看护进程 PID；0 表示没有。

    为什么要查：`start_bridges.py` 以前启动就写 pidfile，**从不问有没有别人在跑**。
    结果是任何入口（双击 bat、界面「重启桥」、快捷方式）多触发一次就多一套桥，
    两套看护进程各自拉起 5 条桥、抢同一个任务队列 —— 同一个任务被领两次，
    token 白烧一遍。更难受的是 pidfile 只存最后一个，`stop_all.py` 只能停一套，
    另一套彻底失联（catalog.py 的注释也警告过这个）。

    所以启动前必须确认没人占着。
    """
    try:
        data = json.loads(PID_FILE.read_text(encoding="utf-8"))
        pid = int(data.get("supervisor") or 0)
    except (OSError, ValueError, TypeError):
        return 0
    return pid if pid > 0 and _pid_alive(pid) else 0


def _write_pidfile(bridges: list["Bridge"]) -> None:
    """写看护进程与各桥子进程的 PID，供 stop_all.py 定向停止。"""
    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "supervisor": os.getpid(),
            "bridges": {
                str(b.term.get("id") or b.term.get("provider")):
                    b.proc.pid if b.proc else None
                for b in bridges
            },
        }
        PID_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    except OSError:
        pass  # pidfile 失败不该影响看护本身


def _clear_pidfile() -> None:
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _key_pressed() -> bool:
    """非阻塞检测按键。Windows 用 msvcrt，其它平台依赖 TTY 缓冲。"""
    if not sys.stdin.isatty():
        return False
    if os.name == "nt":
        import msvcrt
        return msvcrt.kbhit()
    import select
    return bool(select.select([sys.stdin], [], [], 0)[0])


def run_headless(cfg: dict, bridges: list[Bridge], args) -> int:
    """无界面常驻：只写日志。适合放进计划任务/服务里。"""
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    for b in bridges:
        b.start(env)
    _write_pidfile(bridges)
    print(f"[=] 已启动 {len(bridges)} 条桥（headless）")
    try:
        while True:
            sync_removed_terms(bridges)
            for b in bridges:
                if b.check(env):
                    # 重启/重建后的 PID 与列表要同步落盘，否则 stop_all 拿着旧
                    # pid 文件去杀，会留下一批仍在领任务的孤儿桥。
                    _write_pidfile(bridges)
            time.sleep(2.0)
    except KeyboardInterrupt:
        pass
    finally:
        for b in bridges:
            b.stop()
        _clear_pidfile()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="一键启动/看护 RabitAgents 终端桥")
    ap.add_argument("--only", default="", help="只起指定 id 的终端，逗号分隔")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令，不起进程")
    ap.add_argument("--check", action="store_true", help="只做预检，不启动")
    ap.add_argument("--headless", action="store_true", help="无界面常驻（日志写文件）")
    ap.add_argument("--timeout", type=int, default=7200,
                    help="透传给桥的单任务超时秒数（默认 2 小时：全端口扫描/爆破本来就慢）")
    ap.add_argument("--platform", default="", help="覆盖 bridges.json 里的平台地址")
    ap.add_argument("--no-autostart", action="store_true",
                    help="预检不通过时也照样启动（默认会先问一句）")
    args = ap.parse_args()

    cfg = load_config()
    platform = str(_rt.platform_url(args.platform, BRIDGES) or "http://127.0.0.1:8000")
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    terms = dedupe_terms(cfg.get("terminals") or [], only)
    if not terms:
        print(c("[x] bridges.json 里没有可启动的终端", RED))
        return 2

    print()
    print(c("  RabbitAgents 终端桥启动器", BOLD))
    print(c("  " + "=" * 58, DIM))

    # 单实例保护：已经有一套桥在看护就拒绝启动。
    # 放在 dry-run / check 之后，让预检和干跑仍然可用（它们不产生进程）。
    if not args.dry_run and not args.check:
        running = _running_supervisor()
        if running:
            print()
            print(c(f"  [x] 已有终端桥在运行（看护进程 {running}）", RED))
            print(c("      不用再启动一次。重复启动会让两套桥抢同一个任务队列，", DIM))
            print(c("      同一个任务被领两次、token 烧两份，而且 pidfile 只记最后一个，", DIM))
            print(c("      旧的那套 stop_all.py 停不掉。", DIM))
            print(c("      要重启：先关掉旧窗口（按 q），或 python tools/stop_all.py --bridges", DIM))
            print()
            return 3

    if args.dry_run:
        for term in terms:
            cmd = build_command(term, sys.executable, args.timeout, platform=platform)
            print(f"\n  [{term.get('id')}] {term.get('provider')}")
            print("    " + " ".join(part if len(part) < 90 else part[:90] + "…" for part in cmd))
        print()
        return 0

    rows = preflight(cfg, terms, platform)
    all_ok = print_preflight(rows)
    if args.check:
        return 0 if all_ok else 1

    if not all_ok and not args.no_autostart:
        print()
        print(c("  有项目没通过检查。桥仍可启动，但对应终端大概率连不上平台。", YELLOW))
        # 闭环：别让用户对着红叉猜。直接告诉他下一步能干什么 ——
        # 先按本机实际安装重建 bridges.json，没装的 CLI 就不会再出现在预检里。
        print(c("  修法（按本机已装 Agent 重建终端表）：", DIM))
        print(c("      python tools/discover_agents.py --dry-run   # 先看本机发现了什么", DIM))
        print(c("      python tools/discover_agents.py            # 确认后写入 bridges.json", DIM))
        print(c("  面板里的「在线」按平台 Worker 心跳判定，未注册/心跳丢失不会算在线。", DIM))
        try:
            ans = input("  继续启动？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans not in ("y", "yes"):
            print(c("  已取消。", DIM))
            return 1

    bridges: list[Bridge] = []
    for term in terms:
        try:
            cmd = build_command(term, sys.executable, args.timeout, platform=platform)
        except ValueError as exc:
            print(f"  {c('[x]', RED)} {term.get('id')}: {exc}")
            continue
        bridges.append(Bridge(term, cmd, args.timeout, no_window=bool(args.headless)))
    if not bridges:
        return 2

    if args.headless:
        return run_headless(cfg, bridges, args)
    return run_supervised(cfg, bridges, args)


if __name__ == "__main__":
    raise SystemExit(main())
