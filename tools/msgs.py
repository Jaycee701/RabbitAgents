#!/usr/bin/env python3
"""批处理脚本的中文提示文案。

为什么要单独一个文件
--------------------
cmd.exe 解析多字节 UTF-8 批处理文件时**不可靠**：含中文的 `rem` 行会被截断，
剩下的片段被当成命令去执行，报

    'xyz' is not recognized as an internal or external command

而且是**间歇性**的 —— 同一个文件、同一台机器，上一次报错下一次不报错。
所以结论是：批处理文件里一个非 ASCII 字节都别放。

于是所有面向人的中文都挪到这里，由 Python 打印（Python 走 UTF-8 是可靠的），
.bat 只留纯 ASCII 的调度逻辑。

用法（bat 里）：
    python "%~dp0tools\\msgs.py" title
    python "%~dp0tools\\msgs.py" workbuddy
    python "%~dp0tools\\msgs.py" dsh-web
    python "%~dp0tools\\msgs.py" combo-missing
    python "%~dp0tools\\msgs.py" find-cb     # 打印 codebuddy CLI 路径
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

# codebuddy CLI 的候选安装位置。注意本机的 WorkBuddy 装在含中文的路径下
# （E:\\软件\\WorkBuddy），所以路径探测放在 Python 里做 —— bat 文件里
# 一个非 ASCII 字节都不能有。
CB_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "WorkBuddy"
    / "resources" / "app.asar.unpacked" / "cli" / "bin" / "codebuddy",
    Path(r"C:\Program Files\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
    Path(r"E:\软件\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
]


def find_codebuddy() -> str:
    """找 codebuddy CLI 入口。返回空串表示没找到。

    区分两类文件：
      - 无扩展名：桌面版打包的 node 入口，要用 node 跑
      - .cmd：npm 的 Windows shim，直接调用（它内部自己找 node）
    """
    for path in CB_CANDIDATES:
        if path.is_file():
            return str(path)
    found = shutil.which("codebuddy.cmd")
    if found:
        return found
    found = shutil.which("codebuddy")
    return found or ""


MESSAGES = {
    # ---- check-ready ----
    "check-title": "RabbitAgents 外部通道就绪检查",
    "check-ok": "[OK] 全部通道就绪，可以开始派单。",
    "check-block": "[BLOCK] 还有通道差一步。每条上面都写了怎么解。",
    "check-recheck": "修完再跑一次本脚本复查。",

    # ---- login-workbuddy（独立 bat 已删：WorkBuddy 通道确认走不通，见 README）----
    # codebuddy provider 仍保留：要登录就在终端里跑一次 codebuddy → /login。

    # ---- login-dsh-web 已移除 ----
    # DeepSeek 网页版（本地 8787 桥）通道已下线：它依赖一份会过期的网页版 cookie，
    # 且登录态在包外的浏览器 profile 里，出问题时既难排查也难解释。
    # 现在 dsh 只走官方 API（DEEPSEEK_API_KEY），key 没余额时直接报 QUOTA。

    # ---- start-bridge-* ----
    "bridge-close-hint": "关掉这个窗口就等于断开这条桥。",
    "bridge-cb-tools": "只给了只读工具 Read/Grep/Glob，需要更多就改下面那行的 --cb-tools",
    "bridge-exited-dsh": "[桥已退出] 若上面是 credentials 报错，先在 DeepSeek Harness 桌面里重新登录。",
    "bridge-exited-dsh-hint": "若上面是 QUOTA: Insufficient Balance —— key 有效但账户没余额，"
                             "去 https://platform.deepseek.com/top_up 充值即可，不用改配置。",
    "bridge-affinity": "你的分工标签 (affinity): ",
    "bridge-affinity-hint": "平台按它把不同的子任务分给不同的桥。多个桥同时跑时，"
                           "各自声明不同标签就能真正分工，而不是抢同一个活。",
    "bridge-affinity-none": "留空表示什么都接（单桥场景）。",

    # ---- start ----
    "start-hint": "平台起不来就用 --port 换个端口。",
    "start-title": "RabbitAgents - 一键启动（平台 + 终端桥）",
    "start-launching": "平台没在跑 —— 新窗口拉起平台，等它就绪：",
    "start-platform-up": "[OK] 平台已就绪。",
    "start-platform-fail": "[x] 平台在超时时间内没有就绪。看平台窗口里的报错；"
                          "常见原因：端口被占（换 --port）、Python 不在 PATH。",
    "start-bridges-title": "终端桥接管中：dsh / WorkBuddy / Claude Code / pi",
    "start-bridges-keys": "本窗口按键：r = 重启全部桥   q = 退出（停掉全部桥）。",
    "start-both-hint": "关掉平台窗口 = 停平台；在本窗口按 q = 停全部桥。"
                       "分窗口启动用：start-platform.bat（只起平台）/ python tools/start_bridges.py（只起桥）。",
}


def _health_ok(port: str) -> bool:
    """平台 /api/health 是否 200。直连（不走环境代理）——见 wait_platform。"""
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}/api/health"
    # build_opener(ProxyHandler({}))：环境里可能塞了 HTTP_PROXY，会把
    # 127.0.0.1 的请求也劫走，导致「平台明明在跑却探活失败」。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _platform_port() -> str:
    """平台端口：环境变量优先，否则从 bridges.json 读 platform，最后兜底 8000。"""
    port = os.environ.get("RABBIT_PORT")
    if port:
        return port
    try:
        cfg_path = Path(__file__).resolve().parent.parent / "bridges.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        platform = str(cfg.get("platform") or "")
        m = re.search(r":(\d+)", platform)
        if m:
            return m.group(1)
    except Exception:  # noqa: BLE001 - 取不到就用默认
        pass
    return "8000"


def wait_platform(timeout: int) -> int:
    """轮询 /api/health 直到就绪或超时。就绪打印 OK 返回 0，超时打印原因返回 1。"""
    import time

    port = _platform_port()
    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        if _health_ok(port):
            print(MESSAGES["start-platform-up"])
            return 0
        print(".", end="", flush=True)
        time.sleep(1)
    print()
    print(MESSAGES["start-platform-fail"], file=sys.stderr)
    return 1


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python msgs.py <key> [更多 key...]", file=sys.stderr)
        print(f"可用 key: {', '.join(sorted(MESSAGES))}", file=sys.stderr)
        return 2
    for key in sys.argv[1:]:
        if key == "find-cb":
            path = find_codebuddy()
            if path:
                print(path)
            else:
                print("[x] codebuddy CLI not found", file=sys.stderr)
                return 1
            continue
        if key == "probe-platform":
            # 静默探活：bat 用 errorlevel 判断平台是否已在跑，不打印任何东西
            return 0 if _health_ok(_platform_port()) else 1
        if key == "wait-platform":
            timeout = 40
            if len(sys.argv) > 2:
                try:
                    timeout = int(sys.argv[2])
                except ValueError:
                    pass
            return wait_platform(timeout)
        text = MESSAGES.get(key)
        if text is None:
            print(f"[msgs] 未知 key: {key}", file=sys.stderr)
            continue
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
