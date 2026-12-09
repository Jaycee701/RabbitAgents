#!/usr/bin/env python3
"""Agent 就绪自检：一次跑完，把「哪个 Agent 还差一步」说清楚。

为什么要有这个
--------------
平台自身不带任何执行器，任务全靠用户在「Agent 池」里添加的 Agent 来完成。
每个 Agent 的「就绪」判据不一样：

    WorkBuddy CLI   codebuddy -p ... --output-format json
                    → 必须已 /login，否则回 "Authentication required"
    dsh 桌面运行时    Electron + app.asar 里的 cli.js --profile headless
                    → 不读 GUI 登录态，走 DEEPSEEK_API_KEY
                    → key 没余额时报 QUOTA: Insufficient Balance

两者的错法长得不一样，但症状都表现为「Agent 显示在线、任务就是不回话」。
与其让用户对着报错猜，不如一条命令把几盏灯全点亮检查一遍。

注意这里查的是**运行时的可达性**，不是平台里注册了什么。
Agent 池里登记了什么请看平台界面 / `GET /api/agents`。

用法
----
    python tools/check_ready.py              # 全检
    python tools/check_ready.py --json       # 机器可读
    python tools/check_ready.py --only dsh   # 只查某个通道（workbuddy / dsh / collab）

判定口径
--------
每条通道给出 ok / blocked 两种状态：
    ok      现在就能跑
    blocked 差一步，并写清差什么、下一步点哪里
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:  # 作为包导入（tests）
    from . import _runtime as _rt
except ImportError:  # 作为脚本运行（python tools/check_ready.py）
    try:
        # 脚本模式下 sys.path[0] 就是 tools/：直接按顶层模块导入，
        # 不走 `from tools import ...`（可能被 site-packages 的同名包截胡）。
        import _runtime as _rt  # type: ignore[no-redef]
    except ImportError:  # 极端情况：没有该模块就退回老口径
        _rt = None  # type: ignore[assignment]


def _clean_env() -> dict:
    """摘掉代理变量（与桥的 clean_env 同理）：本机探测不走系统代理。"""
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    return env
DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))

# 本地请求一律绕过系统代理（WorkBuddy 会往 HTTP_PROXY 里塞自己的服务代理，
# 不绕过的话连本机端口都会被代理劫持，报 502 upstream connect failed）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CB_BIN = Path(r"E:\软件\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy")
DSH_EXE = Path(r"D:\dsh\DeepSeek Harness.exe")
DSH_CLI_REL = "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
PLATFORM = "http://127.0.0.1:8000"

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


def _http(url: str, timeout: int = 5, payload: dict | None = None) -> tuple[int, str]:
    """返回 (状态码, 正文)。状态码 0 表示连不上。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def api_call(path: str, timeout: int = 5) -> dict:
    """访问本地平台。必须绕代理 —— 环境里的 HTTP_PROXY 会把本机请求也劫持。"""
    code, body = _http(f"{PLATFORM}{path}", timeout=timeout)
    if code == 0:
        return {"error": body}
    try:
        return json.loads(body)
    except ValueError:
        return {"error": f"HTTP {code}: {body[:120]}"}


