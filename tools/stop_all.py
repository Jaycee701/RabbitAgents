#!/usr/bin/env python3
"""stop_all.py -- 定向停止 RabbitAgents 的平台与终端桥。

停止对象与依据（绝不按进程名批量杀，避免误伤同名程序）：
  1. 终端桥：读 data/bridges.pid 里的看护进程 PID，树杀（/T），
     CLI 子进程（dsh / claude / pi）随之结束；成功后删除 PID 文件。
  2. 平台：从 bridges.json 解析端口，用 netstat 找到「监听该端口的 PID」，
     只杀那一个（端口没被监听 = 平台没在跑，直接跳过）。

用法：
    python tools/stop_all.py            # 全停（桥 + 平台）
    python tools/stop_all.py --bridges  # 只停桥
    python tools/stop_all.py --platform # 只停平台
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

try:  # 作为包导入（tests）
    from . import _runtime as _rt
except ImportError:  # 作为脚本运行（python tools/stop_all.py）
    try:
        # 脚本模式下 sys.path[0] 就是 tools/：直接按顶层模块导入，
        # 不走 `from tools import ...`（可能被 site-packages 的同名包截胡）。
        import _runtime as _rt  # type: ignore[no-redef]
    except ImportError:  # 极端情况：没有该模块时退回纯标准库实现
        _rt = None  # type: ignore[assignment]

if os.name == "nt":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

ROOT = Path(__file__).resolve().parent.parent
BRIDGES_JSON = ROOT / "bridges.json"
# 与 start_bridges / 平台同一个数据目录：启动器可能在项目 data/ 不可写时
# 用 RABBIT_DATA_DIR 指到用户目录，pidfile 就落在那边。
DATA_DIR = Path(os.environ.get("RABBIT_DATA_DIR") or (ROOT / "data"))
PID_FILE = DATA_DIR / "bridges.pid"


def _pid_alive(pid: int) -> bool:
    """PID 是否存活。

    用 Kernel32 直查（~1ms）。旧版每次起 `tasklist`（实测 ~330ms），
    启动器的「停止全部桥」是同步调用，点一下就能感到卡顿。
    """
    if not pid or pid <= 0:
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
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = wintypes.DWORD(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok and code.value == 259)  # STILL_ACTIVE
    except Exception:  # noqa: BLE001 - 退回老办法，别把停桥拦死
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, timeout=10,
                encoding="utf-8", errors="replace",
            ).stdout or ""
            return f'"{pid}"' in out
        except (OSError, subprocess.SubprocessError):
            return False


def _kill_tree(pid: int) -> bool:
    """树杀指定 PID（/T 连子进程，/F 强制）。只用于我们自己登记的 PID。"""
    if _rt is not None:
        try:
            if not _rt.pid_alive(pid):
                return True
            _rt.kill_tree(pid)
            return not _rt.pid_alive(pid)
        except Exception:  # noqa: BLE001 - 运行时工具失败时退回 taskkill
            pass
    try:
        rc = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=15,
            encoding="utf-8", errors="replace",
        ).returncode
        return rc == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _platform_port() -> int | None:
    """平台端口：bridges.json → RABBIT_BASE_URL/RABBIT_PORT（与其它入口同口径）。"""
    try:
        from urllib.parse import urlparse

        raw = (_rt.platform_url("", BRIDGES_JSON) if _rt is not None else "")
        if not raw:
            cfg = json.loads(BRIDGES_JSON.read_text(encoding="utf-8"))
            raw = str(cfg.get("platform") or "").strip()
        if not raw:
            return None
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        return parsed.port
    except (OSError, ValueError):
        return None


def _image_contains_python(pid: int) -> bool:
    """Windows 上确认这个 PID 现在是 python 进程（防 PID 被回收后误杀）。

    查不到（权限不足/POSIX）就放行：这里只用来避免「PID 复用恰好撞上别的
    程序」这种极小概率事故，不能因为查不到就放弃清理孤儿进程。
    """
    if os.name != "nt":
        return True
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10, encoding="utf-8", errors="replace",
        ).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return True
    if not out.strip() or "INFO:" in out:
        return False
    return "python" in out.lower()


def _reap_orphan_bridges(data: dict) -> int:
    """看护进程已经不在时，把 pid 文件里登记的桥子进程收掉。

    以前这里直接删 pid 文件返回 True：看护被强杀 / 崩溃后，桥子进程还活着，
    继续领任务、继续烧 token，而界面上一个能停它们的入口都没有。
    """
    waited = data.get("bridges") or {}
    if not isinstance(waited, dict):
        return 0
    killed = 0
    for _tid, pid in list(waited.items()):
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == os.getpid() or not _pid_alive(pid):
            continue
        if not _image_contains_python(pid):
            continue
        if _kill_tree(pid):
            killed += 1
    return killed


def stop_bridges() -> bool:
    """按 PID 文件停看护进程（树杀连带桥子进程），并清理 PID 文件。"""
    if not PID_FILE.exists():
        print("  [·] 没有桥在跑（data/bridges.pid 不存在）")
        return True
    try:
        data = json.loads(PID_FILE.read_text(encoding="utf-8"))
        sup = int(data.get("supervisor") or 0)
    except (OSError, ValueError):
        data, sup = {}, 0
    if not sup or not _pid_alive(sup):
        # 看护不在 ≠ 子桥不在：先把残留的桥子进程收掉再清文件。
        reaped = _reap_orphan_bridges(data)
        print("  [·] PID 文件里的看护进程已不在"
              + (f"，已清理 {reaped} 个残留桥进程" if reaped else ""))
        PID_FILE.unlink(missing_ok=True)
        return True
    n = sum(1 for _ in (data.get("bridges") or {}))
    ok = _kill_tree(sup)
    # 树杀失败（例如看护卡在不可杀状态）时，至少把子桥单独收一遍
    reaped = 0 if ok else _reap_orphan_bridges(data)
    PID_FILE.unlink(missing_ok=True)
    if ok:
        print(f"  [OK] 已停止终端桥（看护进程 {sup}，含 {n} 条桥）")
    elif reaped:
        print(f"  [!] 看护进程 {sup} 没能停掉，但已清理 {reaped} 个残留桥进程")
    else:
        print(f"  [x] 停止看护进程 {sup} 失败，可手动 taskkill /PID {sup} /T /F")
    return ok or bool(reaped)


def _listening_pids(netstat_output: str, port: int) -> set[int]:
    """从 netstat 文本里挑出「本地地址 :port 且 LISTENING」的 PID。

    ⚠️ 旧正则要求本地和外部地址都以 :port 结尾，但 LISTENING 行的外部地址
    永远是 0.0.0.0:0 / [::]:0 —— 于是一个 PID 都匹配不到，脚本谎报
    「平台没在跑」，反复双击启动就堆出多个实例抢同一端口。这里只约束本地
    地址，外部地址任意；模式提取成纯函数便于回归测试直接喂样本。
    """
    pat = re.compile(rf"^\s*TCP\s+\S+:{port}\s+\S+\s+LISTENING\s+(\d+)\s*$", re.IGNORECASE)
    out: set[int] = set()
    for line in netstat_output.splitlines():
        m = pat.match(line)
        if m:
            out.add(int(m.group(1)))
    return out


def _image_path(pid: int) -> str:
    """进程映像完整路径（~1ms，不需要起 PowerShell）。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(2048)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                                   ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


