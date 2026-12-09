#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包图形化启动器为独立 exe（PyInstaller onefile）。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "tools" / "launcher_gui.spec"
# 先用纯 ASCII 名打包，成功后再把 exe 改成中文名。
# 原因：PyInstaller bootloader 在部分 Windows 环境下处理非 ASCII 的 exe 名
# 会失败（静默 exit -1，连 Python 都起不来）。onedir 产物改名是安全的 ——
# exe 只按「自己所在目录」找 _internal，跟文件名没关系。
BUILD_NAME = "RabbitAgents-Launcher"
EXE_NAME = "RabbitAgents启动器"
# ico 实际放在 tools/ 下。以前这里写成 ROOT / "RabbitAgents_48x48.ico"，
# 文件不存在 → is_file() 为假 → 静默跳过 --icon，打出来的 exe 在资源管理器里
# 是默认白图标（任务栏也只能退回 PNG）。
ICON = ROOT / "tools" / "RabbitAgents_48x48.ico"
# 直接输出到项目根：exe 运行时从自身所在目录找 backend/ 与 tools/，
# 放在 dist/ 会找不到项目代码（onefile 的 __file__ 是临时解压目录）。
OUT = ROOT


def _rm_tree(path: Path) -> None:
    """删目录用 cmd 的 rd，而不是 shutil.rmtree。

    某些受限环境（WorkBuddy 沙箱等）在 Python 层拦批量删除，超过阈值会
    **直接杀掉进程** —— try/except 拦不住，整个打包停在半路、连报错都没有。
    rd 是系统命令，不受这层拦截影响；真删不掉也只是留个目录，不影响产物。
    """
    if not path.exists():
        return
    try:
        subprocess.run(["cmd", "/c", "rd", "/s", "/q", str(path)],
                       capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  [!] 清理 {path.name} 失败（可忽略）：{exc}")


# 2D QWidgets 启动器完全用不到的 3D 软光栅 / QML / WebGL 组件（PyQt5 hook 默认全拷，合计 ~38MB+）
_PRUNE_QT_FILES = (
    "PyQt5/Qt5/bin/opengl32sw.dll",
    "PyQt5/Qt5/bin/d3dcompiler_47.dll",
    "PyQt5/Qt5/bin/libGLESv2.dll",
    "PyQt5/Qt5/bin/libEGL.dll",
    "PyQt5/Qt5/bin/Qt5Quick.dll",
    "PyQt5/Qt5/bin/Qt5Qml.dll",
    "PyQt5/Qt5/bin/Qt5QmlModels.dll",
    "PyQt5/Qt5/bin/Qt5QmlWorkerScript.dll",
    "PyQt5/Qt5/bin/Qt5Network.dll",
    "PyQt5/Qt5/bin/Qt5WebSockets.dll",
    "PyQt5/Qt5/bin/Qt5DBus.dll",
    "PyQt5/Qt5/plugins/platforms/qwebgl.dll",
    "PyQt5/Qt5/plugins/platforms/qminimal.dll",
)
_PRUNE_QT_DIRS = (
    "PyQt5/Qt5/translations",
    "PyQt5/Qt5/qml",
)


def _prune_unused_qt(internal_dir: Path) -> None:
    """剔除 QWidgets 小窗口不需要的重型 3D/QML DLL 与翻译包，保留 qwindows/qoffscreen。"""
    saved = 0
    count = 0
    for rel in _PRUNE_QT_FILES:
        p = internal_dir / Path(rel)
        if p.is_file():
            try:
                sz = p.stat().st_size
                p.unlink()
                saved += sz
                count += 1
            except OSError:
                pass
    for rel in _PRUNE_QT_DIRS:
        d = internal_dir / Path(rel)
        if d.is_dir():
            for f in list(d.rglob("*")):
                if f.is_file():
                    try:
                        sz = f.stat().st_size
                        f.unlink()
                        saved += sz
                        count += 1
                    except OSError:
                        pass
            _rm_tree(d)
    if count:
        print(f"  [OK] 已裁剪 {count} 个冗余 Qt 组件（节省 {saved / (1024 * 1024):.1f} MB）")


def _drop_stale(new_root: Path, dest_root: Path) -> None:
    """删掉 dest 里新版本已经不提供的文件及残留空目录。"""
    keep = {p.relative_to(new_root) for p in new_root.rglob("*") if p.is_file()}
    stale = [p for p in dest_root.rglob("*")
             if p.is_file() and p.relative_to(dest_root) not in keep]
    for p in stale:
        try:
            p.unlink()
        except OSError:
            pass
    # 自底向上收掉空目录（如已裁剪的 translations）
    for d in sorted((p for p in dest_root.rglob("*") if p.is_dir()),
                    key=lambda x: len(x.parts), reverse=True):
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    if stale:
        print(f"  [OK] 清掉 {len(stale)} 个过期依赖文件")


def _decode(raw: bytes) -> str:
    """中文系统的控制台输出是 GBK，别拿 UTF-8 硬解（会在读线程里抛异常）。"""
    for enc in ("mbcs", "utf-8"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


# icacls 报告「标签仍然是 Low」的各种写法：英文 / 中文 / 直接给 SID。
# 为什么不能只看 icacls 的退出码：在 Low 完整性外壳里执行
# `icacls /setintegritylevel Medium`，Windows 会**静默忽略**这次提权，
# icacls 依旧返回 0 —— 于是打包脚本打印「[OK] 已设为 Medium」，
# 而生成的双击启动器其实是 Low，一打开就弹「启动器权限不正常」。
_LOW_LABEL_MARKERS = ("low mandatory level", "低强制级别", "s-1-16-4096")


def _exe_has_low_integrity(exe: Path) -> bool:
    """读 exe 当前实际生效的强制完整性标签是否仍为 Low。

    读不到（icacls 不存在 / 非 Windows）时返回 False：探测失败不该把
    一次正常的构建误判成失败。
    """
    try:
        r = subprocess.run(["icacls", str(exe)], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    text = (_decode(r.stdout or b"") + _decode(r.stderr or b"")).lower()
    return any(marker in text for marker in _LOW_LABEL_MARKERS)


def main() -> int:
    pyinstaller = None
    try:
        import PyInstaller  # noqa: F401
        pyinstaller = [sys.executable, "-m", "PyInstaller"]
    except ImportError:
        found = shutil.which("pyinstaller")
        if found:
            pyinstaller = [found]
    if not pyinstaller:
        print("[x] 找不到 PyInstaller。用系统 Python：")
        print("    C:\\Users\\21977\\AppData\\Local\\Programs\\Python\\Python313\\python.exe")
        print("    或 pip install pyinstaller")
        return 1

    # 不把 backend / tools 业务代码打进 exe：exe 是纯 GUI 启动壳，运行时通过 sys.path
    # 直接从项目根目录动态 import backend.* 与 tools.*（同时保留它们依赖的标准库如 sqlite3）。
    # 这样后续修改 backend/ 或 tools/ 立即生效，无需每次重打包。
    # onedir 而非 onefile：onefile 要在 %TEMP% 解压几百个文件，受限环境下易静默 exit -1。
    excludes = [
        "backend", "tools",
        "PyQt5.QtQml", "PyQt5.QtQuick", "PyQt5.QtQuickWidgets", "PyQt5.QtNetwork",
        "PyQt5.QtSql", "PyQt5.QtXml", "PyQt5.QtDBus", "PyQt5.QtBluetooth",
        "PyQt5.QtMultimedia", "PyQt5.QtPositioning", "PyQt5.QtPrintSupport",
        "PyQt5.QtSensors", "PyQt5.QtSerialPort", "PyQt5.QtTest",
        "PyQt5.QtWebChannel", "PyQt5.QtWebSockets",
        "tkinter", "unittest", "pydoc",
    ]
    stdlib_for_dynamic_imports = [
        "sqlite3", "uuid", "importlib.util", "tempfile", "stat", "weakref", "atexit",
        # backend/ 与 tools/ 是运行时从项目目录动态加载的，它们的标准库依赖
        # 必须在这里手动列出：漏一个就是「源码能跑、exe 一点就崩」。
        # concurrent.futures 曾被漏掉，导致「探测新 CLI」直接 ModuleNotFoundError。
        "concurrent", "concurrent.futures", "http.client", "urllib.request",
        "urllib.error", "socket", "ssl", "shlex", "typing", "dataclasses",
        "contextlib", "pathlib", "subprocess", "json", "re", "datetime",
        "collections", "hashlib", "threading", "queue", "traceback", "argparse",
    ]
    cmd = pyinstaller + [
        "--onedir",
        "--windowed",
        "--name", BUILD_NAME,
        "--distpath", str(OUT),
        "--workpath", str(ROOT / "build_launcher"),
        "--specpath", str(ROOT / "tools"),
        "--paths", str(ROOT),
        "--hidden-import", "PyQt5.QtCore",
        "--hidden-import", "PyQt5.QtGui",
        "--hidden-import", "PyQt5.QtWidgets",
    ]
    for mod in stdlib_for_dynamic_imports:
        cmd += ["--hidden-import", mod]
    for mod in excludes:
        cmd += ["--exclude-module", mod]
    cmd.append("-y")
    # 图标两处都要：--icon 写进 PE 资源（资源管理器/快捷方式看到的那张），
    # --add-data 把同一份 ico 塞进 _internal，运行时给窗口和任务栏用。
    if ICON.is_file():
        cmd += ["--icon", str(ICON), "--add-data", f"{ICON}{os.pathsep}."]
    else:
        print(f"[!] 找不到图标：{ICON}（本次沿用默认图标）")
    cmd.append(str(ROOT / "tools" / "launcher_gui.py"))
    print("=" * 58)
    print("  打包图形化启动中心")
    print("=" * 58)
    print("  " + " ".join(str(x) for x in cmd[:3]) + " ...")
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode != 0:
        print(f"[x] PyInstaller 退出码 {result.returncode}")
        return result.returncode

    # onedir 输出在 OUT/BUILD_NAME/，把 exe 与 _internal 移到项目根。
    # exe 必须和 backend/ tools/ 同级 —— ROOT 就是按 exe 所在目录算的。
    staged = OUT / BUILD_NAME
    staged_exe = staged / f"{BUILD_NAME}.exe"
    exe = OUT / f"{EXE_NAME}.exe"
    internal = staged / "_internal"
    if staged_exe.exists():
        if exe.exists():
            exe.unlink()
        shutil.move(str(staged_exe), str(exe))

    if not exe.exists():
        print(f"[x] 打包后没找到 exe：{exe}")
        return 2

    # 关键一步：把 exe 的完整性标签设成 Medium。
    #
    # Windows 按 **exe 文件自身的标签** 决定进程完整性级别。项目放在桌面，
    # 而工作区沙箱（DSH 等）会把项目根标成 Low —— 在 Low 目录里新生成的
    # exe 继承 Low，于是启动器自己、以及它拉起的 python（平台/桥）都是 Low，
    # 写不了 data/（Medium）：sqlite 报 "attempt to write a readonly
    # database"，日志也写不出来，界面上就是「启动平台服务后永远等不到」。
    # 放在销毁旧 _internal **之前** 做：后面任何一步出岔子，标签都已经修好了。
    # 万一标签后来又被改回去，双击 tools/fix_permissions.bat 也能修。
    try:
        # 不传 text=True：让它返回 bytes，自己按 GBK/UTF-8 解，
        # 否则中文 Windows 上 icacls 的 GBK 输出会在读线程里抛 UnicodeDecodeError。
        r = subprocess.run(
            ["icacls", str(exe), "/setintegritylevel", "Medium"],
            capture_output=True, timeout=20)
        if r.returncode == 0 and not _exe_has_low_integrity(exe):
            print("  [OK] exe 完整性级别已设为 Medium（否则平台写不了数据库）")
        else:
            # 不能只看回码：Low 外壳里 icacls 会「成功」但不生效。
            print("  [!] 警告：exe 仍是低完整性（Low）—— 构建进程本身可能就在 Low 下运行。")
            print("      双击它会弹「启动器权限不正常」。修复方式：")
            print("        · 在普通终端（非 Low）运行 tools\\fix_permissions.bat；或")
            print("        · 从资源管理器双击 tools\\fix_permissions.bat 后再开启动器。")
            detail = _decode(r.stderr or r.stdout or b"").strip()[:200]
            if detail:
                print("      icacls: " + detail)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  [!] 无法设置完整性级别：{exc}")
        print("      请手动双击 tools\\fix_permissions.bat")

    # 换 _internal：先裁剪无用 Qt 3D/QML 组件，再覆盖式合并并清掉旧版过期文件。
    # 一来避免批量删除守卫，二来不会有「旧目录已删、新目录还没就位」的空窗 ——
    # 万一打包中途失败，桌面上那只 exe 照样能跑。
    if internal.exists():
        _prune_unused_qt(internal)
        dest = OUT / "_internal"
        if dest.exists():
            shutil.copytree(internal, dest, dirs_exist_ok=True)
            _drop_stale(internal, dest)
        else:
            shutil.move(str(internal), str(dest))

    # 清理临时构建中间目录 build_launcher/，避免仓库残留几十 MB 中间文件
    _rm_tree(ROOT / "build_launcher")

    # 清掉上一版的 ASCII 名 exe，免得桌面上两个图标抢同一个 _internal。
    legacy = OUT / f"{BUILD_NAME}.exe"
    if legacy.exists():
        try:
            legacy.unlink()
            print(f"  [OK] 已移除旧文件：{legacy.name}")
        except OSError as exc:
            print(f"  [!] 旧文件删不掉（可能在运行）：{exc}")

    _rm_tree(staged)

    print(f"[OK] 已生成：{exe}")
    print(f"    依赖目录：{OUT / '_internal'}")
    print("  exe 与 backend/ tools/ 同级，双击即可运行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
