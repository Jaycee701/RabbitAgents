"""从运行中的 WorkBuddy 桌面进程环境块提取 CLI 注入凭据。

背景（README §1 / §6.5 的实测结论）：wb CLI 的账号 token 不落盘、也无法自行
登录，只在「桌面版 spawn CLI 子进程」时通过环境变量注入：
  CODEBUDDY_AUTH_TOKEN / ACC_PRODUCT_CONFIG_V3
本脚本读桌面进程的环境块把这两项抓出来，交给桥注入子进程——
效果等于「桌面版亲自替桥登录」，纯 WorkBuddy 账号，token 随桌面版活着。

用法：
  python tools/workbuddy_token.py            # 打印找到的键名（不打印值）
  python tools/workbuddy_token.py --write    # 写入 .env（覆盖旧的 CODEBUDDY_* 行）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 只关心这两个键；别的抓到也不写
WANTED = ("CODEBUDDY_AUTH_TOKEN", "ACC_PRODUCT_CONFIG_V3")

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010


def _read_env_block(pid: int) -> dict[str, str]:
    """读一个进程的环境变量（x64，NtQueryInformationProcess → PEB → RTL_USER_PROCESS_PARAMETERS）。"""
    k32 = ctypes.windll.kernel32
    ntdll = ctypes.windll.ntdll

    class PBI(ctypes.Structure):
        # x64 PROCESS_BASIC_INFORMATION：ExitStatus(4)+pad(4) 后 PebBaseAddress 在偏移 8。
        # 早期把 PEB 偏移写成 24，读出来恒是 0x8。
        _fields_ = [("ExitStatus", ctypes.c_long),
                    ("PebBaseAddress", ctypes.c_void_p),
                    ("AffinityMask", ctypes.c_void_p),
                    ("BasePriority", ctypes.c_void_p),
                    ("UniqueProcessId", ctypes.c_void_p),
                    ("InheritedFromUniqueProcessId", ctypes.c_void_p)]

    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return {}
    try:
        pbi = PBI()
        if ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None) != 0:
            return {}

        def read(addr: int, size: int) -> bytes:
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, size, ctypes.byref(got)):
                return b""
            return buf.raw[: got.value]

        peb = pbi.PebBaseAddress
        if not peb:
            return {}
        params = int.from_bytes(read(peb + 0x20, 8), "little")
        if not params:
            return {}
        env_ptr = int.from_bytes(read(params + 0x80, 8), "little")
        env_size = int.from_bytes(read(params + 0x3F0, 8), "little")  # EnvironmentSize (Win7+ x64)
        if not env_ptr:
            return {}
        size = min(env_size or 0x8000, 4 * 1024 * 1024)
        raw = read(env_ptr, size)
        # 整块按 UTF-16 解码再按 \x00 切分 —— 手写字节扫描在偶对对齐上容易出错
        try:
            text = raw.decode("utf-16-le", errors="ignore")
        except Exception:  # noqa: BLE001
            return {}
        result: dict[str, str] = {}
        for item in text.split("\x00"):
            if "=" in item:
                key, _, val = item.partition("=")
                if key and not key.startswith("="):
                    result[key] = val
        return result
    finally:
        k32.CloseHandle(h)


def find_credentials() -> dict[str, str]:
    """扫描所有 WorkBuddy.exe 进程，返回第一个带齐凭据的环境片段。"""
    import subprocess

    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WorkBuddy.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) > 1 and parts[0].lower() == "workbuddy.exe":
            try:
                pids.append(int(parts[1]))
            except ValueError:
                continue
    best: dict[str, str] = {}
    for pid in pids:
        env = _read_env_block(pid)
        hits = {k: v for k, v in env.items() if k in WANTED and v.strip()}
        if len(hits) > len(best):
            best = hits
        if len(best) == len(WANTED):
            break
    return best


def write_env(creds: dict[str, str]) -> None:
    """把凭据幂等写进 .env（先清掉旧的同名行，重复执行不会堆叠）。

    以前只过滤 `CODEBUDDY_` 前缀，`ACC_PRODUCT_CONFIG_V3=` 每跑一次就多一行，
    .env 越滚越长；.env 还没创建时还会直接 FileNotFoundError。
    """
    path = ROOT / ".env"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    keys = tuple(creds.keys()) + ("CODEBUDDY_AUTH_TOKEN", "ACC_PRODUCT_CONFIG_V3")
    lines = [
        line for line in text.splitlines()
        if not line.startswith("CODEBUDDY_")
        and not any(line.startswith(f"{k}=") for k in keys)
        and "WorkBuddy CLI 凭据" not in line
    ]
    lines += ["# ---- WorkBuddy CLI 凭据（由 tools/workbuddy_token.py 从桌面进程抓取；桌面版退出即失效，重跑一次即可） ----"]
    lines += [f"{k}={v}" for k, v in sorted(creds.items())]
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def main() -> int:
    creds = find_credentials()
    if not creds:
        print("[x] 没抓到：确认 WorkBuddy 桌面版正在运行（登录着账号）。")
        print("    若刚开还没登录，先在桌面版里登录。")
        return 1
    print("[i] 抓到凭据：" + ", ".join(f"{k}（{len(v)} 字符）" for k, v in sorted(creds.items())))
    if "--write" in sys.argv:
        write_env(creds)
        print("[+] 已写入 .env（值不回显）。桥的 codebuddy 通道现在可用。")
    else:
        print("[i] 加 --write 写入 .env")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
