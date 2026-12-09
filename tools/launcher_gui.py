#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RabbitAgents 图形化启动中心（PyQt5）。

职责（只做三件事，其余交给现有脚本与 HTTP API，保持「只有一套真相」）
--------------------------------------------------------------------
  1. 读本机装了什么 Agent —— 与平台「Agent 应用」目录共用 backend.catalog
     的探测逻辑，两边不会再一个说装了一个说没装；
  2. 启动 / 停止平台（python run.py）与终端桥（tools/start_bridges.py）；
  3. 按平台 Worker 心跳显示真实在线状态（进程活着但没注册不算在线）。

为什么以前「启动平台服务」永远等不到平台
----------------------------------------
HTML/Windows 会按 **exe 文件本身的完整性标签** 决定进程的完整性级别。
本项目放在桌面工作区里，而工作区沙箱（DSH 等）会把项目根目录标成
Low；在 Low 目录里生成的 exe 继承 Low，于是启动器自己就是 Low 进程：
  - Low 进程写不了 data/（Medium），`python run.py` 继承 Low → sqlite 报
    「attempt to write a readonly database」，平台进程秒退；
  - 经由 explorer / wscript / vbs 转发同样继承 Low，日志都写不出来，
    界面上只会看到「已请求启动平台」然后等 30 秒超时。
修法：exe 必须是 Medium。build_launcher.py 打包后会自动设置；万一回归，
双击 tools/fix_permissions.bat 即可。启动器启动时也会检测，Low 就把原因
说清楚并禁用启动按钮，不再假装在启动。

设计边界
--------
- 不下载、不安装任何 CLI：只识别已装的是什么，未安装的显示为灰色。
- 不重写桥逻辑：拉起 tools/start_bridges.py --headless，停止走 stop_all.py。
- 退出时只停「本程序拉起的桥」；平台默认保持运行（有独立的停止按钮）。
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path


def _resolve_root() -> Path:
    """源码模式用 __file__；PyInstaller onedir 用 exe 所在目录。

    onefile 运行时 __file__ 指向临时解压的 _MEIxxxxx，那里没有 backend/。
    所以 exe 必须与项目根目录（backend/ tools/ 所在处）放在一起 —— 这正是
    build_launcher.py 把 exe 输出到项目根的原因。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


ROOT = _resolve_root()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt5.QtCore import (  # noqa: E402
    QPointF, QRectF, QSettings, QSize, Qt, QTimer, QThread, pyqtSignal, pyqtSlot,
)
from PyQt5.QtGui import (  # noqa: E402
    QBrush, QColor, QFont, QIcon, QPainter, QPen, QPixmap, QPolygonF,
)
from PyQt5.QtWidgets import (  # noqa: E402
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------- 主题
def _prefers_dark() -> bool:
    """跟随系统偏好，与平台 theme-boot.js 的 matchMedia 分支等价。"""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as k:
            value, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return int(value) == 0
    except Exception:  # noqa: BLE001 - 非 Windows 或读不到就按浅色
        return False


# 与 frontend/style.css 的 :root / html[data-theme="dark"] 变量一一对应。
THEMES = {
    "light": {
        "bg": "#eff2f6", "bg_soft": "#f6f8fa", "panel": "#ffffff",
        "panel2": "#f7f9fb", "panel3": "#eef2f7",
        "line": "#e4e9ef", "line2": "#d7dee7", "line3": "#c8d1dc",
        "text": "#1b2129", "text2": "#4a5462", "muted": "#8a94a2",
        "accent": "#4f6ef7", "accent_ink": "#3a56d4",
        "ok": "#16a34a", "warn": "#d97a06", "err": "#dc2626",
        "row_hover": "#f3f6fa", "shadow": "rgba(23,35,54,0.06)",
    },
    "dark": {
        "bg": "#0f141b", "bg_soft": "#131922", "panel": "#171e28",
        "panel2": "#1b2330", "panel3": "#212a37",
        "line": "#242e3b", "line2": "#2d3947", "line3": "#3a4757",
        "text": "#e6ecf4", "text2": "#b6c0cd", "muted": "#8a95a4",
        "accent": "#6c86fb", "accent_ink": "#a8b8ff",
        "ok": "#3ddc97", "warn": "#f0a63c", "err": "#f87171",
        "row_hover": "#1d2531", "shadow": "rgba(0,0,0,0.5)",
    },
}


# 中文优先：Windows 上 'Segoe UI' 不含中文字形，放前面会让中文落到
# 另一个字体、与英文不同粗细 —— 观感就是「中英混排发虚」。雅黑 UI 打头。
UI_FONT = "'Microsoft YaHei UI', 'Microsoft YaHei', 'Segoe UI', 'PingFang SC', sans-serif"
MONO_FONT = "'Cascadia Mono', 'JetBrains Mono', Consolas, monospace"


def _font_px(pt: float) -> str:
    """统一用 pt 描述字号，由 Qt 按 DPI 换算，避免 px 在缩放屏上忽大忽小。"""
    return f"{pt:g}pt"


def style_sheet(t: dict) -> str:
    body = _font_px(9.5)
    return f"""
QMainWindow, QWidget {{ background: {t['bg']}; color: {t['text']};
  font-family: {UI_FONT}; font-size: {body}; }}
/* 标签默认透明：否则 QWidget 的底色会在白卡片上留下一条灰蓝色带 */
QLabel {{ background: transparent; color: {t['text']}; }}
QGroupBox {{ border: 1px solid {t['line']}; border-radius: 14px; margin-top: 12px;
  padding: 14px 12px 12px 12px; background: {t['panel']}; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 14px; padding: 0 6px;
  color: {t['muted']}; font-size: {_font_px(9)}; }}
QPushButton {{ background: {t['panel']}; color: {t['text2']};
  border: 1px solid {t['line2']}; border-radius: 9px; padding: 7px 13px;
  font-size: {_font_px(9.5)}; outline: 0; }}
QPushButton:hover {{ border-color: {t['line3']}; color: {t['text']}; background: {t['panel']}; }}
QPushButton:disabled {{ color: {t['muted']}; border-color: {t['line']}; background: {t['panel2']}; }}
QPushButton[primary="true"] {{ background: {t['text']}; border-color: {t['text']};
  color: {t['panel']}; font-weight: 500; }}
QPushButton[primary="true"]:hover {{ background: {t['accent']}; border-color: {t['accent']}; color: #fff; }}
QPushButton[danger="true"] {{ color: {t['err']}; border-color: {t['line2']}; }}
QPushButton[danger="true"]:hover {{ border-color: {t['err']}; color: {t['err']}; }}
/* 表格：去掉选中蓝块与焦点虚线框 —— 行只用于阅读，勾选用第一列的复选框 */
QTableWidget {{ background: {t['panel']}; alternate-background-color: {t['panel2']};
  gridline-color: {t['line']}; border: 0; border-radius: 0;
  selection-background-color: transparent; selection-color: {t['text']};
  outline: 0; font-size: {_font_px(9.5)}; }}
QTableWidget::item {{ padding: 3px 6px; border: 0; }}
QTableWidget::item:selected {{ background: transparent; color: {t['text']}; }}
QTableWidget::item:focus {{ border: 0; outline: 0; }}
QTableWidget:focus {{ outline: 0; border: 0; }}
QHeaderView::section {{ background: {t['panel2']}; color: {t['muted']}; border: 0;
  border-bottom: 1px solid {t['line']}; padding: 6px 8px;
  font-size: {_font_px(9)}; font-weight: 500; }}
QTableWidget QTableCornerButton::section {{ background: {t['panel2']}; border: 0; }}
QCheckBox {{ background: transparent; outline: 0; }}
QPlainTextEdit {{ background: {t['panel']}; color: {t['text2']}; border: 1px solid {t['line']};
  border-radius: 12px; font-family: {MONO_FONT}; font-size: {_font_px(8.5)}; }}
QProgressBar {{ border: 1px solid {t['line']}; border-radius: 6px; background: {t['panel2']};
  text-align: center; max-height: 6px; }}
QProgressBar::chunk {{ background: {t['accent']}; border-radius: 5px; }}
QFrame[role="brand"] {{ background: {t['panel']}; border: 1px solid {t['line']}; border-radius: 14px; }}
QFrame[role="hline"] {{ background: {t['line']}; max-height: 1px; border: 0; }}
QScrollBar:vertical {{ width: 10px; background: transparent; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {t['line3']}; border-radius: 4px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ height: 10px; background: transparent; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {t['line3']}; border-radius: 4px; min-width: 24px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
"""


PLATFORM_URL = "http://127.0.0.1:8000"

# 本机回环检测：端口没开时 Windows 上 1.5s 超时实测要 2.1s 才返回，
# 每轮两次请求就把主线程钉死 4 秒 —— 这是「很卡」的真正原因。
HTTP_TIMEOUT = 1.5

# 本地请求一律绕过系统代理：WorkBuddy 会往 HTTP_PROXY 塞自己的服务代理，
# 即使有 NO_PROXY 也每次多花 80ms；没有 NO_PROXY 的机器上更会被劫持成 502，
# 表现为「平台明明在跑，GUI 却说离线」。（同 start_bridges.py 的 _OPENER。）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(path: str, timeout: float = HTTP_TIMEOUT):
    try:
        with _OPENER.open(PLATFORM_URL + path, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return 0, {}


def http_json_method(method: str, path: str, body: dict | None = None,
                     timeout: float = 3.0):
    data = json.dumps(body or {}).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        PLATFORM_URL + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def port_busy(port: int = 8000) -> bool:
    """端口是否有人监听。比发 HTTP 快得多：Windows 对关闭的端口要等满超时。"""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def platform_online() -> bool:
    # 先探端口：端口没开就绝对没平台，省掉一次注定超时的 HTTP
    if not port_busy(8000):
        return False
    code, _ = http_json("/api/health")
    return code == 200


def workers_by_name() -> dict[str, dict]:
    _, data = http_json("/api/workers")
    return {str(w.get("name") or ""): w for w in (data.get("workers") or [])
            if isinstance(w, dict)}


def agents_by_provider() -> dict[str, list[dict]]:
    """平台 Agent 池按 provider 归组。endpoint=cli://xxx，旧数据 provider 在 meta。"""
    code, data = http_json("/api/agents")
    out: dict[str, list[dict]] = {}
    if code != 200:
        return out
    for row in data.get("agents") or []:
        if not isinstance(row, dict):
            continue
        endpoint = str(row.get("endpoint") or "")
        provider = ""
        if endpoint.startswith("cli://"):
            provider = endpoint.split("://", 1)[1].split("/", 1)[0].strip().lower()
        if not provider:
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            provider = str(meta.get("provider") or "").strip().lower()
        if provider:
            out.setdefault(provider, []).append(row)
    return out


# ---------------------------------------------------------------- 完整性
def process_integrity_rid() -> int | None:
    """当前进程的完整性级别 RID：0x1000=Low，0x2000=Medium，0x3000=High。

    为什么必须查：Low 进程写不了 data/（Medium），平台/桥的子进程也继承
    Low —— 所有「启动失败」的根因都落在这里。启动器据此提前把话说明白，
    而不是让用户等 30 秒后看到一句「平台没响应」。
    """
    try:
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
        advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008,
                                         ctypes.byref(token)):
            return None
        try:
            size = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(size))
            if not size.value:
                return None
            buf = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, 25, buf, size,
                                                ctypes.byref(size)):
                return None
            # TOKEN_MANDATORY_LABEL { SID_AND_ATTRIBUTES Label; }
            sid = ctypes.c_void_p.from_buffer(buf).value
            if not sid:
                return None
            count = advapi32.GetSidSubAuthorityCount(sid)[0]
            if count < 1:
                return None
            return int(advapi32.GetSidSubAuthority(sid, count - 1)[0])
        finally:
            kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001 - 查不到就不阻断，交给实际写入结果
        return None


LOW_INTEGRITY = 0x1000
MEDIUM_INTEGRITY = 0x2000


def is_low_integrity() -> bool:
    rid = process_integrity_rid()
    return bool(rid is not None and rid < MEDIUM_INTEGRITY)


def pid_alive(pid: int) -> bool:
    """PID 是否还活着（不做字符串匹配，也不碰别的进程）。"""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        from ctypes import wintypes
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = wintypes.DWORD(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok and code.value == 259)  # STILL_ACTIVE
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- Python
def _python_exe() -> str:
    """找系统 Python 来跑平台/桥脚本。

    exe 模式下 sys.executable 是启动器自己（不是 python），拿它去跑脚本
    等于把 run.py 当 GUI 再开一遍。源码模式下直接用当前解释器最稳。
    """
    if not getattr(sys, "frozen", False):
        return sys.executable
    import shutil
    # 先找常规安装位置：PATH 上第一个 python 可能是某个工具的嵌入式解释器
    # （本机实测是 WorkBuddy 的裸 Python），不一定适合跑平台与桥。
    candidates = [
        Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python313" / "python.exe",
        Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python312" / "python.exe",
        Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python311" / "python.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    for name in ("python.exe", "python"):
        found = shutil.which(name)
        if found:
            return found
    return "python"


PYTHON = _python_exe()


def _probe_writable(d: Path) -> tuple[bool, str]:
    """目录能否真的写入一个文件，失败时返回原因（诊断用，别吞异常）。"""
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"mkdir 失败 {type(exc).__name__}: {exc}"
    probe = d / f".write_probe_{os.getpid()}"
    try:
        probe.write_text("1", encoding="utf-8")
    except OSError as exc:
        return False, f"写入失败 {type(exc).__name__}: {exc.strerror or exc}"
    try:
        probe.unlink()
    except OSError:
        pass  # 删不掉不影响可写结论
    return True, ""


def _try_writable(d: Path) -> bool:
    return _probe_writable(d)[0]


def _state_dir() -> Path:
    """运行时可写目录：优先 %LOCALAPPDATA%\\RabbitAgents。

    为什么不直接写项目里的 data/：本项目常放在桌面，桌面可能被受控文件夹
    访问、企业策略或安全软件保护；日志与心跳属于诊断副产物，不值得为它
    赌目标机器的目录权限。
    """
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("TEMP")):
        if base:
            p = Path(base) / "RabbitAgents"
            if _try_writable(p):
                return p
    return ROOT / "data"  # 兜底：源码模式或受限环境


STATE_DIR = _state_dir()


# ---------------------------------------------------------------- 控件
class _CheckBox(QCheckBox):
    """自绘复选框：圆角方块 + 白色对勾，全程没有焦点虚线框。

    Qt 默认的 Windows 风格在选中/聚焦时会画一个蓝色方框和一圈虚线，
    在表格里非常突兀（用户反馈的「很丑的蓝色框框」）。自绘 18px 的
    圆角方块，颜色跟随主题，任何 DPI 下都清晰。
    """

    def __init__(self, theme_getter, parent=None):
        super().__init__(parent)
        self._theme = theme_getter
        self.setFixedSize(18, 18)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)

    def sizeHint(self):
        return QSize(18, 18)

    def paintEvent(self, _event):
        t = self._theme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(1.5, 1.5, 15.0, 15.0)
        enabled = self.isEnabled()
        if self.isChecked():
            fill = QColor(t["accent"]) if enabled else QColor(t["line3"])
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(fill))
            p.drawRoundedRect(rect, 4.5, 4.5)
            pen = QPen(QColor("#ffffff"), 1.9)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPolyline(QPolygonF([
                QPointF(5.0, 9.2), QPointF(7.9, 12.0), QPointF(13.1, 5.6)]))
        else:
            border = QColor(t["line3"]) if enabled else QColor(t["line"])
            p.setPen(QPen(border, 1.4))
            p.setBrush(QBrush(QColor(t["panel"])))
            p.drawRoundedRect(rect, 4.5, 4.5)
        p.end()