def _platform_health_ok(port: int, timeout: float = 1.5) -> bool:
    """本机 /api/health 是否返回 ok（绕过代理）。"""
    if not port:
        return False
    try:
        opener = _rt.http_opener() if _rt else urllib.request.build_opener(
            urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        return resp.status == 200 and '"ok"' in body
    except Exception:  # noqa: BLE001 - 探不到就当不是平台，绝不因此去杀
        return False


def _is_platform_process(pid: int, port: int = 0) -> bool:
    """PID 是不是 RabbitAgents 平台（python / pythonw 在跑 run.py）。

    2026-12-02 评审 M6：只按「监听平台端口」杀进程，端口被无关服务占用时
    会误杀。旧实现每次都起一次 PowerShell + CIM 查命令行（实测 ~560ms），
    启动器的「停止平台」在 UI 线程里同步调用它 → 点一下要卡半秒多。
    现在先读进程映像名（~1ms）：不是 python 就绝不杀；是 python 才认平台。

    2026-12-09 收紧：映像名读不到（权限不足）时**不再**默认放行 —— 以前
    这条路会把任意「监听该端口的 python 服务」（Django/uvicorn…）强杀，
    并跳过 SQLite 的正常关闭。现在改成「健康检查确实是本平台」才认。
    """
    if os.name != "nt":
        return _platform_health_ok(port)
    image = _image_path(pid)
    if image:
        if not Path(image).name.lower().startswith("python"):
            return False
        return True
    # 读不到映像名：只有健康检查确认是本平台才认，否则宁可不动它。
    return _platform_health_ok(port)


def stop_platform() -> bool:
    """按端口监听者停平台：只杀「正在监听平台端口的那些 PID」。"""
    port = _platform_port()
    if not port:
        print("  [·] bridges.json 里没有平台端口，跳过")
        return True
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, timeout=15,
            encoding="utf-8", errors="replace",
        ).stdout or ""
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  [x] netstat 执行失败：{exc}")
        return False
    pids = _listening_pids(out, port)
    if not pids:
        print(f"  [·] 平台没在跑（端口 {port} 无监听）")
        return True
    ok = True
    for pid in sorted(pids):
        if not _is_platform_process(pid, port):
            print(f"  [!] PID {pid} 监听端口 {port} 但命令行不是 run.py，跳过"
                  "（端口可能被无关服务占用）")
            continue
        if _kill_tree(pid):
            print(f"  [OK] 已停止平台（PID {pid}，端口 {port}）")
        else:
            print(f"  [x] 停止平台进程 {pid} 失败")
            ok = False
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="定向停止 RabbitAgents 平台/终端桥")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--bridges", action="store_true", help="只停终端桥")
    g.add_argument("--platform", action="store_true", help="只停平台")
    args = ap.parse_args()

    print()
    print("  RabbitAgents 全部停止")
    print("  " + "=" * 46)
    ok = True
    if not args.platform:
        ok = stop_bridges() and ok
    if not args.bridges:
        ok = stop_platform() and ok
    print()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
