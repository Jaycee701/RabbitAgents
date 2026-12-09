"""WorkBuddy CLI 登录向导：交互登录 → 验证 → 起桥，一条龙。

为什么需要它
------------
`codebuddy` 的登录是 TUI 里的斜杠命令 `/login`，没有非交互入口
（子命令里没有 login，`-p "/login"` 也不行）。而且它的登录态存在系统
凭据库里，桌面应用登录 ≠ CLI 登录 —— 桥只调 CLI，所以必须让 CLI 自己
完成一次授权。

这个脚本把三件事串起来，用户只需要双击 bat：
  1. 打开 codebuddy 交互终端，让用户输 /login；
  2. 用一条极短 prompt 验证是否真的登录成功（不猜、看实际输出）；
  3. 验证通过后直接起桥常驻，失败就明确报出来，不假装成功。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def find_cli() -> str:
    """找 codebuddy 可执行文件：先 PATH，再 WorkBuddy 自带的 node 目录。"""
    for name in ("codebuddy", "codebuddy.cmd", "cbc", "cbc.cmd"):
        hit = shutil.which(name)
        if hit:
            return hit
    base = Path.home() / ".workbuddy" / "binaries" / "node" / "versions"
    if base.is_dir():
        for d in sorted(base.iterdir(), reverse=True):
            for name in ("codebuddy.cmd", "codebuddy", "cbc.cmd", "cbc"):
                f = d / name
                if f.exists():
                    return str(f)
    return ""


def rule(title: str) -> None:
    print()
    print("=" * 62)
    print(f"  {title}")
    print("=" * 62)


def main() -> int:
    cli = find_cli()
    if not cli:
        print("× 没找到 codebuddy 命令。")
        print("  先装它：npm install -g @tencent-ai/codebuddy-code")
        return 1
    print(f"✓ 找到 CLI：{cli}")

    rule("第 1 步 / 共 3 步：登录")
    print()
    print("  接下来会进入 WorkBuddy 交互终端。请照做：")
    print()
    print("    ① 在输入框输入：  /login")
    print("    ② 按提示完成授权（可能会自动打开浏览器）")
    print("    ③ 看到登录成功的提示后，输入：  /exit")
    print("       （或者连按两次 Ctrl+C 退出）")
    print()
    print("  提示：如果卡住不动，按 Ctrl+C 退出，脚本会继续往下验证。")
    print()
    try:
        input("  按回车进入终端 ...")
    except (EOFError, KeyboardInterrupt):
        pass
    print()
    try:
        subprocess.call([cli], cwd=str(ROOT))
    except KeyboardInterrupt:
        print("\n（已退出交互终端）")
    except OSError as exc:
        print(f"× 启动失败：{exc}")
        return 1

    rule("第 2 步 / 共 3 步：验证登录")
    print()
    print("  正在用一条极短请求确认凭据是否可用（不消耗多少额度）...")
    print()
    try:
        # 与桥同一套干净环境：WorkBuddy 往环境里塞了 HTTP_PROXY，CLI 内部
        # axios 在 setProxy 处会直接抛 TypeError，连验证都跑不完。
        env = dict(os.environ)
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                    "ALL_PROXY", "all_proxy"):
            env.pop(key, None)
        env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] = "1"  # 桌面版只带 lite 产物
        r = subprocess.run(
            [cli, "-p", "只回复两个字：ok"],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
            stdin=subprocess.DEVNULL,  # 非交互模式必须断开 stdin，否则等 EOF
            env=env,
        )
        out = ((r.stdout or "") + (r.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        print("× 验证超时（180 秒）。可能是网络或 CLI 卡住。")
        return 1
    except OSError as exc:
        print(f"× 验证没跑起来：{exc}")
        return 1

    low = out.lower()
    if ("未登录" in out or "not logged in" in low or "unauthorized" in low
            or "authentication required" in low or "/login" in low or "401" in low):
        print("× 仍未登录。常见原因：")
        print("   · 授权没走完就退出了终端")
        print("   · 浏览器授权页被代理拦截")
        print("   · CLI 与 Node 版本不兼容（报错里出现 instanceof / setProxy）")
        print()
        print(f"  CLI 原始输出（前 300 字）：\n  {out[:300]}")
        return 1
    if not out:
        print("× CLI 没有任何输出，无法判断登录状态。")
        return 1

    print("✓ 登录成功，CLI 已能正常响应：")
    print(f"  {out[:200]}")

    rule("第 3 步 / 共 3 步：启动终端桥")
    print()
    print("  所有已配置的终端会一起注册；窗口保持打开即为常驻。")
    print("  关闭窗口或按 Ctrl+C 即停止全部桥。")
    print()
    try:
        subprocess.call([sys.executable, "tools/start_bridges.py", "--headless"], cwd=str(ROOT))
    except KeyboardInterrupt:
        print("\n（桥已停止）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