class _CheckCell(QWidget):
    """复选框所在的单元格：点空白处也能切换，观感像一整行可勾选。"""

    def __init__(self, box: _CheckBox, parent=None):
        super().__init__(parent)
        self.box = box
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addStretch(1)
        lay.addWidget(box)
        lay.addStretch(1)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.box.isEnabled():
            self.box.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class _LogTail:
    """增量跟读一个日志文件，给界面提供「子进程输出」。

    子进程的输出直接写文件而不是管道：启动器关掉之后，平台/桥还能继续
    往文件里写。用管道的话没人读，缓冲区一满子进程就卡死 —— 这是常驻
    看护进程最不该踩的坑。
    """

    def __init__(self, path: Path, keep: int = 80):
        self.path = path
        self.pos = 0
        self.rest = b""  # 二进制半行残留：多字节字符不能被截断在两段之间
        self.lines: deque[str] = deque(maxlen=keep)
        self.skip_existing()

    def skip_existing(self) -> None:
        """只跟新内容：上次运行的日志不要整段倒进界面。"""
        try:
            self.pos = self.path.stat().st_size
        except OSError:
            self.pos = 0
        self.rest = b""

    def begin(self, header: str):
        """截断并写入分隔行，返回可交给 Popen 的写句柄（调用方随后关闭）。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.pos = 0
        self.rest = b""
        self.lines.clear()
        fh = open(self.path, "w", encoding="utf-8", errors="replace")
        fh.write(header + "\n")
        fh.flush()
        return fh

    @staticmethod
    def _decode(raw: bytes) -> str:
        """按行解码：先 UTF-8，失败再 GBK。

        平台/桥由启动器拉起时写 UTF-8；但用户也可能用「start-platform.bat」
        或外部命令启动（GBK），旧日志里还可能是两种编码混在一起。
        整段用 UTF-8 errors=replace 读会把中文全变成「■」，只能逐行试。
        """
        for enc in ("utf-8", "gbk"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "replace")

    def read(self) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.pos:  # 被截断/轮换
            self.pos = 0
            self.rest = b""
        if size == self.pos:
            return []
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.pos)
                chunk = fh.read()
                self.pos = fh.tell()
        except OSError:
            return []
        data = self.rest + chunk
        self.rest = b""
        parts = data.split(b"\n")
        if not data.endswith(b"\n"):
            # 最后一段可能是半行（也可能是一个多字节字符的前半截），下次再拼
            self.rest = parts.pop() if parts else b""
        out: list[str] = []
        for raw in parts:
            raw = raw.rstrip(b"\r")
            if not raw.strip():
                continue
            line = self._decode(raw)
            self.lines.append(line)
            out.append(line)
        return out


class _Poller(QThread):
    """后台轮询平台状态，结果用信号送回主线程。

    Qt 控件只能在主线程碰，所以网络 I/O 必须在这里做完再 emit。
    离线退避：失败一次后拉长到 6s，避免每 2s 撞一次超时。
    """

    sampled = pyqtSignal(bool, bool, object, str, dict, dict)
    # (平台在线, 端口被占, 桥看护信息, 平台库目录, {worker name: row}, {provider: [agent]})

    def __init__(self, parent=None, data_dir: str = ""):
        super().__init__(parent)
        self._stop = False
        self.background_mode = False  # 窗口最小化或失焦时自动降频，减少后台唤醒
        self.data_dir = data_dir or str(ROOT / "data")

    def _supervisor_info(self) -> tuple[int, set[str]] | None:
        """读 pidfile 判断桥看护是否在跑（后台线程里做，不占 UI）。"""
        try:
            data = json.loads((Path(self.data_dir) / "bridges.pid").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pid = int(data.get("supervisor") or 0)
        if not pid_alive(pid):
            return None
        return pid, {str(k) for k in (data.get("bridges") or {})}

    def _pause(self, seconds: float):
        deadline = time.monotonic() + seconds
        while not self._stop and time.monotonic() < deadline:
            self.msleep(100)

    def run(self):
        while not self._stop:
            # 一次采样把 UI 主线程需要的东西全算完：在线判定、端口、桥看护、
            # 平台实际库目录。以前 _set_badge() 在 UI 线程里再 port_busy()
            # + 读 pidfile + pid_alive()，每轮都可能有几十~百毫秒卡顿。
            code, health = (0, {})
            # 先探端口再发 HTTP（与 platform_online 同口诉），但只做一次：
            # 以前 platform_online() 里发一次、这里再发一次，每轮两个请求。
            listening = port_busy(8000)
            if listening:
                code, health = http_json("/api/health", timeout=2.0)
            online = code == 200
            health_db_dir = ""
            if online:
                db = str((health or {}).get("db") or "")
                health_db_dir = str(Path(db).parent) if db else ""
            port_in_use = True if online else listening
            if health_db_dir:
                self.data_dir = health_db_dir
            supervisor = self._supervisor_info()
            workers = workers_by_name() if online else {}
            agents = agents_by_provider() if online else {}
            if self._stop:
                break
            self.sampled.emit(online, bool(port_in_use), supervisor, health_db_dir, workers, agents)
            if online:
                interval = 6.0 if self.background_mode else 2.0
            else:
                interval = 10.0 if self.background_mode else 6.0
            self._pause(interval)

    def stop(self):
        self._stop = True
        self.wait(1500)


class _StopWorker(QThread):
    """后台执行「停止平台 / 停止桥」，完成后再回主线程更新界面。

    为什么必须异步：stop_all 要起子进程（netstat / taskkill / python），
    旧版在 Qt 主线程里同步 `subprocess.run`，点一下窗口就是几秒无响应 ——
    用户看到的就是「卡住」。这里把等待挪到线程，主线程只显示进度条。
    """

    done = pyqtSignal(str, bool, str)  # (tag, ok, message)

    def __init__(self, tag: str, fn, parent=None):
        super().__init__(parent)
        self._tag = tag
        self._fn = fn

    def run(self):
        try:
            ok, msg = self._fn()
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        self.done.emit(self._tag, bool(ok), str(msg))


class _PlatformPrepWorker(QThread):
    """后台执行启动平台前的子进程预检（Python 校验 / 目录写探测 / WAL 自愈）。

    旧版在 Qt 主线程里连续跑 2~3 个 `python -c` 子进程，点「启动平台服务」瞬间
    界面会卡死 1~3 秒；挪到后台线程后点击即刻显示进度条，零卡顿。
    """

    done = pyqtSignal(dict)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn())
        except Exception as exc:  # noqa: BLE001
            self.done.emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


class _ProbeWorker(QThread):
    """后台跑协议探测。

    探测要实际执行外部 CLI（--help + 一句提示词），单次最长 20 秒；
    放在主线程里点一下窗口就是二十秒假死，用户会以为程序挂了。
    """

    done = pyqtSignal(object)  # probe 的返回 dict；异常也包成 dict

    def __init__(self, bin_path: str, parent=None):
        super().__init__(parent)
        self._bin = bin_path

    def run(self):
        try:
            from tools import probe_protocol
            self.done.emit(probe_protocol.probe(self._bin))
        except Exception as exc:  # noqa: BLE001
            self.done.emit({"ok": False, "warning": f"{type(exc).__name__}: {exc}",
                            "config": None, "evidence": [], "confidence": "low"})


class _ProbeDialog(QDialog):
    """探测新 CLI 的通用通道协议，确认后写入配置与终端表。

    下拉里列目录中 `can_generic` 的条目（有确定的 id，写进 bridges.json 的是
    `catalog-<id>`）；选「手动填写可执行文件」时按可执行文件名生成
    `custom-<名>` 接入目录外 CLI —— 探测成功就能存，不是死胡同。
    """

    def __init__(self, parent=None, probe_fn=None):
        super().__init__(parent)
        self.setWindowTitle("探测并接入新 CLI")
        self.setMinimumWidth(620)
        self._probe_fn = probe_fn      # 测试可注入；生产走 _ProbeWorker
        self._worker = None
        self._result: dict | None = None
        # 目录扫描（含逐个 CLI 探路径）很重：一次构造只扫一遭，下拉切换不再重扫。
        self._entries: list[dict] = self._generic_entries()

        lay = QVBoxLayout(self)
        tip = QLabel(
            "选择目录里标「需适配」的 CLI，或直接填可执行文件路径。\n"
            "探测会实际执行一次该 CLI（--help + 一句「回复两个字：就绪」），"
            "只读不改文件，单次最长 20 秒。")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        form = QFormLayout()
        self.combo = QComboBox()
        self.combo.addItem("（手动填写可执行文件）", "")
        for entry in self._entries:
            self.combo.addItem(f"{entry['name']}  ·  {entry.get('generic_bin') or entry.get('cli')}",
                               entry["id"])
        self.combo.currentIndexChanged.connect(self._on_pick)
        form.addRow("目录条目", self.combo)

        self.edit_bin = QLineEdit()
        self.edit_bin.setPlaceholderText("opencode 或 C:\\path\\to\\cli.exe")
        form.addRow("可执行文件", self.edit_bin)
        lay.addLayout(form)

        self.btn_probe = QPushButton("开始探测")
        self.btn_probe.clicked.connect(self._start_probe)
        lay.addWidget(self.btn_probe)

        self.out = QTextBrowser()
        self.out.setMinimumHeight(190)
        self.out.setOpenExternalLinks(False)
        lay.addWidget(self.out)

        self.buttons = QDialogButtonBox()
        self.btn_apply = self.buttons.addButton("写入并接入", QDialogButtonBox.AcceptRole)
        self.buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        self.btn_apply.setEnabled(False)
        self.btn_apply.clicked.connect(self._apply)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)

    @staticmethod
    def _generic_entries() -> list[dict]:
        """目录里既没内置协议、又能走通用通道的条目。"""
        try:
            from backend import catalog
            return [x for x in catalog.list_all().get("catalog", [])
                    if x.get("can_generic") and not x.get("supported")]
        except Exception:  # noqa: BLE001 - 目录读不到就不给下拉，不挡手填
            return []

    def _on_pick(self, _idx: int):
        eid = self.combo.currentData()
        if not eid:
            return
        for entry in self._entries:
            if entry["id"] == eid:
                # 本机已扫到的真实路径优先（含别名 / 非 PATH 目录），否则用目录预设命令名
                self.edit_bin.setText(str(entry.get("path") or entry.get("generic_bin")
                                          or entry.get("cli") or ""))
                break

    def _start_probe(self):
        bin_path = self.edit_bin.text().strip()
        if not bin_path:
            QMessageBox.warning(self, "缺少可执行文件", "先填可执行文件名或完整路径。")
            return
        self.btn_probe.setEnabled(False)
        self.btn_apply.setEnabled(False)
        self._result = None
        self.out.setPlainText(f"正在探测 {bin_path} …（最长 20 秒）")

        if self._probe_fn is not None:      # 测试注入：同步跑
            self._on_done(self._probe_fn(bin_path))
            return
        self._worker = _ProbeWorker(bin_path, self)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_done(self, result: dict):
        self._result = result
        self.btn_probe.setEnabled(True)
        cfg = result.get("config") or {}
        ok = bool(result.get("ok"))
        conf = result.get("confidence") or "low"
        lines = [f"置信度：{conf}    {'探测成功' if ok else '未拿到正文，请人工确认'}", ""]
        for ev in result.get("evidence") or []:
            lines.append(f"· {ev}")
        if result.get("warning"):
            lines += ["", f"⚠ {result['warning']}"]
        lines += ["", "建议配置：",
                  f"  bin        : {cfg.get('bin') or '-'}",
                  f"  args       : {' '.join(cfg.get('args') or []) or '（空）'}",
                  f"  prompt_via : {cfg.get('prompt_via') or '-'}",
                  f"  output     : {cfg.get('output') or '-'}",
                  f"  text_path  : {cfg.get('text_path') or '（留空自动找）'}"]
        self.out.setPlainText("\n".join(lines))
        # 只有拿到配置才允许写入；低置信度仍可写，但让用户自己决定
        self.btn_apply.setEnabled(bool(cfg.get("bin")))

    def _apply(self):
        eid = self.combo.currentData()
        cfg = (self._result or {}).get("config") or {}
        bin_path = str(cfg.get("bin") or self.edit_bin.text().strip())
        if not bin_path:
            QMessageBox.warning(self, "缺少可执行文件", "先填可执行文件名或完整路径并完成探测。")
            return
        payload = {
            "id": eid,
            "bin": bin_path,
            "args": cfg.get("args") or [],
            "prompt_via": cfg.get("prompt_via") or "argv",
            "output": cfg.get("output") or "text",
            "text_path": cfg.get("text_path") or "",
        }
        try:
            from backend import catalog
            if eid:
                r = catalog.add_generic(eid, payload)
            else:
                # 目录外的 CLI（qwen / aider / 自研工具…）：按可执行文件名生成 custom-<名> 接入
                r = catalog.add_custom_generic(bin_path, payload)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "写入失败",
                                 f"{type(exc).__name__}: {exc}\n\n"
                                 f"可改到控制台「Agent 池 → 发现与接入」里接入。")
            return
        term_name = str(((r or {}).get("terminal") or {}).get("name") or bin_path)
        QMessageBox.information(
            self, "已写入",
            f"已写入配置与终端表：{term_name}（{bin_path}）\n\n"
            f"下一步：回主窗口点「4 启动桥服务」，桥起来后 Agent 池才会出现这个 Agent。")
        self._applied = True
        self.accept()

    def closeEvent(self, event):
        if self._worker is not None and self._worker.isRunning():
            try:
                self._worker.done.disconnect(self._on_done)
            except (TypeError, RuntimeError):
                pass
            self._worker.wait(2000)
        super().closeEvent(event)


class LauncherWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        suffix = " [exe]" if getattr(sys, "frozen", False) else ""
        self.setWindowTitle(f"RabbitAgents · 启动中心{suffix}")
        self.setMinimumSize(1000, 660)
        self.resize(1140, 740)
        self.settings = QSettings("RabbitAgents", "Launcher")
        saved = str(self.settings.value("theme", "") or "")
        if saved in ("light", "dark"):
            self.theme_name = saved
        else:
            self.theme_name = "dark" if _prefers_dark() else "light"
        self.theme = THEMES[self.theme_name]
        self.setStyleSheet(style_sheet(self.theme))

        self.agents: dict[str, dict] = {}       # provider → discovery 结果
        self._checked: dict[str, bool] = {}     # provider → 勾选状态（跨重扫保留）
        self._rows: dict[str, int] = {}         # provider → 表格行
        self._terminals: dict[str, dict] = {}   # provider → bridges.json 终端
        self._online: bool | None = None
        self._workers: dict[str, dict] = {}
        self._agents: dict[str, list[dict]] = {}
        self._low_il = is_low_integrity()
        self._data_dir = str(ROOT / "data")
        self._icon_cache: dict[str, QIcon] = {}
        self._platform_tail = _LogTail(self._platform_log(), keep=80)
        self._bridge_tail = _LogTail(STATE_DIR / "bridges.log", keep=80)
        self._platform_proc: subprocess.Popen | None = None
        self.bridge_proc: subprocess.Popen | None = None
        self._busy_state = False
        self._port_busy = False          # 由 _Poller 在后台算好，UI 线程只读
        self._supervisor_live = None     # 同上：后台读 pidfile + pid_alive
        self._last_bridge_start = 0.0
        self._last_heartbeat_write = 0.0
        self._stop_workers: list[_StopWorker] = []
        self._platform_prep_worker: _PlatformPrepWorker | None = None

        self._build_ui()
        self._refresh_scan(initial=True, log_line=True)

        self._log_timer = QTimer(self)
        self._log_timer.setInterval(700)
        self._log_timer.timeout.connect(self._tick_logs)
        self._log_timer.start()

        self.poller = _Poller(self, data_dir=self._data_dir)
        self.poller.sampled.connect(self._on_sample)
        self.poller.start()

        if self._low_il:
            self._log("检测到启动器运行在低完整性（Low IL）：平台与桥无法写入数据目录。")
            self._log("请双击 tools\\fix_permissions.bat 修复后重新打开；在此之前启动按钮已禁用。")
            QTimer.singleShot(400, self._warn_low_integrity)
        else:
            self._log("启动中心就绪。按右侧 1→4 走：扫描本机 Agent → 安装终端表 → 启动平台 → 启动桥服务。")

    # ------------------------------------------------------------ 图标 / 主题
    def _short_path(self, p: str) -> str:
        try:
            home = str(Path.home())
            if p.lower().startswith(home.lower()):
                return "~" + p[len(home):]
        except (OSError, ValueError):
            pass
        return p

    def _asset(self, name: str) -> Path | None:
        p = ROOT / "frontend" / "assets" / name
        return p if p.is_file() else None

    def _logo_pixmap(self, size: int = 128) -> QPixmap | None:
        p = self._asset("rabbit-logo-128.png") or self._asset("rabbit-logo-256.png")
        if not p:
            return None
        pm = QPixmap(str(p))
        return pm if not pm.isNull() else None

    _ICON_FILES = {
        "dsh": "deepseek.png", "claude": "claude.png", "pi": "pi.png",
        "codex": "codex.png", "gemini": "gemini.png", "codebuddy": "workbuddy.png",
        # 通用通道按 generic_id 细分：同一 provider 可能对应多个 CLI
        "generic:grok-build": "grok.png",
        "generic:antigravity": "antigravity.png",
    }

    @staticmethod
    def _letter_pixmap(letter: str, color: str, size: int = 22) -> QPixmap:
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor(color)))
        p.drawRoundedRect(QRectF(0.5, 0.5, size - 1, size - 1), 6, 6)
        font = QFont("Microsoft YaHei UI", int(size * 0.52), QFont.Bold)
        p.setFont(font)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(0, 0, size, size), Qt.AlignCenter, letter.upper())
        p.end()
        return pm

    def _provider_icon(self, provider: str) -> QIcon:
        # generic 终端要按 generic_id 找图标：provider 都是 "generic"，
        # 只按 provider 查会全部退化成首字母徽章。
        key = provider
        if provider == "generic" or provider.startswith("generic:"):
            term = self._terminals.get(provider) or {}
            gid = str(term.get("generic_id") or term.get("catalog_id") or "")
            if not gid and provider.startswith("generic:"):
                gid = provider.split(":", 1)[1]
            key = f"generic:{gid}"
        if key not in self._icon_cache:
            name = self._ICON_FILES.get(key) or self._ICON_FILES.get(provider)
            p = self._asset(name) if name else None
            pm = QPixmap(str(p)) if p else QPixmap()
            if pm.isNull():
                # 目录里没有专属图标（如 gemini）时画一个字母徽章，别留空白
                label_seed = (self.agents.get(provider) or {}).get("name") or provider
                pm = self._letter_pixmap(str(label_seed)[:1], self.theme["accent"], 22)
            self._icon_cache[key] = QIcon(
                pm.scaled(22, 22, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        return self._icon_cache[key]

    def _toggle_theme(self):
        self.theme_name = "dark" if self.theme_name == "light" else "light"
        self.settings.setValue("theme", self.theme_name)
        self.theme = THEMES[self.theme_name]
        self.setStyleSheet(style_sheet(self.theme))
        self.btn_theme.setText("深色" if self.theme_name == "light" else "浅色")
        # 图标是按主题配色生成的，重扫一次最稳（本地扫描 <30ms）
        self._icon_cache.clear()
        self._refresh_scan(log_line=False)
        self._set_badge(getattr(self, "_online", None))
        self._update_hint()
        if self._online:
            self._update_summary()

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(14)

        # 品牌区：平台同款 logo + 标题 + 主题切换 + 平台状态
        head = QHBoxLayout()
        brand = QFrame()
        brand.setProperty("role", "brand")
        brand.setFixedHeight(52)
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(10, 6, 14, 6)
        bl.setSpacing(10)
        logo = QLabel()
        logo.setFixedSize(34, 34)
        logo.setScaledContents(True)
        pm = self._logo_pixmap(128)
        if pm:
            logo.setPixmap(pm.scaled(34, 34, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        bl.addWidget(logo)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        title = QLabel("RabbitAgents")
        f = QFont(); f.setPointSize(15); f.setBold(True); title.setFont(f)
        self.sub_label = QLabel("LAUNCH CENTER")
        texts.addWidget(title)
        texts.addWidget(self.sub_label)
        bl.addLayout(texts)
        head.addWidget(brand)

        self.tip_label = QLabel("识别本机已装 Agent · 选择要启动的桥 · 按心跳显示真实在线")
        self.tip_label.setWordWrap(False)
        head.addSpacing(12)
        head.addWidget(self.tip_label, 1)
        self.btn_theme = QPushButton("深色" if self.theme_name == "light" else "浅色")
        self.btn_theme.setToolTip("切换主题（与平台一致）")
        self.btn_theme.setFocusPolicy(Qt.NoFocus)
        self.btn_theme.clicked.connect(self._toggle_theme)
        head.addWidget(self.btn_theme)
        self.platform_badge = QLabel("平台检测中…")
        self.platform_badge.setAlignment(Qt.AlignCenter)
        head.addWidget(self.platform_badge)
        lay.addLayout(head)

        # 主区：左列表 右操作
        mid = QHBoxLayout()
        mid.setSpacing(14)

        left = QGroupBox("本机已安装的 Agent（勾选要启动的桥）")
        ll = QVBoxLayout(left)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["启动", "Agent", "状态", "CLI 路径"])
        self.table.verticalHeader().setVisible(False)
        # 行只用于阅读：不让它进入选中态，否则会画出一整条蓝色高亮 + 虚线焦点框
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setAlternatingRowColors(True)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setWordWrap(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.Fixed)
        hh.setSectionResizeMode(2, QHeaderView.Fixed)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 54)
        self.table.setColumnWidth(1, 196)
        self.table.setColumnWidth(2, 116)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        ll.addWidget(self.table)
        mid.addWidget(left, 3)

        right = QGroupBox("操作（按顺序）")
        rl = QVBoxLayout(right)
        rl.setSpacing(9)
        # 顺序就是用户实际要走的步骤：先看本机有什么 → 写进终端表 → 起平台
        # → 起桥 → 看控制台；最后一步把桥和平台一起关掉。
        self.btn_scan = QPushButton("1  扫描本机 Agent")
        self.btn_scan.setToolTip("重新扫描本机已安装的 Agent CLI（命令行）")
        self.btn_probe = QPushButton("探测新 CLI 并接入")
        self.btn_probe.setToolTip(
            "目录里没有内置协议的 CLI（OpenCode / OpenClaw / Hermes / Qwen Code / "
            "Aider / Grok Build / MiniMax Code / Antigravity）点这里：\n"
            "实际跑一次探测参数与输出格式，确认后写入通用通道配置；"
            "也可直接填目录外的可执行文件（如 cursor-agent）按 custom-<名> 接入")
        self.btn_rebuild = QPushButton("2  按本机 Agent 安装终端表")
        self.btn_rebuild.setToolTip("按本机已安装的 Agent 重建 bridges.json，并同步平台 Agent 池")
        line1 = QFrame()
        line1.setProperty("role", "hline")
        line1.setFixedHeight(1)
        self.btn_platform = QPushButton("3  启动平台服务")
        self.btn_platform.setToolTip("启动 python run.py（本程序直接拉起，失败会显示完整错误）")
        self.btn_start = QPushButton("4  启动桥服务")
        self.btn_start.setProperty("primary", True)
        self.btn_start.setToolTip("启动勾选的 Agent 桥；平台没起时会先问你要不要启动平台")
        self.btn_console = QPushButton("5  打开控制台网页")
        self.btn_console.setToolTip("在浏览器打开 http://127.0.0.1:8000")
        line2 = QFrame()
        line2.setProperty("role", "hline")
        line2.setFixedHeight(1)
        self.btn_shutdown = QPushButton("6  关闭平台与桥")
        self.btn_shutdown.setProperty("danger", True)
        self.btn_shutdown.setToolTip("先停掉全部终端桥，再关闭平台服务")
        for b in (self.btn_scan, self.btn_probe, self.btn_rebuild):
            b.setMinimumHeight(34)
            b.setFocusPolicy(Qt.NoFocus)
            rl.addWidget(b)
        rl.addWidget(line1)
        for b in (self.btn_platform, self.btn_start, self.btn_console):
            b.setMinimumHeight(36)
            b.setFocusPolicy(Qt.NoFocus)
            rl.addWidget(b)
        rl.addWidget(line2)
        self.btn_shutdown.setMinimumHeight(36)
        self.btn_shutdown.setFocusPolicy(Qt.NoFocus)
        rl.addWidget(self.btn_shutdown)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        rl.addWidget(self.progress)
        rl.addStretch(1)
        self.hint_label = QLabel("")
        self.hint_label.setWordWrap(True)
        rl.addWidget(self.hint_label)
        mid.addWidget(right, 1)
        lay.addLayout(mid, 3)

        # 状态 / 日志
        status = QGroupBox("运行状态（按平台 Worker 心跳，不是进程存活）")
        sl = QVBoxLayout(status)
        self.status_label = QLabel("正在检测平台…")
        self.status_label.setMinimumHeight(22)
        self.status_label.setTextFormat(Qt.RichText)
        sl.addWidget(self.status_label)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(400)
        self.log.setMinimumHeight(84)
        sl.addWidget(self.log, 1)
        lay.addWidget(status, 2)

        self.btn_scan.clicked.connect(lambda: self._refresh_scan(log_line=True))
        self.btn_probe.clicked.connect(self._open_probe)
        self.btn_rebuild.clicked.connect(self._rebuild)
        self.btn_platform.clicked.connect(self._start_platform)
        self.btn_start.clicked.connect(self._start_bridges)
        self.btn_console.clicked.connect(self._open_console)
        # clicked 自带 checked:bool，不带参数的 lambda 明确吃掉它
        self.btn_shutdown.clicked.connect(lambda: self._stop_all())
        self._busy(False)  # 同步按钮初始状态（含低完整性时的禁用）
        self._update_hint()

    # ------------------------------------------------------------ helpers
    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log.appendPlainText(f"[{ts}] {msg}")

    def _busy(self, busy: bool):
        self._busy_state = busy
        for b in (self.btn_scan, self.btn_rebuild, self.btn_platform,
                  self.btn_start, self.btn_shutdown):
            b.setDisabled(busy or self._low_il)
        self.progress.setVisible(busy)
        self._set_badge(self._online)

    def _tick_logs(self):
        """把平台 / 桥的新输出搬进界面日志。"""
        for line in self._platform_tail.read():
            self.log.appendPlainText(f"[平台] {line}")
        for line in self._bridge_tail.read():
            self.log.appendPlainText(f"[桥] {line}")

    # ------------------------------------------------------------ Python / 数据目录
    _python_ok: bool = False

    def _probe_child(self, d: Path) -> tuple[bool, str]:
        """用**子进程**（python.exe）的真实权限探测目录。

        真正写数据库的是 `python run.py`，不是这个 exe。未签名的启动器可能
        被安全软件限制写盘，而系统 python.exe 通常被放行 —— 拿父进程的
        探测结果判断子进程能不能写，结论不成立。
        """
        code = (
            "import os,sys\n"
            "d=sys.argv[1]\n"
            "os.makedirs(d,exist_ok=True)\n"
            "p=os.path.join(d,'.probe_%d'%os.getpid())\n"
            "open(p,'w').write('1')\n"
            "os.remove(p)\n"
            "print('OK')\n"
        )
        try:
            r = subprocess.run([PYTHON, "-c", code, str(d)],
                               capture_output=True, text=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"子进程启动失败 {type(exc).__name__}: {exc}"
        if r.returncode == 0 and "OK" in (r.stdout or ""):
            return True, ""
        lines = (r.stderr or r.stdout or "").strip().splitlines()
        return False, (lines[-1][:180] if lines else f"退出码 {r.returncode}")

    def _pick_data_dir(self) -> tuple[str, str]:
        """给平台挑一个能写的数据目录，并把每个候选的探测结果写进日志。

        项目的 data/ 优先（数据留在项目里）；真写不进去才退到用户目录，
        并把现有 rabbit.db（含 -wal/-shm）复制过去，免得用户以为历史数据丢了。
        """
        project = ROOT / "data"
        env = os.environ
        cands: list[tuple[Path, str]] = [(project, "项目 data")]
        if env.get("LOCALAPPDATA"):
            cands.append((Path(env["LOCALAPPDATA"]) / "RabbitAgents" / "data", "LOCALAPPDATA"))
        if env.get("TEMP"):
            cands.append((Path(env["TEMP"]) / "RabbitAgents" / "data", "TEMP"))
        cands.append((Path.home() / "RabbitAgents" / "data", "用户主目录"))

        results: list[tuple[Path, str, bool, bool, str, str]] = []
        seen: set[str] = set()
        for d, label in cands:
            key = str(d).lower()
            if key in seen:
                continue
            seen.add(key)
            ok_exe, err_exe = _probe_writable(d)
            ok_py, err_py = (True, "") if ok_exe else self._probe_child(d)
            results.append((d, label, ok_exe, ok_py, err_exe, err_py))
            # 最高优先级（项目 data/）已可写时直接命中，省掉后续 3 个目录的冗余磁盘探测
            if d == project and (ok_exe or ok_py):
                break
        for _d, label, ok_exe, ok_py, err_exe, err_py in results:
            if ok_exe:
                self._log(f"  目录探测 {label} → 可写")
            elif ok_py:
                self._log(f"  目录探测 {label} → 本程序不可写（{err_exe}），"
                          f"但 python 可写，平台仍可用")
            else:
                self._log(f"  目录探测 {label} → 都不可写（exe: {err_exe}；python: {err_py}）")

        for d, label, ok_exe, ok_py, _e, _p in results:
            if not (ok_exe or ok_py):
                continue
            if d == project:
                return str(project), ""
            src, dst = project / "rabbit.db", d / "rabbit.db"
            if src.is_file() and not dst.exists():
                try:
                    import shutil
                    shutil.copy2(src, dst)
                    for suffix in ("-wal", "-shm"):
                        s = project / f"rabbit.db{suffix}"
                        if s.is_file():
                            shutil.copy2(s, d / f"rabbit.db{suffix}")
                    return str(d), f"项目 data 不可用，已复制数据库到 {d}（{label}）"
                except OSError as exc:
                    return str(d), (f"项目 data 不可用，改用 {label}：{d}"
                                    f"（复制数据库失败：{type(exc).__name__}）")
            return str(d), f"项目 data 不可用，改用 {label}：{d}"
        return str(project), ("所有候选目录都写不进去 —— 本机写入被整体拦截。"
                              "请用「start-platform.bat」从命令行启动平台，"
                              "或双击 tools\\fix_permissions.bat 修复权限。")

    def _heal_db(self, data_dir: str) -> str:
        """启动平台前自愈残留的 WAL 锁。

        平台被任务管理器强杀 / 断电 / 崩溃时，`rabbit.db-wal` 与 `-shm`
        会留下未释放的锁，下一个进程打开时报
        `attempt to write a readonly database`。只在平台未运行时做。
        """
        db = Path(data_dir) / "rabbit.db"
        if not db.is_file() or platform_online():
            return ""
        code = (
            "import sqlite3,sys\n"
            "c=sqlite3.connect(sys.argv[1],timeout=3)\n"
            "r=c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()\n"
            "c.close()\n"
            "print('RESULT',r[0],r[1])\n"
        )
        try:
            r = subprocess.run([PYTHON, "-c", code, str(db)],
                               capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            return f"数据库自愈跳过：{type(exc).__name__}: {exc}"
        out = (r.stdout or "").strip()
        if r.returncode != 0 or "RESULT" not in out:
            err = (r.stderr or out).strip().splitlines()
            return f"数据库自愈跳过：{err[-1][:160] if err else '无输出'}"
        parts = out.split()
        busy, log_pages = (parts[1], parts[2]) if len(parts) >= 3 else ("?", "0")
        if busy not in ("0", "?"):
            return f"数据库仍被占用（busy={busy}），可能有另一个实例在跑"
        if log_pages != "0":
            return f"已清理残留 WAL（{log_pages} 页）"
        return ""

    def _ensure_python(self) -> bool:
        if LauncherWindow._python_ok:
            return True
        try:
            r = subprocess.run([PYTHON, "-c", "import sys; print(sys.version_info[:2])"],
                               capture_output=True, text=True, timeout=8,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                LauncherWindow._python_ok = True
                return True
            why = (r.stderr or r.stdout or "").strip()[:200]
        except (OSError, subprocess.SubprocessError) as exc:
            why = f"{type(exc).__name__}: {exc}"
        self._log(f"找不到可用的 Python（{PYTHON}）：{why}")
        QMessageBox.critical(
            self, "缺少 Python",
            f"启动平台需要本机安装 Python 3.10+。\n\n"
            f"当前尝试的解释器：\n{PYTHON}\n\n"
            f"错误：{why}\n\n"
            f"装好 Python 后重新打开本程序即可。")
        return False

    # ------------------------------------------------------------ 扫描
    def _load_terminals(self) -> dict[str, dict]:
        try:
            cfg = json.loads((ROOT / "bridges.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out: dict[str, dict] = {}
        for t in cfg.get("terminals") or []:
            if not isinstance(t, dict):
                continue
            provider = str(t.get("provider") or "").strip().lower()
            if not provider:
                continue
            if provider == "generic":
                # 第 1 个通用终端保留 "generic" 键兼容单终端习惯与既有测试；
                # 第 2 个及后续通用终端按 generic:<id> 独立建键，不再互相覆盖。
                if "generic" not in out:
                    out["generic"] = t
                else:
                    gid = str(t.get("generic_id") or t.get("catalog_id") or t.get("id") or len(out))
                    key = f"generic:{gid}"
                    if key not in out:
                        out[key] = t
            elif provider not in out:
                out[provider] = t
        return out

    def _refresh_scan(self, initial: bool = False, log_line: bool = False):
        """只列本机真实装了的 CLI —— 没装的不进列表、不写日志。

        平台「Agent 应用」页才是「全部支持的 Agent + 安装指引」；启动器的
        职责是「本机有什么、能起哪些」，把没装的塞进表格只会让人以为报错。
        """
        try:
            from backend import discovery
            result = discovery.discover()
        except Exception as exc:  # noqa: BLE001
            self._log(f"扫描失败：{type(exc).__name__}: {exc}")
            return
        installed = {p: v for p, v in result.items() if v.get("ok")}
        self._terminals = self._load_terminals()
        # 通用通道终端（provider=generic）不在 discovery 的 6 种内置 provider 里，
        # 但它们确实写在 bridges.json 里、桥也支持（--provider generic）。
        # 支持多条通用终端并存（如同时接入 OpenCode 与 Grok Build）。
        for prov, term in self._terminals.items():
            if prov in installed or str(term.get("provider") or "").strip().lower() != "generic":
                continue
            from tools import generic_provider
            gid = str(term.get("generic_id") or "")
            try:
                cfg = generic_provider.load(gid) if gid else {}
            except ValueError:
                cfg = {}
            installed[prov] = {
                "ok": True,
                "name": str(term.get("name") or gid or "通用通道 CLI"),
                "path": str(cfg.get("bin") or ""),
                "provider": "generic",
                "generic": True,
                "generic_id": gid,
            }
        # 目录里标了 can_generic 的 CLI，本机装了但还没接入的，也要列出来。
        # 否则 grok / antigravity 这种走通用通道的 CLI，在终端表为空时
        # 会完全从列表消失 —— 用户以为「扫描不到」，实际是 discovery 只认
        # 6 种内置 provider。这里复用 catalog.list_all() 的扫描路径（含别名、
        # 包管理器目录、空壳 .cmd 校验），不自己再写一套探测。
        try:
            from backend import catalog as _catalog
            catalog_items = _catalog.list_all().get("catalog") or []
        except Exception:  # noqa: BLE001 - 目录读不到就跳过，不影响内置扫描
            catalog_items = []
        configured_cids = {
            str(t.get("catalog_id") or t.get("generic_id") or "")
            for t in self._terminals.values()
        }
        for entry in catalog_items:
            if entry.get("supported") or not entry.get("can_generic"):
                continue
            cid = str(entry.get("id") or "")
            gbin = str(entry.get("generic_bin") or entry.get("cli") or "")
            if not cid or not gbin:
                continue
            key = f"generic:{cid}"
            if key in installed or cid in configured_cids:
                continue
            # 与网页端同一口径：list_all() 的 path 已含别名、包管理器目录、空壳 .cmd 校验
            hit = str(entry.get("path") or "")
            if not hit:
                continue
            installed[key] = {
                "ok": True,
                "name": str(entry.get("name") or cid),
                "path": hit,
                "provider": "generic",
                "generic": True,
                "needs_setup": True,   # 还没写 generic_providers.json / bridges.json
                "catalog_id": cid,
            }
        self.agents = installed
        self.table.setRowCount(0)
        self._rows.clear()
        for provider, item in installed.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            self._rows[provider] = row
            # 默认勾选：已在 bridges.json 里的终端，或空表初始化时全部可用的。
            # 新装但还没接入的默认不勾 —— 免得一启动就把平台 Agent 池改了。
            default_checked = provider in self._terminals or not self._terminals
            checked = self._checked.get(provider, default_checked)
            box = _CheckBox(lambda: self.theme)
            box.setChecked(checked)
            box.setProperty("provider", provider)
            box.stateChanged.connect(
                lambda _state, p=provider, b=box: self._remember_check(p, b))
            self.table.setCellWidget(row, 0, _CheckCell(box))

            name_item = QTableWidgetItem(item["name"])
            name_item.setIcon(self._provider_icon(provider))
            name_item.setToolTip(f"{item['name']} · provider={provider}")
            self.table.setItem(row, 1, name_item)

            status_item = QTableWidgetItem("…")
            status_item.setToolTip("")
            self.table.setItem(row, 2, status_item)

            path_item = QTableWidgetItem(self._short_path(str(item["path"])))
            path_item.setToolTip(str(item["path"]))
            self.table.setItem(row, 3, path_item)

        self._update_rows()
        self._update_hint()
        if log_line:
            self._log(f"扫描完成：{len(installed)} 个 Agent 可用。")
        if initial and not installed:
            self._log("本机没发现可用 Agent CLI；装好后点「扫描本机 Agent」。")

    def _remember_check(self, provider: str, box: _CheckBox):
        self._checked[provider] = box.isChecked()

    def _update_hint(self):
        if self._low_il:
            self.hint_label.setText(
                "⚠ 启动器运行在低完整性，无法写数据目录。\n"
                "请双击 tools\\fix_permissions.bat 后重新打开。")
            self.hint_label.setStyleSheet(f"color: {self.theme['err']}; font-size: 9pt;")
            return
        self.hint_label.setText(
            "只列出本机已安装的 Agent；装好后点「扫描本机 Agent」。\n"
            "状态按平台 Worker 心跳刷新，不是进程存活。")
        self.hint_label.setStyleSheet(f"color: {self.theme['muted']}; font-size: 9pt;")

    # ------------------------------------------------------------ 状态
    def _provider_state(self, provider: str) -> tuple[str, str, str]:
        """返回 (状态文字, 颜色, tooltip)。"""
        item = self.agents.get(provider) or {}
        if not item.get("ok"):
            return "未安装", self.theme["muted"], "本机未检测到该 CLI"
        term = self._terminals.get(provider)
        if not term:
            return "未接入", self.theme["muted"], (
                "本机已安装，但 bridges.json 里还没有它；"
                "勾选后点「启动桥服务」会自动接入并启动")
        is_generic = provider == "generic" or provider.startswith("generic:")
        base_prov = "generic" if is_generic else provider
        rows = list(self._agents.get(base_prov) or [])
        term_name = str(term.get("name") or "").strip()
        if is_generic and term_name:
            rows = [r for r in rows if str(r.get("name") or "").strip() == term_name]
        if not self._online:
            return "已接入", self.theme["text2"], "平台未运行，无法判断在线状态"
        names = [str(r.get("name") or "") for r in rows if r.get("name")]
        if is_generic and term_name and term_name not in names:
            if str((self._workers.get(term_name) or {}).get("status") or "") == "online":
                return "在线", self.theme["ok"], f"Worker「{term_name}」心跳正常"
        for name in names:
            if str((self._workers.get(name) or {}).get("status") or "") == "online":
                return "在线", self.theme["ok"], f"Worker「{name}」心跳正常"
        if rows:
            return "已接入 · 离线", self.theme["warn"], (
                "平台里有这个 Agent，但 Worker 心跳丢失；点「启动桥服务」拉起")
        return "已接入", self.theme["text2"], "等待桥注册 Worker"

    def _update_rows(self):
        for provider, row in self._rows.items():
            label, color, tip = self._provider_state(provider)
            status = self.table.item(row, 2)
            if status is not None:
                status.setText(label)
                status.setForeground(QBrush(QColor(color)))
                status.setToolTip(tip)
                status.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
            box = self.table.cellWidget(row, 0)
            if isinstance(box, _CheckCell):
                box.box.setEnabled(bool(self.agents.get(provider, {}).get("ok")))

    def _update_summary(self):
        installed = [p for p, v in self.agents.items() if v.get("ok")]
        if not installed:
            self.status_label.setText("未检测到可用 Agent")
            return
        online = sum(1 for p in installed if self._provider_state(p)[0] == "在线")
        text2 = self.theme["text2"]
        parts = []
        for provider in installed:
            label, color, _tip = self._provider_state(provider)
            name = str(self.agents[provider]["name"])
            parts.append(f'<span style="color:{color}">● {name}：{label}</span>')
        self.status_label.setText(
            f'<span style="color:{text2}">在线 {online}/{len(installed)}</span>'
            f'　|　' + "　".join(parts))

    def _set_badge(self, online: bool | None):
        t = self.theme
        if online is True:
            text, color = "● 平台在线", t["ok"]
        elif online is False:
            text, color = "○ 平台离线", t["err"]
        else:
            text, color = "· 平台检测中", t["muted"]
        self.platform_badge.setText(text)
        self.platform_badge.setStyleSheet(
            f"color: {color}; border: 1px solid {t['line2']}; "
            f"border-radius: 14px; padding: 5px 14px; background: {t['panel']};")
        if hasattr(self, "btn_platform"):
            low = self._low_il
            busy = getattr(self, "_busy_state", False)
            # 平台、端口残留、或还有桥看护在跑时，「关闭平台与桥」都可点
            running = (online is True or self._port_busy
                       or self._supervisor_live is not None)
            self.btn_platform.setDisabled(low or busy or online is True)
            self.btn_shutdown.setDisabled(low or busy or not running)
            self.btn_console.setDisabled(online is not True)

    def changeEvent(self, event):
        if hasattr(self, "poller"):
            self.poller.background_mode = bool(self.isMinimized() or not self.isActiveWindow())
        super().changeEvent(event)

    @pyqtSlot(bool, bool, object, str, dict, dict)
    def _on_sample(self, online: bool, port_in_use: bool, supervisor_info,
                   health_db_dir: str, workers: dict, agents: dict):
        """后台线程的采样结果 —— 这里只做 UI 更新，绝不发网络请求。"""
        self.poller.background_mode = bool(self.isMinimized() or not self.isActiveWindow())
        self._port_busy = bool(port_in_use)
        self._supervisor_live = supervisor_info
        if health_db_dir and health_db_dir != self._data_dir:
            # 平台实际用的库目录可能被 RABBIT_DATA_DIR 改过：以它为准，
            # 同时同步给轮询器，下次才能读到正确的 bridges.pid。
            self._data_dir = health_db_dir
            self.poller.data_dir = health_db_dir
        now_mono = time.monotonic()
        if online != self._online or now_mono - self._last_heartbeat_write >= 30.0:
            self._last_heartbeat_write = now_mono
            try:
                (STATE_DIR / "launcher_heartbeat.txt").write_text(
                    datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
            except OSError:
                pass
        self._online = online
        self._workers = workers
        self._agents = agents
        self._set_badge(online)
        self._update_rows()
        self._update_summary()

    # ------------------------------------------------------------ 平台
    @staticmethod
    def _platform_log() -> Path:
        """平台输出重定向到这里（无窗口模式唯一的排障入口）。"""
        return STATE_DIR / "platform.log"

    def _spawn_platform(self, env: dict[str, str]) -> subprocess.Popen:
        """直接拉起 python run.py：错误立刻可见，不赌 explorer/COM 的中转。"""
        # 每次启动重写：旧版 .bat 用 GBK、这里用 UTF-8，追加会把两种编码混在
        # 一起，读日志时一半是乱码。诊断日志按次保留没有价值，覆盖最干净。
        fh = self._platform_tail.begin(
            f"===== {datetime.now().isoformat(timespec='seconds')} 启动 =====")
        try:
            proc = subprocess.Popen(
                [PYTHON, "-u", str(ROOT / "run.py"), "--no-browser"],
                cwd=str(ROOT), env={**os.environ, **env},
                stdout=fh, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        finally:
            fh.close()  # 子进程持有自己的句柄，父进程这份可以关
        return proc

    def _check_python_quiet(self) -> tuple[bool, str]:
        if LauncherWindow._python_ok:
            return True, ""
        try:
            r = subprocess.run([PYTHON, "-c", "import sys; print(sys.version_info[:2])"],
                               capture_output=True, text=True, timeout=8,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                LauncherWindow._python_ok = True
                return True, ""
            why = (r.stderr or r.stdout or "").strip()[:200]
        except (OSError, subprocess.SubprocessError) as exc:
            why = f"{type(exc).__name__}: {exc}"
        return False, why

    def _start_platform(self):
        if platform_online():
            self._log("平台已在运行，无需重复启动。")
            self._set_badge(True)
            return
        if self._low_il:
            self._warn_low_integrity()
            return
        if port_busy(8000):
            self._log("8000 端口已被占用，但 /api/health 不通 —— "
                      "可能是残留的旧平台实例或其它程序。")
            self._log("    查看占用：netstat -ano -p tcp | findstr :8000")
            self._log("    先点「关闭平台与桥」或运行「python tools/stop_all.py」，再试一次。")
            QMessageBox.warning(
                self, "端口被占用",
                "8000 端口已有程序在监听，但健康检查失败。\n\n"
                "多半是上一个平台实例没退干净。\n"
                "先点「关闭平台与桥」，或运行「python tools/stop_all.py」。")
            return
        if self._platform_prep_worker is not None and self._platform_prep_worker.isRunning():
            return
        self._busy(True)
        self._log("正在校验运行环境与数据库状态……")

        def _prep() -> dict:
            py_ok, py_why = self._check_python_quiet()
            if not py_ok:
                return {"ok": False, "python_error": py_why}
            # 注意：后台线程不碰 Qt 控件，日志统一带回主线程打印
            project = ROOT / "data"
            ok_exe, err_exe = _probe_writable(project)
            if ok_exe:
                data_dir, note, logs = str(project), "", ["  目录探测 项目 data → 可写"]
            else:
                ok_py, err_py = self._probe_child(project)
                if ok_py:
                    data_dir, note = str(project), ""
                    logs = [f"  目录探测 项目 data → 本程序不可写（{err_exe}），但 python 可写，平台仍可用"]
                else:
                    data_dir, note, logs = "", "", [f"  目录探测 项目 data → 都不可写（exe: {err_exe}；python: {err_py}）"]
            if not data_dir:
                data_dir, note = self._pick_data_dir_bg(logs)
            heal = self._heal_db(data_dir)
            return {"ok": True, "data_dir": data_dir, "note": note, "heal": heal, "logs": logs}

        worker = _PlatformPrepWorker(_prep, self)
        self._platform_prep_worker = worker
        worker.done.connect(self._on_platform_prep_done)
        worker.start()

    def _pick_data_dir_bg(self, logs_out: list[str]) -> tuple[str, str]:
        """后台线程版回退目录挑选（不直接写 Qt 日志控件）。"""
        project = ROOT / "data"
        env = os.environ
        cands: list[tuple[Path, str]] = []
        if env.get("LOCALAPPDATA"):
            cands.append((Path(env["LOCALAPPDATA"]) / "RabbitAgents" / "data", "LOCALAPPDATA"))
        if env.get("TEMP"):
            cands.append((Path(env["TEMP"]) / "RabbitAgents" / "data", "TEMP"))
        cands.append((Path.home() / "RabbitAgents" / "data", "用户主目录"))
        seen = {str(project).lower()}
        for d, label in cands:
            key = str(d).lower()
            if key in seen:
                continue
            seen.add(key)
            ok_exe, err_exe = _probe_writable(d)
            ok_py, err_py = (True, "") if ok_exe else self._probe_child(d)
            if ok_exe:
                logs_out.append(f"  目录探测 {label} → 可写")
            elif ok_py:
                logs_out.append(f"  目录探测 {label} → 本程序不可写（{err_exe}），但 python 可写")
            else:
                logs_out.append(f"  目录探测 {label} → 都不可写（exe: {err_exe}；python: {err_py}）")
                continue
            src, dst = project / "rabbit.db", d / "rabbit.db"
            if src.is_file() and not dst.exists():
                try:
                    import shutil
                    shutil.copy2(src, dst)
                    for suffix in ("-wal", "-shm"):
                        s = project / f"rabbit.db{suffix}"
                        if s.is_file():
                            shutil.copy2(s, d / f"rabbit.db{suffix}")
                    return str(d), f"项目 data 不可用，已复制数据库到 {d}（{label}）"
                except OSError as exc:
                    return str(d), f"项目 data 不可用，改用 {label}：{d}（复制数据库失败：{type(exc).__name__}）"
            return str(d), f"项目 data 不可用，改用 {label}：{d}"
        return str(project), ("所有候选目录都写不进去 —— 本机写入被整体拦截。"
                              "请用「start-platform.bat」从命令行启动平台，"
                              "或双击 tools\\fix_permissions.bat 修复权限。")

    @pyqtSlot(dict)
    def _on_platform_prep_done(self, info: dict):
        self._platform_prep_worker = None
        if not info.get("ok"):
            self._busy(False)
            py_why = info.get("python_error")
            if py_why is not None:
                self._log(f"找不到可用的 Python（{PYTHON}）：{py_why}")
                QMessageBox.critical(
                    self, "缺少 Python",
                    f"启动平台需要本机安装 Python 3.10+。\n\n"
                    f"当前尝试的解释器：\n{PYTHON}\n\n"
                    f"错误：{py_why}\n\n"
                    f"装好 Python 后重新打开本程序即可。")
            else:
                err = str(info.get("error") or "未知错误")
                self._log(f"启动前检查失败：{err}")
                QMessageBox.warning(self, "启动检查失败", err)
            return
        for line in info.get("logs") or []:
            self._log(line)
        data_dir = str(info.get("data_dir") or self._data_dir)
        self._data_dir = data_dir
        if info.get("note"):
            self._log(str(info["note"]))
        if info.get("heal"):
            self._log(str(info["heal"]))
        env = {"RABBIT_DATA_DIR": data_dir, "PYTHONUNBUFFERED": "1",
               "PYTHONIOENCODING": "utf-8"}
        self._log(f"启动平台：{PYTHON} run.py --no-browser")
        self._log(f"  数据目录：{data_dir}")
        self._log(f"  输出日志：{self._platform_log()}")
        try:
            proc = self._spawn_platform(env)
        except OSError as exc:
            self._busy(False)
            self._log(f"直接启动失败：{type(exc).__name__}: {exc}")
            self._start_platform_via_shell()
            return
        self._platform_proc = proc
        self._log(f"平台进程已启动（PID {proc.pid}），等待健康检查……")
        self._wait_tries = 0
        QTimer.singleShot(700, lambda: self._wait_platform(proc))

    def _wait_platform(self, proc: subprocess.Popen | None):
        if platform_online():
            self._log("平台已就绪。")
            self._busy(False)
            self._set_badge(True)
            self._update_rows()
            self._update_summary()
            return
        code = proc.poll() if proc is not None else None
        if proc is not None and code is not None:
            self._platform_failed(code)
            return
        self._wait_tries = getattr(self, "_wait_tries", 0) + 1
        if self._wait_tries <= 25:  # 25 × 1.2s ≈ 30s，正常 2-3s 就绪
            QTimer.singleShot(1200, lambda: self._wait_platform(proc))
            return
        self._log("等了 30 秒平台还没响应。")
        self._dump_platform_tail()
        self._busy(False)
        self._set_badge(False)
        QMessageBox.warning(
            self, "平台没有响应",
            "30 秒内没有通过 /api/health 检查。\n\n"
            "日志末尾已经打到下方「运行状态」里；\n"
            f"完整日志：{self._platform_log()}\n\n"
            "如果日志里有「readonly database」或「Permission denied」，"
            "请双击 tools\\fix_permissions.bat 后重开本程序。")

    def _dump_platform_tail(self, lines: int = 14):
        tail = list(self._platform_tail.lines)[-lines:]
        if not tail:
            self._log("（平台日志为空：进程可能还没写入任何内容）")
            return
        self._log("平台日志末尾：")
        for line in tail:
            self._log("    " + line)

    def _platform_failed(self, code: int | None):
        self._busy(False)
        self._set_badge(False)
        self._tick_logs()  # 进程可能刚退出，先把没读到的输出刷出来
        self._log(f"平台进程已退出（退出码 {code}）。")
        self._dump_platform_tail()
        tail = "\n".join(self._platform_tail.lines)[-4000:]
        hint = ""
        low_tail = tail.lower()
        if "readonly database" in low_tail or "permission denied" in low_tail:
            hint = ("\n\n日志里是写盘被拒。若启动器本身不是 Low 权限，"
                    "请双击 tools\\fix_permissions.bat 修复目录权限。")
        elif "address already in use" in low_tail or "10048" in low_tail:
            hint = "\n\n8000 端口已被占用：先停止旧实例，或运行「python tools/stop_all.py」。"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle("平台启动失败")
        box.setText("平台进程启动后立即退出了。" + (hint or ""))
        box.setDetailedText(tail or "（没有捕获到输出）")
        box.setInformativeText(f"完整日志：{self._platform_log()}")
        box.exec_()

    def _start_stop(self, tag: str, fn):
        """把停止动作丢到后台线程，界面只显示进度 —— 不再冻结。"""
        self._busy(True)
        self._log({"platform": "正在停止平台……",
                   "bridges": "正在停止桥……",
                   "all": "正在关闭平台与桥……"}.get(tag, "正在停止……"))
        worker = _StopWorker(tag, fn, self)
        self._stop_workers.append(worker)
        worker.done.connect(self._on_stop_done)
        worker.finished.connect(lambda w=worker: self._forget_stop_worker(w))
        worker.start()

    def _forget_stop_worker(self, worker: "_StopWorker"):
        if worker in self._stop_workers:
            self._stop_workers.remove(worker)

    @pyqtSlot(str, bool, str)
    def _on_stop_done(self, tag: str, ok: bool, msg: str):
        self._busy(False)
        self._log(msg)
        if tag in ("platform", "all"):
            self._set_badge(False)  # 轮询下一拍会纠正
        if tag in ("bridges", "all"):
            self.bridge_proc = None
            if ok:
                # Worker 行由平台按心跳超时（60s）转离线，不是这里能立刻改的
                self._log("（Worker 心跳约 60 秒内转为离线）")
        self._update_rows()
        self._update_summary()

    def _stop_all(self):
        """「关闭平台与桥」：先停桥、再关平台，一次确认、后台执行。"""
        if QMessageBox.question(
                self, "关闭平台与桥",
                "确定关闭平台与桥吗？\n\n会先停止全部终端桥，再停止平台服务。\n"
                "正在跑的任务会中断。",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        proc, self._platform_proc = self._platform_proc, None
        data_dir = self._data_dir

        def last_line(result) -> str:
            lines = (result.stdout or result.stderr or "").strip().splitlines()
            return lines[-1].strip() if lines else "已发送停止"

        def work():
            r1 = subprocess.run(
                [PYTHON, str(ROOT / "tools" / "stop_all.py"), "--bridges"],
                cwd=str(ROOT),
                env={**os.environ, "RABBIT_DATA_DIR": data_dir},
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # 先杀本程序拉起的平台子进程，再让 stop_all 兜底按端口清理
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                    except OSError:
                        pass
            r2 = subprocess.run(
                [PYTHON, str(ROOT / "tools" / "stop_all.py"), "--platform"],
                cwd=str(ROOT),
                env={**os.environ, "RABBIT_DATA_DIR": data_dir},
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            ok = r1.returncode == 0 and r2.returncode == 0
            return ok, f"关闭平台与桥：{last_line(r1)}；{last_line(r2)}"

        self._start_stop("all", work)

    def _shell_execute_via_com(self, target: Path) -> tuple[bool, str]:
        """兜底：交给系统按文件关联启动（旧版路径，正常不会走到）。"""
        if target.suffix.lower() == ".vbs":
            host = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "wscript.exe"
            prog, arg = str(host), str(target)
        else:
            prog, arg = str(target), ""
        ps_esc = lambda s: str(s).replace("'", "''")
        script = (
            '$ErrorActionPreference="Stop";'
            '$sh=New-Object -ComObject Shell.Application;'
            f"$sh.ShellExecute('{ps_esc(prog)}','{ps_esc(arg)}','{ps_esc(ROOT)}','open',0);"
            'Write-Output "LAUNCHED"'
        )
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, text=True, timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        if r.returncode == 0 and "LAUNCHED" in (r.stdout or ""):
            return True, ""
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        return False, (detail[-1][:200] if detail else f"退出码 {r.returncode}")

    def _start_platform_via_shell(self):
        """直接 spawn 不通时的兜底：vbs / bat 由系统启动。

        注意：它和启动器同一完整性级别。启动器若是 Low，这条路也一定失败，
        所以调用前已经拦掉了 Low。
        """
        vbs = ROOT / "tools" / "start_platform.vbs"
        bat = ROOT / "tools" / "start_platform.bat"
        target = vbs if vbs.is_file() else bat
        if not target.is_file():
            QMessageBox.warning(self, "缺少启动脚本", f"找不到 {vbs} 或 {bat}。")
            return
        ok, why = self._shell_execute_via_com(target)
        if not ok:
            self._log(f"自动启动失败：{why}")
            QMessageBox.warning(
                self, "需要手动启动一次",
                f"自动启动被系统拦住了。\n\n请手动双击：\n{target}\n\n原因：{why}")
            return
        self._log("已请求系统启动平台（无窗口模式）。")
        self._busy(True)
        self._wait_tries = 0
        QTimer.singleShot(1200, lambda: self._wait_platform(None))

    # ------------------------------------------------------------ 桥
    def _live_supervisor(self) -> tuple[int, set[str]] | None:
        """读 pidfile 判断是否已有桥看护在跑，返回 (pid, {终端 id})。"""
        try:
            data = json.loads((Path(self._data_dir) / "bridges.pid").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pid = int(data.get("supervisor") or 0)
        if not pid_alive(pid):
            return None
        ids = {str(k) for k in (data.get("bridges") or {})}
        return pid, ids

    def _checked_providers(self) -> list[str]:
        out = []
        for provider, row in self._rows.items():
            cell = self.table.cellWidget(row, 0)
            if isinstance(cell, _CheckCell) and cell.box.isChecked():
                out.append(provider)
        return out

    def _sync_platform_data_dir(self):
        """平台在线时以它实际使用的数据库目录为准（可能是 RABBIT_DATA_DIR 指的）。"""
        code, health = http_json("/api/health", timeout=2.0)
        db = str(health.get("db") or "") if code == 200 else ""
        if db:
            self._data_dir = str(Path(db).parent)

    def _start_bridges(self):
        if not platform_online():
            reply = QMessageBox.question(
                self, "平台未运行",
                "平台服务没起来。桥启动后 Worker 无法注册。\n\n先启动平台吗？",
                QMessageBox.Yes | QMessageBox.No)
            if reply == QMessageBox.Yes:
                self._start_platform()
            return
        if self._low_il:
            self._warn_low_integrity()
            return
        # 连点两下会拉起两个看护进程（pidfile 要 1 秒后才写出来），直接挡掉
        if time.monotonic() - self._last_bridge_start < 3.0:
            self._log("桥正在启动，请稍等两秒再操作。")
            return
        if self._guard_pending_setup():
            return
        selected = self._checked_providers()
        if not selected:
            QMessageBox.information(self, "未选择", "至少勾选一个要启动的 Agent。")
            return
        self._sync_platform_data_dir()
        if not self._ensure_python():
            return
        try:
            from backend import discovery
            builtin_selected = [
                p for p in selected
                if p != "generic" and not p.startswith("generic:")
            ]
            sync = discovery.ensure_terminals(builtin_selected) if builtin_selected else {
                "added": [], "skipped": [], "ids": {}, "error": "",
            }
        except Exception as exc:  # noqa: BLE001
            self._log(f"同步终端表失败：{type(exc).__name__}: {exc}")
            return
        if sync.get("error"):
            self._log(f"写入 bridges.json 失败：{sync['error']}")
            return
        if sync.get("added"):
            names = [str(t.get("name") or t.get("id")) for t in sync["added"]]
            self._log("已接入新终端：" + "、".join(names))
        self._terminals = self._load_terminals()
        self._update_rows()
        self._update_summary()
        ids = [str(self._terminals.get(p, {}).get("id") or sync.get("ids", {}).get(p) or p)
               for p in selected]
        names = [str(self.agents.get(p, {}).get("name") or p) for p in selected]
        self._log(f"启动桥：{', '.join(names)}")

        live = self._live_supervisor()
        if live:
            pid, running_ids = live
            if set(ids) == running_ids:
                self._log(f"桥已在运行（看护进程 {pid}），勾选的终端与运行中的一致。")
                self._set_badge(True)
                return
            reply = QMessageBox.question(
                self, "桥已在运行",
                f"已有终端桥在运行（看护进程 {pid}），"
                f"当前运行 {len(running_ids)} 条、本次勾选 {len(ids)} 条。\n\n"
                "要停止现有桥并按当前勾选重新启动吗？",
                QMessageBox.Yes | QMessageBox.No)
            if reply != QMessageBox.Yes:
                self._log("已取消：现有桥保持不变。")
                return
            self._stop_bridges(confirm=False, wait=True)
            time.sleep(0.6)

        fh = self._bridge_tail.begin(
            f"===== {datetime.now().isoformat(timespec='seconds')} 桥看护启动 =====")
        self._last_bridge_start = time.monotonic()
        try:
            self.bridge_proc = subprocess.Popen(
                [PYTHON, "-u", str(ROOT / "tools" / "start_bridges.py"),
                 "--headless", "--no-autostart", "--only", ",".join(ids)],
                cwd=str(ROOT),
                env={**os.environ, "RABBIT_DATA_DIR": self._data_dir,
                     "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                stdout=fh, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            fh.close()
            self._log(f"拉起桥进程失败：{type(exc).__name__}: {exc}")
            QMessageBox.critical(
                self, "启动桥失败",
                f"无法创建桥进程：\n{type(exc).__name__}: {exc}\n\n"
                "如果提示拒绝访问，请先双击 tools\\fix_permissions.bat。")
            return
        finally:
            try:
                fh.close()
            except OSError:
                pass
        self._log(f"桥看护已启动（PID {self.bridge_proc.pid}），按心跳刷新状态。")
        self._set_badge(True)
        QTimer.singleShot(4000, lambda: self._check_bridge_proc(self.bridge_proc))

    def _check_bridge_proc(self, proc: subprocess.Popen | None):
        """看护进程如果秒退（配置不对/已有实例），把原因摆到界面上。"""
        if proc is None or proc is not self.bridge_proc:
            return  # 已经被手动停止或换成了新进程，不是异常退出
        if proc.poll() is None:
            return
        self._tick_logs()
        tail = list(self._bridge_tail.lines)[-12:]
        self._log(f"桥看护进程已退出（退出码 {proc.returncode}）。")
        for line in tail:
            self._log("    " + line)
        QMessageBox.warning(
            self, "桥没有启动",
            f"桥看护进程启动后立即退出了（退出码 {proc.returncode}）。\n\n"
            f"日志：{self._bridge_tail.path}")
        self.bridge_proc = None

    def _stop_bridges(self, confirm: bool = True, wait: bool = False):
        """停桥。wait=True 用于内部「先停再起」和退出窗口：同步等结果。

        正常点按钮走后台线程（wait=False），否则 taskkill 一慢窗口就卡住。
        """
        if confirm and QMessageBox.question(
                self, "停止桥",
                "确定停止所有终端桥吗？\n正在执行的任务会被中断。",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        data_dir = self._data_dir

        def work():
            r = subprocess.run(
                [PYTHON, str(ROOT / "tools" / "stop_all.py"), "--bridges"],
                cwd=str(ROOT),
                env={**os.environ, "RABBIT_DATA_DIR": data_dir},
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = (r.stdout or r.stderr or "").strip().splitlines()
            last = lines[-1].strip() if lines else "已发送停止"
            return r.returncode == 0, "停止桥：" + last

        if wait:
            ok, msg = work()
            self._on_stop_done("bridges", ok, msg)
            return
        self._start_stop("bridges", work)

    # ------------------------------------------------------------ 重建 / 控制台
    def _open_probe(self):
        """探测式接入：给目录里没内置协议的 CLI 自动推断通用通道参数。"""
        if self._low_il:
            self._warn_low_integrity()
            return
        dlg = _ProbeDialog(self)
        if dlg.exec_() != QDialog.Accepted or not getattr(dlg, "_applied", False):
            return
        self._log("已写入通用通道配置与终端表。")
        self._refresh_scan()
        live = self._live_supervisor()
        if not live:
            self._log("桥当前没在运行；点「4 启动桥服务」即可把它拉起来。")
            return
        # 桥只热移除不热新增（start_bridges.sync_removed_terms）：不重启的话
        # 新终端永远不会被拉起，用户会以为「写入了但 Agent 池没有」。
        reply = QMessageBox.question(
            self, "重启桥让它生效",
            f"已写入配置，但桥看护进程（{live[0]}）还在按旧终端表跑。\n\n"
            "需要重启桥才能拉起这个新 Agent。现在重启吗？\n"
            "（有任务在执行时先确认一下，重启会中断在飞任务的回报）",
            QMessageBox.Yes | QMessageBox.No)
        if reply == QMessageBox.Yes:
            self._start_bridges()
        else:
            self._log("已跳过重启；需要时点「4 启动桥服务」并确认重启。")

    def _guard_pending_setup(self) -> bool:
        """勾选里有「本机装了但还没配协议」的通用通道 CLI 时，引导去探测。

        返回 True 表示调用方应中止（已经弹过对话框）。这些 CLI 没有
        generic_providers.json 条目，`ensure_terminals` 补不进来，
        `--only` 传过去桥也不认 —— 不拦的话用户会看到「点了没反应」。
        """
        pending = [k for k in self._checked_providers()
                   if (self.agents.get(k) or {}).get("needs_setup")]
        if not pending:
            return False
        names = "、".join(str((self.agents.get(k) or {}).get("name") or k) for k in pending)
        reply = QMessageBox.question(
            self, "需要先探测配置",
            f"{names} 走通用通道，但还没有调用协议配置"
            f"（不知道它怎么接收提示词、输出是什么格式）。\n\n"
            "现在打开探测对话框？会执行一次 --help 和一句最小提示词，约 20 秒。",
            QMessageBox.Yes | QMessageBox.No)
        if reply == QMessageBox.Yes:
            self._open_probe()
        return True

    def _rebuild(self):
        if self._guard_pending_setup():
            return
        # 将要被移除的终端以「本机实际没装」为准（与 discovery 同一口径）。
        # 以前用 self.agents 里 ok=False 的条目：那份是界面表格的缓存，
        # 可能是上一次扫描的旧快照（刚卸载/刚装都还没刷新）。
        try:
            from backend import discovery
            found = discovery.discover()
            missing = [str((v or {}).get("name") or k)
                       for k, v in found.items() if not (v or {}).get("ok")]
        except Exception:  # noqa: BLE001 - 扫不到就退回界面上的 ok 字段
            missing = [i["name"] for i in self.agents.values() if not i["ok"]]
        extra = (f"\n\n本机未安装（会从终端表移除）：{'、'.join(missing)}" if missing else "")
        reply = QMessageBox.question(
            self, "确认重建",
            "按本机已装 Agent 重建 bridges.json？\n\n"
            "没装的终端会移除，新装的会加入，同 provider 重复终端会去掉。\n"
            "你在 Agent 池改过的并发/权限会保留。" + extra,
            QMessageBox.Yes | QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        try:
            from backend import discovery
            result = discovery.rebuild_bridges(apply=True)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "重建失败", str(exc))
            return
        total = len(result.get("terminals") or [])
        custom = total - len(result["detected"])
        self._log(f"已重建终端表：{total} 个终端"
                  + (f"（含通用通道 {custom} 个）" if custom else "")
                  + f"，去掉重复 {result['removed_duplicates']} 个")
        self._refresh_scan(log_line=False)
        self._terminals = self._load_terminals()
        live = self._live_supervisor()
        if live:
            # 看护进程只热移除、不热新增（见 start_bridges.sync_removed_terms），
            # 不提醒的话用户会以为「重建完就生效了」。
            self._log(f"终端表已更新；新增的终端要重启桥才会注册"
                      f"（当前看护进程 {live[0]}）—— 点「关闭平台与桥」再「启动桥服务」。")
        self._clean_stale_agents()

    def _clean_stale_agents(self):
        """平台里残留的、bridges.json 已不再对应的 remote Agent，问一句再清理。

        「启动器和平台对应」不只是显示：重建终端表后，平台里那些永远不会
        再被注册的旧卡片（典型是改名前的 Claude Review）也该收掉。
        """
        if not self._online:
            return
        code, data = http_json("/api/agents")
        if code != 200:
            return
        valid = {(str(t.get("provider") or ""), str(t.get("name") or ""))
                 for t in self._terminals.values()}
        stale = []
        for row in data.get("agents") or []:
            if not isinstance(row, dict) or str(row.get("kind")) != "remote":
                continue
            if str(row.get("status") or "") == "online":
                continue  # 还在跑的 Worker 不碰（可能只是名字还没落盘）
            if str(row.get("role") or "") == "master":
                continue  # 主 Agent 不能顺手删掉：那会让平台没有大脑
            if str((self._workers.get(str(row.get("name"))) or {}).get("status") or "") == "online":
                continue
            endpoint = str(row.get("endpoint") or "")
            provider = (endpoint.split("://", 1)[1].split("/", 1)[0].lower()
                        if endpoint.startswith("cli://") else
                        str((row.get("meta") or {}).get("provider") or "").lower())
            if (provider, str(row.get("name") or "")) not in valid:
                stale.append(row)
        if not stale:
            return
        names = "、".join(str(r.get("name")) for r in stale)
        if QMessageBox.question(
                self, "清理平台残留 Agent",
                f"平台里还有 {len(stale)} 个已经没有终端对应的 Agent：\n{names}\n\n"
                "它们不会再上线，只会在 Agent 池里显示离线。要一并删除吗？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        done = 0
        for row in stale:
            code, _ = http_json_method("DELETE", f"/api/agents/{row.get('id')}")
            if code in (200, 204):
                done += 1
        self._log(f"已清理平台残留 Agent：{done}/{len(stale)} 个")

    def _open_console(self):
        if platform_online():
            import webbrowser
            webbrowser.open(PLATFORM_URL)
        else:
            QMessageBox.information(self, "平台未运行", "先点「启动平台服务」。")

    # ------------------------------------------------------------ 权限提示
    def _warn_low_integrity(self):
        bat = ROOT / "tools" / "fix_permissions.bat"
        QMessageBox.warning(
            self, "启动器权限不正常",
            "启动器正以「低完整性」运行，无法写入 data/ 目录，"
            "因此平台和桥都会启动失败。\n\n"
            "这是工作区沙箱给 exe 留下的文件完整性标签导致的。\n\n"
            "修复方法：双击运行\n"
            f"{bat}\n\n"
            "然后重新打开启动器即可。",
        )

    # ------------------------------------------------------------ 退出
    def closeEvent(self, event):
        if self.bridge_proc and self.bridge_proc.poll() is None:
            reply = QMessageBox.question(
                self, "退出确认",
                "桥还在运行。退出时一并停止所有桥吗？",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if reply == QMessageBox.Cancel:
                event.ignore()
                return
            if reply == QMessageBox.Yes:
                self._stop_bridges(confirm=False, wait=True)
        # 先停轮询线程再退出：否则解释器收尾时线程还卡在 HTTP 上，
        # 会拖出几秒的白屏/未响应。
        try:
            self.poller.stop()
        except AttributeError:
            pass
        # 等待所有在飞的停止/预检工作线程收尾，防止 PyQt5 报 QThread Destroyed while running
        active_workers = list(getattr(self, "_stop_workers", []))
        prep = getattr(self, "_platform_prep_worker", None)
        if prep is not None:
            active_workers.append(prep)
        for w in active_workers:
            if w is not None and w.isRunning():
                w.wait(5000)
        # 平台默认保持运行：启动器只是「启动中心」，退出不该把服务带走。
        event.accept()


def _launcher_icon() -> QIcon:
    """启动器的窗口 / 任务栏图标。

    顺序：打包进 _internal 的 ico → 项目根的 ico → 旧 png。
    ico 和 exe 的资源图标是同一张图 —— 只换资源管理器里的图标、任务栏还是
    旧兔子，等于换了一半，所以这里优先 ico。
    """
    bases: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)  # onedir 下同样指向 _internal
    if meipass:
        bases.append(Path(meipass))
    bases.append(ROOT)
    for base in bases:
        for name in ("RabbitAgents.ico", "RabbitAgents_48x48.ico"):
            candidate = base / name
            if candidate.is_file():
                icon = QIcon(str(candidate))
                if not icon.isNull():
                    return icon
    fallback = ROOT / "frontend" / "assets" / "rabbit-logo-128.png"
    return QIcon(str(fallback)) if fallback.is_file() else QIcon()


def main() -> int:
    # --windowed 模式下 stderr 无处可去，崩溃就是静默退出（exit -1）。
    # 把未捕获异常写进文件，否则分发后根本没法排查。
    def _hook(exc_type, exc, tb):
        import traceback
        try:
            log = STATE_DIR / "launcher_crash.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as fh:
                fh.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} ===\n")
                traceback.print_exception(exc_type, exc, tb, file=fh)
        except Exception:  # noqa: BLE001
            pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook
    # 高 DPI：必须在 QApplication 之前设。不开的话 Windows 缩放 125%/150% 时
    # Qt5 会对整窗做位图拉伸 —— 中文立刻发虚，这是「字体难看」的主因。
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    if hasattr(QApplication, "setHighDpiScaleFactorRoundingPolicy"):
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("RabbitAgents Launcher")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    launcher_icon = _launcher_icon()
    if not launcher_icon.isNull():
        app.setWindowIcon(launcher_icon)
    if "--self-test" in sys.argv:
        # 打包产物冒烟自检：验证 Qt 控件初始化、图标加载，以及从项目目录动态加载 backend/tools。
        # 这里必须把**真正会用到的**运行时模块都 import 一遍 —— 打包时 backend/tools
        # 被排除、只按需动态加载，它们的标准库依赖靠 build_launcher 白名单手动维护。
        # 曾经漏了 concurrent.futures：源码跑得好好的，exe 里点「探测新 CLI」直接崩，
        # 而当时的自检只查 backend.catalog，完全没发现。
        import backend.catalog as _cat
        import backend.discovery as _disc  # noqa: F401 - 只要能被 import 即可
        from tools import probe_protocol as _probe  # noqa: F401
        from tools import _runtime as _rt

        self_test_error = ""
        try:
            # 走一遍探针最关键的零依赖路径（不执行任何外部 CLI）。
            _rt.cli_argv("--self-test-placeholder")
        except Exception as exc:  # noqa: BLE001 - 自检要把原因带出来，不能静默退出
            self_test_error = f"{type(exc).__name__}: {exc}"
        win = LauncherWindow()
        win.poller.stop()
        cat_file = str(Path(_cat.__file__).resolve())
        win.close()
        if "_internal" in cat_file.lower():
            raise RuntimeError(f"backend 仍从冻结包加载而非项目源码：{cat_file}")
        if self_test_error:
            raise RuntimeError(f"运行时工具不可用（打包缺标准库？）：{self_test_error}")
        return 0
    win = LauncherWindow()
    win.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