def check_workbuddy(timeout: int = 90) -> dict:
    """WorkBuddy CLI：跑一次一次性调用，看是不是 Authentication required。"""
    res: dict = {"channel": "workbuddy", "name": "WorkBuddy CLI", "status": "blocked",
                 "detail": "", "next": ""}
    cb = CB_BIN
    if not cb.is_file():
        # 写死路径只是为了兜底：平台扫到的（含 .env / 包管理器目录）优先。
        found = _discover_cli("codebuddy")
        cb = Path(found) if found else cb
    if not cb.is_file():
        res["detail"] = f"找不到 CLI 入口：{cb}"
        res["next"] = "确认 WorkBuddy 桌面版安装路径，或用 --cb-bin 指定"
        return res

    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] = "1"  # 桌面只带 lite 产物，靠这个变量选入口

    try:
        proc = subprocess.run(
            ["node", str(cb), "-p", "回复两个字：就绪", "--output-format", "json",
             "--tools", "", "--port", "29978"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        res["detail"] = f"CLI 超过 {timeout}s 没返回（可能卡在交互或网络）"
        res["next"] = "手动跑一次看它停在哪一步"
        return res

    out = (proc.stdout or "") + (proc.stderr or "")
    if "Authentication required" in out or "/login" in out:
        res["detail"] = "未登录（Authentication required）"
        res["next"] = "在终端跑一次 codebuddy → 输入 /login 完成授权 → /exit 退出"
        return res
    if "MODULE_NOT_FOUND" in out:
        res["detail"] = "找不到 dist/codebuddy.js（lite bundle 变量没生效）"
        res["next"] = "确认环境里有 CODEBUDDY_FORCE_LITE_WB_BUNDLE=1"
        return res
    if "instanceof" in out and "not callable" in out:
        res["detail"] = "CLI 内部 axios 在 setProxy 处崩（环境里还有代理变量）"
        res["next"] = "清掉 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY 再试"
        return res
    if proc.returncode == 0 and out.strip():
        res["status"] = "ok"
        res["detail"] = "已登录，可正常应答"
        return res
    res["detail"] = (out.strip() or f"退出码 {proc.returncode}")[:300]
    res["next"] = "看上面的原始输出判断"
    return res


def check_dsh_desktop(timeout: int = 120) -> dict:
    """dsh 桌面运行时：走 DEEPSEEK_API_KEY，报 QUOTA 说明 key 没余额。"""
    res: dict = {"channel": "dsh", "name": "dsh 桌面运行时（官方 API）", "status": "blocked",
                 "detail": "", "next": ""}
    dsh = DSH_EXE
    if not dsh.is_file():
        found = _discover_cli("dsh")
        dsh = Path(found) if found else dsh
    if not dsh.is_file():
        res["detail"] = f"找不到桌面运行时：{dsh}"
        res["next"] = "用 --dsh-exe 指定路径"
        return res

    # key 来源：环境变量 → RabbitAgents/.env → $DSH_HOME/.env
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    key_src = "环境变量"
    if not key:
        for base in (ROOT, DSH_HOME):
            env_file = base / ".env"
            if not env_file.is_file():
                continue
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("DEEPSEEK_API_KEY="):
                    val = line.split("=", 1)[1].strip().strip("'\"")
                    if val:
                        key, key_src = val, str(env_file)
                        break
            if key:
                break
    if not key:
        res["detail"] = "没有 DEEPSEEK_API_KEY"
        res["next"] = "在 RabbitAgents\\.env 或 ~/.dsh\\.env 里填一个 key"
        return res

    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    env["DEEPSEEK_API_KEY"] = key
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)

    out, _code = _run_bounded(
        [str(dsh), "--expose-internals", str(dsh.parent / DSH_CLI_REL),
         "--profile", "headless", "--json"],
        timeout, env=env, stdin_text="回复两个字：就绪",
    )
    if "未返回，已终止" in out:
        res["detail"] = f"超过 {timeout}s 没返回"
        res["next"] = "手动跑一次看卡在哪"
        return res

    if "Insufficient Balance" in out or "QUOTA" in out:
        res["detail"] = f"key 没余额（key 来自 {key_src}）"
        res["next"] = "去 https://platform.deepseek.com/top_up 充值，不用改配置"
        return res
    if "Authentication" in out or "unauthorized" in out.lower():
        res["detail"] = f"key 无效（key 来自 {key_src}）"
        res["next"] = "换一个有效的 DEEPSEEK_API_KEY"
        return res

    # 判定成功要按事件流结构化解析，不能用子串匹配。
    # 早期写成 `'"type":"final"' in out and '"text":""' not in out`，
    # 结果被 `{"type":"thinking","text":""}` 这种空事件干扰，明明答出来了还报 BLOCK。
    reply = ""
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "final":
            reply = str(event.get("text") or "")
            break
    if not reply:
        # 没有 final 事件时退回所有 text 事件拼接（老版本 CLI 可能没有 final）
        texts = []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "text" and event.get("text"):
                texts.append(str(event["text"]))
        reply = "".join(texts)
    if reply.strip():
        res["status"] = "ok"
        res["detail"] = f"可用，已实际回答（{len(reply.strip())} 字，key 来自 {key_src}）"
        return res
    # 兜底：把事件流里的 error.message 摘出来，别丢关键信息
    msg = ""
    for m in re.finditer(r'"message":"([^"]{4,200})"', out):
        msg = m.group(1)
    res["detail"] = msg or (out.strip() or f"退出码 {proc.returncode}")[:300]
    res["next"] = "看上面的原始输出判断"
    return res


def check_agents() -> dict:
    """平台侧的 Agent 就绪度：加了几个、在线几个、指定主 Agent 没有。

    这是「任务能不能派出去」的平台侧前提。删掉内置执行器之后，
    平台自己一个 Agent 都没有 —— 没配就是彻底跑不起来。
    """
    res: dict = {"channel": "agents", "name": "Agent 池（在线数 / 主 Agent）",
                 "status": "blocked", "detail": "", "next": ""}
    data = api_call("/api/agents")
    if "error" in data:
        res["detail"] = f"查不到 Agent 列表：{data['error'][:120]}"
        res["next"] = "确认平台已启动（双击 start-launcher.bat，或运行 python run.py）"
        return res
    agents = data.get("agents") or []
    if not agents:
        res["detail"] = "Agent 池是空的 —— 平台不再自带执行器，必须自己添加"
        res["next"] = "界面「Agent 池 → 新增 Agent」，加完再指定一个为主 Agent"
        return res
    online = [a for a in agents if a.get("status") in ("online", "busy")]
    master = next((a for a in agents if (a.get("role") or "") == "master"), None)
    if not online:
        res["detail"] = f"{len(agents)} 个 Agent 全部离线"
        res["next"] = "拉取型 Worker 请启动它的桥；http 型请检查 endpoint"
        return res
    detail = f"共 {len(agents)} 个，在线 {len(online)} 个"
    if master:
        res["status"] = "ok"
        res["detail"] = f"{detail}；主 Agent：{master['name']}"
        return res
    res["status"] = "ok"
    res["detail"] = f"{detail}；**未指定主 Agent**"
    res["next"] = ("普通任务还能跑，但汇总节点无处可派 —— "
                   "到 Agent 池把某个 Agent 设为主 Agent")
    return res


def check_agents_profile() -> dict:
    """能力自述：平台不再给 Agent 打分工/技能标签，主 Agent 靠 strengths 研判。"""
    res: dict = {"channel": "profile", "name": "能力自述（主 Agent 分工依据）",
                 "status": "ok", "detail": "", "next": ""}
    data = api_call("/api/agents")
    if "error" in data:
        res["status"] = "blocked"
        res["detail"] = f"查不到 Agent 列表：{data['error'][:100]}"
        return res
    agents = [a for a in (data.get("agents") or []) if a.get("status") in ("online", "busy")]
    if len(agents) < 2:
        res["detail"] = "在线 Agent 少于 2 个，暂不涉及并行分工"
        return res
    # 平台不再给 Agent 打 affinity/skills 标签。这里改查「有没有能力自述」：
    # 主 Agent 靠 strengths 自然语言描述研判各 Agent 能力，缺了就只能看名字。
    profiled = [a for a in agents if (a.get("meta") or {}).get("strengths")]
    if len(profiled) == len(agents):
        res["detail"] = f"{len(agents)} 个在线 Agent 都有能力自述，主 Agent 可据此分工"
        return res
    res["detail"] = f"{len(agents)} 个在线 Agent 中 {len(profiled)} 个有能力自述"
    res["next"] = ("在 bridges.json 给缺档案的终端补 strengths（自然语言能力描述），"
                   "主 Agent 才能分析它们适合做什么")
    return res


def _discover_cli(provider: str) -> str:
    """按平台同一套扫描口径找 CLI（包管理器目录、.env、别名都算）。

    就绪自检以前只认写死的个人路径（E:\\软件\\WorkBuddy、D:\\dsh），换台机器
    一律「找不到」，而平台侧明明已经扫到了同一个 CLI。这里复用 catalog，
    谁的结论都不用再猜。
    """
    try:
        from backend import catalog  # 延迟导入：脚本模式也能用

        return str(catalog.scan_provider(provider).get("path") or "")
    except Exception:  # noqa: BLE001 - 目录不可用就退回写死路径
        return ""


def _run_bounded(argv: list[str], timeout: float, env: dict | None = None,
                 stdin_text: str | None = None) -> tuple[str, int]:
    """跑一次 CLI，返回 (合并输出, 退出码)。超时按进程树杀，永不挂死。

    Windows 上 `.cmd` 的孙进程会继承 stdout 管道：只杀外层 cmd 时
    subprocess.run(timeout=) 会一直等到孙进程退出（实测 180s+）。
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            env=env or dict(os.environ), cwd=str(ROOT),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}", -1
    try:
        out, _ = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        if _rt is not None:
            try:
                _rt.kill_tree(proc.pid)
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            out, _ = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:  # pragma: no cover
            out = ""
        return (out or "") + f"\n[超过 {timeout}s 未返回，已终止]", -1
    return out or "", proc.returncode if proc.returncode is not None else -1


def check_claude(timeout: int = 120) -> dict:
    """Claude Code headless：一次 -p 调用，看登录态/额度。"""
    res: dict = {"channel": "claude", "name": "Claude Code（claude -p）", "status": "blocked",
                 "detail": "", "next": ""}
    bin_path = shutil.which("claude")
    if not bin_path:
        res["detail"] = "PATH 上找不到 claude"
        res["next"] = "npm i -g @anthropic-ai/claude-code，或终端里已能跑 claude 则检查 PATH"
        return res
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    try:
        proc = subprocess.run(
            # 用 cli_argv 而不是硬编码 ["cmd","/c",...]：非 Windows 上 cmd 不存在，
            # 而 .cmd shim 直调能避开 cmd 的超时挂死。
            [*(_rt.cli_argv(bin_path) if _rt else ["cmd", "/c", bin_path]),
             "-p", "回复两个字：就绪", "--output-format", "json",
             "--allowedTools", "Read,Grep,Glob"],
            stdin=subprocess.DEVNULL,  # 别让 CLI 继承可读 stdin 后等着要输入
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        res["detail"] = f"超过 {timeout}s 没返回"
        res["next"] = "手动跑一次 claude -p 看卡在哪（多半在登录/网络）"
        return res
    out = (proc.stdout or "") + (proc.stderr or "")
    if "/login" in out or "not logged in" in out.lower():
        res["detail"] = "未登录"
        res["next"] = "终端里跑 claude → /login"
        return res
    if "credit balance" in out.lower():
        res["detail"] = "账户额度不足"
        res["next"] = "检查 Claude Console 余额或订阅"
        return res
    if "usage limit" in out.lower():
        res["detail"] = "用量已达上限"
        res["next"] = "等额度恢复或改用 API key"
        return res
    reply = ""
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("result"):
            reply = str(obj["result"])
            break
    if reply.strip():
        res["status"] = "ok"
        res["detail"] = f"可用，已实际回答（{len(reply.strip())} 字，{bin_path}）"
        return res
    res["detail"] = (out.strip() or f"退出码 {proc.returncode}")[:300]
    res["next"] = "看原始输出判断（可能是模型未配置或网络问题）"
    return res


def check_pi(timeout: int = 120) -> dict:
    """pi 非交互：一次 -p --mode json 调用，看登录态。"""
    res: dict = {"channel": "pi", "name": "pi Agent（pi -p）", "status": "blocked",
                 "detail": "", "next": ""}
    bin_path = shutil.which("pi")
    if not bin_path:
        home = Path.home() / ".pi" / "agent" / "bin"
        for cand in (home / "pi.cmd", home / "pi", home / "pi.ps1"):
            if cand.is_file():
                bin_path = str(cand)
                break
    if not bin_path:
        res["detail"] = "找不到 pi CLI（PATH 与 ~/.pi/agent/bin 都没有）"
        res["next"] = "确认 pi 已安装，或把 pi.cmd 路径加进 PATH"
        return res
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    try:
        proc = subprocess.run(
            # 同 check_claude：cmd /c 只在 Windows 有效，且 .cmd 超时容易挂死。
            [*(_rt.cli_argv(bin_path) if _rt else ["cmd", "/c", bin_path]),
             "-p", "--mode", "json", "--no-session", "回复两个字：就绪"],
            stdin=subprocess.DEVNULL,  # 同上：pi -p 遇到可读 stdin 会一直等
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        res["detail"] = f"超过 {timeout}s 没返回"
        res["next"] = "手动跑一次 pi -p 看卡在哪（多半在登录/网络）"
        return res
    out = (proc.stdout or "") + (proc.stderr or "")
    low = out.lower()
    if "not logged in" in low or "no api key" in low or "unauthorized" in low:
        res["detail"] = "未登录或缺 API key"
        res["next"] = "终端里跑一次 pi 完成登录（pi auth status 查看凭证）"
        return res
    # 容错提取：result 字段 → assistant 文本 → 有任何 JSON 事件就算有响应
    reply = ""
    has_events = False
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        has_events = True
        if obj.get("result"):
            reply = str(obj["result"])
        msg = obj.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant" and not reply:
            content = msg.get("content")
            if isinstance(content, str):
                reply = content
            elif isinstance(content, list):
                reply = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        if reply:
            break
    if reply.strip():
        res["status"] = "ok"
        res["detail"] = f"可用，已实际回答（{len(reply.strip())} 字，{bin_path}）"
        return res
    if has_events and proc.returncode == 0:
        res["status"] = "ok"
        res["detail"] = f"有 JSON 事件流但未提取到正文（{bin_path}）—— 桥的解析器会退回原文，可用"
        return res
    res["detail"] = (out.strip() or f"退出码 {proc.returncode}")[:300]
    res["next"] = "看原始输出判断"
    return res


def _run_bounded(argv: list[str], timeout: int, cwd: Path) -> tuple[str, str, int]:
    """有界执行一个 CLI：到时杀掉，且**不等孙进程松开管道**。

    为什么不用 subprocess.run(timeout=)：`cmd /c codex.CMD` 这类链在超时被杀后，
    node 孙进程还握着继承来的 stdout —— run() 收尾的 communicate() 会**无限阻塞**
    （实测 codex 就是这样挂死 180s+）。这里用读线程收输出 + join 上限，
    孙进程不退也能按时返回已收到的内容。
    """
    # stdin 必须显式给 DEVNULL：codex exec 这类 CLI 检测到可读 stdin 时会
    # 打印 "Reading additional input from stdin..." 然后一直等，直到 120s
    # 超时被杀 —— 表现为「明明登录了却报 blocked」。DEVNULL 让它立即拿到
    # EOF，按参数里的提示词直接执行。
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=_clean_env(), cwd=str(cwd),
    )
    out_buf: list[str] = []
    err_buf: list[str] = []

    def _pump(pipe, sink):
        for line in iter(pipe.readline, ""):
            sink.append(line)
        try:
            pipe.close()
        except OSError:
            pass

    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out_buf), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_buf), daemon=True),
    ]
    for t in readers:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):  # pragma: no cover
            pass
    for t in readers:
        t.join(timeout=3)
    rc = -1 if timed_out else (0 if proc.returncode is None else proc.returncode)
    return "".join(out_buf), "".join(err_buf), rc


def _check_headless_cli(channel: str, name: str, bin_name: str, argv: list[str],
                        login_hints: list[tuple[str, str, str]], timeout: int = 120) -> dict:
    """codex / gemini 这类「有 JSON 事件流的无头 CLI」的通用就绪检查。

    探测方式与桥一致：跑一条最小 -p/exec 任务，从事件流里找正文或任何
    JSON 事件。字段名随版本漂移，所以「有事件」就当可用（桥的解析器
    会退回原文），错误识别只认少数登录/额度特征。
    """
    res: dict = {"channel": channel, "name": name, "status": "blocked", "detail": "", "next": ""}
    bin_path = shutil.which(bin_name)
    if not bin_path:
        res["detail"] = f"PATH 上找不到 {bin_name}"
        res["next"] = f"安装 {bin_name} CLI，或用 bridges.json 的 {channel}_bin 指定完整路径"
        return res
    wrapped = ["cmd", "/c", bin_path, *argv] if os.name == "nt" else [bin_path, *argv]
    try:
        stdout, stderr, returncode = _run_bounded(wrapped, timeout, ROOT)
    except Exception as exc:  # noqa: BLE001
        res["detail"] = f"{type(exc).__name__}: {exc}"
        res["next"] = f"手动跑一次 {bin_name} 看卡在哪（多半在登录/网络）"
        return res
    out = stdout + stderr
    low = out.lower()
    for needle, detail, nxt in login_hints:
        if needle in low:
            res["detail"] = detail
            res["next"] = nxt
            return res
    reply, has_events = "", False
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        has_events = True
        for key in ("result", "response"):
            if obj.get(key):
                reply = str(obj[key])
                break
        item = obj.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            reply = str(item["text"])
        if reply:
            break
    if reply.strip():
        res["status"] = "ok"
        res["detail"] = f"可用，已实际回答（{len(reply.strip())} 字，{bin_path}）"
        return res
    if has_events and returncode == 0:
        res["status"] = "ok"
        res["detail"] = f"有 JSON 事件流但未提取到正文（{bin_path}）—— 桥的解析器会退回原文，可用"
        return res
    res["detail"] = (out.strip() or f"退出码 {returncode}")[:300]
    res["next"] = "看原始输出判断（可能是未登录或网络问题）"
    return res


def check_codex(timeout: int = 120) -> dict:
    """codex exec --json：一次最小任务，看登录态。"""
    return _check_headless_cli(
        "codex", "Codex CLI（codex exec --json）", "codex",
        ["exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only", "回复两个字：就绪"],
        [
            ("not logged in", "未登录", "终端里跑 codex login"),
            ("unauthorized", "未登录", "终端里跑 codex login"),
            ("usage limit", "用量已达上限", "等额度恢复或检查 OpenAI 账户"),
            ("credit", "账户额度不足", "检查 OpenAI 余额"),
        ],
        timeout=timeout,
    )


def check_gemini(timeout: int = 120) -> dict:
    """gemini -p --output-format stream-json：一次最小任务，看登录态。"""
    return _check_headless_cli(
        "gemini", "Gemini CLI（gemini -p stream-json）", "gemini",
        ["-p", "--output-format", "stream-json", "--approval-mode", "default", "回复两个字：就绪"],
        [
            ("not logged in", "未登录", "终端里跑 gemini 完成登录"),
            ("unauthorized", "未登录", "终端里跑 gemini 完成登录"),
            ("api key", "缺 API key", "设置 GEMINI_API_KEY 或在终端里 gemini 登录"),
            ("quota", "额度问题", "检查 Gemini 配额"),
        ],
        timeout=timeout,
    )


CHECKS = {
    "workbuddy": check_workbuddy,
    "dsh": check_dsh_desktop,
    "claude": check_claude,
    "pi": check_pi,
    "codex": check_codex,
    "gemini": check_gemini,
    "agents": check_agents,
    # 旧 key 保留为别名，避免既有脚本里的 --only affinity 报错。
    "profile": check_agents_profile,
    "affinity": check_agents_profile,
}


def main() -> int:
    global CB_BIN, DSH_EXE, PLATFORM

    ap = argparse.ArgumentParser(description="RabbitAgents Agent 就绪自检")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--only", action="append", choices=list(CHECKS),
                    help="只查指定项，可重复：--only claude --only pi")
    # 这几个参数以前只在提示文案里出现，argparse 根本没定义 —— 用户照着
    # 提示加 --cb-bin / --dsh-exe 只会得到 "unrecognized arguments"。
    ap.add_argument("--cb-bin", default="", help="WorkBuddy CLI 入口路径（默认自动探测）")
    ap.add_argument("--dsh-exe", default="", help="dsh 桌面运行时 exe 路径（默认自动探测）")
    ap.add_argument("--platform", default="", help="平台地址（默认读 bridges.json / RABBIT_BASE_URL）")
    args = ap.parse_args()

    if args.cb_bin:
        CB_BIN = Path(args.cb_bin)
    if args.dsh_exe:
        DSH_EXE = Path(args.dsh_exe)
    if args.platform:
        PLATFORM = args.platform.rstrip("/")
    elif PLATFORM == "http://127.0.0.1:8000" and _rt is not None:
        # 没显式给就用统一解析口径：端口改过时不再误报「平台连不上」。
        PLATFORM = _rt.platform_url()

    # 默认跑「真实渠道 + 花名册」，别名 affinity（指向同一个函数）只在显式
    # --only 时执行；保留 profile —— 它才是默认要看的那一项。
    aliases = {"affinity"}
    names = args.only or [k for k in CHECKS if k not in aliases]
    results = []
    for name in names:
        t0 = time.perf_counter()
        try:
            r = CHECKS[name]()
        except Exception as exc:  # noqa: BLE001
            r = {"channel": name, "name": name, "status": "blocked",
                 "detail": f"{type(exc).__name__}: {exc}", "next": "看上面报错"}
        r["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        results.append(r)

    if args.json:
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
        return 0 if all(r["status"] == "ok" for r in results) else 1

    print("=" * 62)
    print(" RabbitAgents · Agent 就绪检查")
    print("=" * 62)
    for r in results:
        mark = f"{GREEN}OK  {RESET}" if r["status"] == "ok" else f"{YELLOW}BLOCK{RESET}"
        print(f"[{mark}] {r['name']}  {DIM}({r['elapsed_ms']}ms){RESET}")
        print(f"         {r['detail']}")
        # 建议不看 status 打印：状态是 ok 也可能有该做的事
        # （例如「未指定主 Agent」——能跑，但汇总节点会失败），
        # 只在 blocked 时提示会把这些话说丢。
        if r.get("next"):
            print(f"       → {r['next']}")
    blocked = [r for r in results if r["status"] != "ok"]
    print("-" * 62)
    if blocked:
        print(f"{YELLOW}{len(blocked)} 项还差一步：{', '.join(r['channel'] for r in blocked)}{RESET}")
    else:
        print(f"{GREEN}全部就绪{RESET}")
    print("=" * 62)
    return 0 if not blocked else 1


if __name__ == "__main__":
    raise SystemExit(main())
