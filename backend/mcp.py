"""MCP 工具网关：把外部 MCP Server 的工具接成平台能力。

传输三种：
- HTTP JSON-RPC 2.0（MCP streamable HTTP），带 `Mcp-Session-Id` 会话头；
- **SSE**：旧式 HTTP+SSE（MCP 2024-11-05 之前那套）。GET 建立长连接，服务端推
  `event: endpoint` 给出带 sessionId 的 POST 地址，请求 POST 过去、响应从 SSE 流推回。
  BurpMCP-Ultra 这类 Burp 插件用的就是它 —— 只给一个 URL 是接不进来的；
- **stdio**：`command + args` 起一个常驻子进程，按换行分隔的 JSON-RPC 收发。
  WorkBuddy / Codex 这类本地 Agent 的桥普遍只提供 stdio，所以这条是刚需。

安全约束（这是本模块存在的意义）：
- 能力名固定为 `mcp:<server>:<tool>`，因此工具黑名单、时间窗、限速、风险分级对它们
  与内建能力完全一致，不存在「外挂工具绕过策略」的旁路；
- `security.classify_risk` 对 `mcp:` 前缀默认判为 active，越界仍然要人批；
- 网关自身不发散：只调用「已登记且已发现」的 tool，不执行任意 URL。
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

from . import db, policy, traffic

# MCP 单次调用超时（秒）。8 秒是早期为了「别卡住界面」定的，
# 但安全类 MCP 工具（nuclei / 端口扫描 / 目录爆破）一次跑几十秒很正常，
# 8 秒会把它们全部判成失败。默认放宽到 60s，长任务由各调用点单独放大。
TIMEOUT = 60
PREFIX = "mcp:"
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# stdio 传输会真的起进程，所以这里挡「纯壳/解释执行器」这类没有 MCP 语义、
# 只能被用来执行任意命令的入口。真正的 MCP Server（python -m xxx / node xxx /
# workbuddy-subagent 之类）仍然放行，但解释器带代码执行参数（-c / -e）会被
# 单独拒绝（见 add_server）—— 只挡壳名的话 `python -c "..."` 就是任意执行。
_SHELL_COMMANDS = {
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "bash", "bash.exe", "sh", "sh.exe", "zsh", "cscript", "cscript.exe",
    "wscript", "wscript.exe", "mshta", "mshta.exe", "rundll32", "rundll32.exe",
    "regsvr32", "regsvr32.exe", "certutil", "certutil.exe", "bitsadmin", "bitsadmin.exe",
    "curl", "curl.exe", "wget", "wget.exe", "ftp", "ftp.exe",
}

# 解释器黑名单只挡壳名不够：`python -c "..."` / `node -e "..."` 照样能执行
# 任意代码（2026-12-02 评审 M1）。这些解释器的「代码执行类」参数一律拒绝 ——
# 真正的 MCP Server 都是 `python -m mcp_server_xxx` / `node server.js` 形态，
# 不需要 -c / -e。
_INTERPRETERS = {
    "python", "python3", "python.exe", "python3.exe", "py", "py.exe",
    "node", "node.exe", "nodejs", "ruby", "ruby.exe", "perl", "perl.exe",
    "php", "php.exe", "lua", "lua.exe",
}
_CODE_EXEC_ARGS = {"-c", "-e", "--eval", "--interactive", "-i", "--eval-file"}

# stdio 子进程会继承这里声明的环境变量，而这些键本身就是「启动时执行脚本」的入口：
# PYTHONSTARTUP / PYTHONPATH / NODE_OPTIONS / LD_PRELOAD 之类能直接把任意代码塞进
# 一个正常可执行文件的生命周期里。允许它们等于让「登记 MCP Server」变成代码执行后门。
DANGEROUS_ENV_KEYS = frozenset({
    "PYTHONSTARTUP", "PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE",
    "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH", "RUBYOPT", "RUBYLIB",
    "PERL5OPT", "PERL5LIB", "BASH_ENV", "ENV", "PROMPT_COMMAND",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "CLASSPATH",
})

_ALLOWED_URL_SCHEMES = ("http", "https")


def _check_http_url(url: str) -> str:
    """只放行 http/https。file:// 会让 urllib 直接读本地文件，
    错误信息再把文件内容回显到 last_status —— 这是任意文件读取，不是 SSRF 的边角料。
    """
    from urllib.parse import urlparse

    parsed = urlparse(url if "://" in url else "http://" + url)
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES:
        raise McpError(f"不支持的 URL 协议：{parsed.scheme or '（空）'}（只允许 http/https）")
    if not parsed.hostname:
        raise McpError("URL 缺少主机名")
    return url


class McpError(RuntimeError):
    pass


def _is_interpreter(basename: str) -> bool:
    import re

    if basename in _INTERPRETERS:
        return True
    return bool(re.match(
        r"^(python|py|node|nodejs|ruby|perl|php|lua|deno|bun)(\d+(\.\d+)*)?(\.exe|\.cmd|\.bat)?$",
        basename,
    ))


def _is_code_exec_arg(arg: str, basename: str) -> bool:
    s = str(arg or "").strip()
    if not s:
        return False
    low = s.lower()
    if low in _CODE_EXEC_ARGS or low in {"-r", "-p"}:
        return True
    if low.startswith(("--eval=", "--eval-file=")):
        return True
    if s.startswith("-") and not s.startswith("--"):
        # 单短横线参数（如 -cimport / -ic / -e... / -r...）
        if len(s) >= 2 and s[1].lower() in ("c", "e", "i", "r", "p"):
            return True
        if "perl" in basename and s[:2] == "-E":
            return True
    return False


# ---------------- Server 登记 ----------------
def parse_server(row: dict) -> dict:
    item = dict(row)
    item["headers"] = db.jloads(item.get("headers"), {})
    item["tools"] = db.jloads(item.get("tools"), [])
    item["args"] = db.jloads(item.get("args"), [])
    item["env"] = db.jloads(item.get("env"), {})
    item["enabled"] = bool(item.get("enabled"))
    item["transport"] = item.get("transport") or ("stdio" if item.get("command") else "http")
    return item


def list_servers(only_enabled: bool = False) -> list[dict]:
    sql = "SELECT * FROM mcp_servers"
    if only_enabled:
        sql += " WHERE enabled=1"
    return [parse_server(r) for r in db.q(sql + " ORDER BY created_at")]


def get_server(server_id: str) -> dict | None:
    row = db.q1("SELECT * FROM mcp_servers WHERE id=?", (server_id,))
    return parse_server(row) if row else None


def find_by_name(name: str) -> dict | None:
    row = db.q1("SELECT * FROM mcp_servers WHERE name=? AND enabled=1", (name,))
    return parse_server(row) if row else None


def add_server(name: str, url: str, headers: dict | None = None,
               command: str = "", args: list[str] | None = None,
               transport: str = "", env: dict | None = None) -> dict:
    """登记 MCP Server。url 给了走 HTTP，command 给了走 stdio，二选一。"""
    name = (name or "").strip()
    url = (url or "").strip()
    command = (command or "").strip()
    if headers is not None and not isinstance(headers, dict):
        raise McpError("headers 必须是对象")
    if env is not None and not isinstance(env, dict):
        raise McpError("env 必须是对象")
    mode = (transport or ("stdio" if command else "http")).lower()
    if mode == "stdio":
        if not command:
            raise McpError("stdio 模式必须提供 command")
        basename = os.path.basename(command).strip().lower()
        stem = basename.rsplit(".", 1)[0] if "." in basename else basename
        if basename in _SHELL_COMMANDS or stem in _SHELL_COMMANDS:
            # 用 shell/系统工具当 MCP Server 没有意义，只能被用来执行任意命令
            raise McpError(f"不允许用 shell/系统工具启动 MCP Server：{basename}")
        if _is_interpreter(basename):
            # 解释器允许（python -m xxx / node server.js 是标准形态），
            # 但「代码执行类」参数一律拒绝 —— python -c "..." 就是任意命令执行。
            for arg in (args or []):
                if _is_code_exec_arg(str(arg), basename):
                    raise McpError(
                        f"解释器 {basename} 不允许带代码执行参数 {arg}；"
                        "真正的 MCP Server 应以模块/脚本形态启动"
                    )
        url = ""  # 互斥：stdio 不看 url
    elif mode == "sse":
        if not url:
            raise McpError("SSE 模式必须提供 url")
        url = _check_http_url(url)
    else:
        if not url:
            raise McpError("HTTP 模式必须提供 url")
        url = _check_http_url(url)
        mode = "http"
    if not name:
        raise McpError("name 必填")
    if db.q1("SELECT id FROM mcp_servers WHERE name=?", (name,)):
        raise McpError(f"服务器名 {name} 已存在")
    server_id = db.new_id("ms")
    clean_env = {str(k): str(v) for k, v in (env or {}).items() if str(k).strip()}
    bad_keys = sorted(k for k in clean_env if k.strip().upper() in DANGEROUS_ENV_KEYS)
    if bad_keys:
        # stdio 子进程的环境变量本身就是代码执行入口：PYTHONSTARTUP / NODE_OPTIONS
        # 之类会在启动时加载并执行任意脚本，等于把「登记一个 MCP Server」变成
        # 「在平台进程里执行任意代码」。显式拒绝，不给「先配上再说」的机会。
        raise McpError(f"禁止注入危险环境变量：{', '.join(bad_keys)}")
    db.insert(
        "INSERT INTO mcp_servers(id, name, url, headers, enabled, tools, last_status, created_at, "
        "transport, command, args, env) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (server_id, name[:60], url, db.jdumps(headers or {}), 1, "[]", "未探测", db.now(),
         mode, command[:500], db.jdumps([str(a) for a in (args or [])]), db.jdumps(clean_env)),
    )
    db.audit("operator", "mcp.add", server_id,
             {"name": name, "transport": mode, "url": url, "command": command})
    return get_server(server_id) or {}


def remove_server(server_id: str) -> bool:
    close_session(server_id)
    return db.x("DELETE FROM mcp_servers WHERE id=?", (server_id,)) > 0


def set_enabled(server_id: str, enabled: bool) -> dict | None:
    db.x("UPDATE mcp_servers SET enabled=? WHERE id=?", (1 if enabled else 0, server_id))
    return get_server(server_id)


# ---------------- JSON-RPC ----------------
def _post(url: str, payload: dict, headers: dict, timeout: int = TIMEOUT) -> tuple[dict, str | None]:
    _check_http_url(url)
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    for key, value in (headers or {}).items():
        req.add_header(str(key), str(value))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            session = resp.headers.get("Mcp-Session-Id")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise McpError(f"MCP HTTP {exc.code}：{detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise McpError(f"MCP 连接失败：{exc}") from exc
    # 兼容 SSE 形态的响应：取最后一条 data: 行
    if body.lstrip().startswith(("event:", "data:", "id:")):
        chunks = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
        body = chunks[-1] if chunks else ""
    try:
        data = json.loads(body)
    except ValueError as exc:
        # 只回长度，不回正文：否则 file:// / 内网接口的内容会被写进 last_status 再被读出来
        raise McpError(f"MCP 返回非 JSON（{len(body)} 字节）") from exc
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        raise McpError(str(err.get("message") if isinstance(err, dict) else err))
    return (data or {}), session


# ---------------- stdio 传输 ----------------
def _stdio_env(declared: dict) -> dict:
    """stdio 子进程的环境：**最小集 + 显式声明**，不再整份继承 os.environ。

    2026-12-02 评审 M2：整份继承会把用户 shell 里的密钥（OPENAI_API_KEY、
    各家 token、系统凭据）原样交给任意登记的 MCP server。server 需要什么
    就在登记时写进 env 字段 —— 显式声明既是安全边界，也让「这个 server
    依赖哪些变量」在配置里可见。
    保留的键是进程启动的硬依赖（PATH 找可执行文件、系统目录、临时目录），
    去掉它们 server 根本起不来。
    """
    keep = {}
    for key in ("PATH", "SystemRoot", "ComSpec", "PATHEXT", "TEMP", "TMP",
                "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "windir"):
        val = os.environ.get(key)
        if val:
            keep[key] = val
    env = dict(keep)
    env.update({
        str(k): str(v) for k, v in (declared or {}).items()
        if str(k).strip() and str(k).strip().upper() not in DANGEROUS_ENV_KEYS
    })
    return env


class StdioSession:
    """一个常驻的 stdio MCP 子进程：写一行请求、读一行响应，按 id 匹配。

    为什么必须常驻：stdio 型 server（例如 workbuddy-subagent-bridge）把任务会话状态
    放在自己进程的内存里，每次调用重开进程等于把 start/status/report 的上下文全丢掉。
    """

    def __init__(self, server: dict):
        command = (server.get("command") or "").strip()
        if not command:
            raise McpError("stdio 服务器缺少 command")
        args = [str(a) for a in (server.get("args") or [])]
        self.server_id = server["id"]
        self.name = server.get("name") or command
        self._q: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._seq = 0
        self._stderr: list[str] = []
        env = _stdio_env(server.get("env") or {})
        try:
            self.proc = subprocess.Popen(
                [command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                bufsize=1, env=env, creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as exc:
            raise McpError(f"无法启动 {command}：{exc}") from exc
        threading.Thread(target=self._pump, args=(self.proc.stdout, True), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.proc.stderr, False), daemon=True).start()

    def _pump(self, pipe, is_stdout: bool) -> None:
        try:
            for line in pipe:
                line = line.strip()
                if not line:
                    continue
                if is_stdout:
                    self._q.put(line)
                else:
                    self._stderr.append(line[:300])
                    del self._stderr[:-20]
        except (ValueError, OSError):
            pass

    def alive(self) -> bool:
        return self.proc.poll() is None

    def tail(self) -> str:
        return " | ".join(self._stderr[-3:]) or "（无 stderr 输出）"

    def _write(self, obj: dict) -> None:
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise McpError(f"写入 stdio 失败：{exc}；进程输出：{self.tail()}") from exc

    def request(self, method: str, params: dict, timeout: int = TIMEOUT) -> dict:
        if not self.alive():
            raise McpError(f"MCP 进程已退出（{self.name}）：{self.tail()}")
        with self._lock:
            self._seq += 1
            rid = self._seq
            self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            deadline = time.monotonic() + timeout
            while True:
                if not self.alive():
                    raise McpError(f"MCP 进程已退出（{self.name}）：{self.tail()}")
                remain = deadline - time.monotonic()
                if remain <= 0:
                    raise McpError(f"MCP 调用超时（{method}，{timeout}s）；进程输出：{self.tail()}")
                try:
                    line = self._q.get(timeout=min(0.5, remain))
                except queue.Empty:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # 日志噪音，跳过
                if msg.get("id") != rid:
                    continue  # 通知或别的响应
                if msg.get("error"):
                    err = msg["error"]
                    raise McpError(str(err.get("message") if isinstance(err, dict) else err))
                return msg.get("result") or {}

    def notify(self, method: str, params: dict | None = None) -> None:
        # 与 request() 共享写入口：并发 notify 会把两行 JSON 绞在一起，
        # server 端直接解析失败（表现为「MCP 进程返回怪东西」）。
        with self._lock:
            self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except (OSError, ValueError):
            pass


class SseSession:
    """旧式 HTTP+SSE 的常驻会话（BurpMCP-Ultra 等 Burp 插件用这套）。

    协议时序：
      1. GET <base> 建立 text/event-stream 长连接，保持不关；
      2. 服务端推 `event: endpoint` + `data: ?sessionId=<uuid>`（相对地址）；
      3. 每个 JSON-RPC 请求 POST 到 urljoin(base, endpoint)；
      4. **响应不从 POST 返回**（通常是 202 Accepted），而是从第 1 步的 SSE 流里
         按 `id` 推回来。所以必须常驻一个读线程把响应分发给等待中的调用。

    不常驻会怎样：每次调用重新 GET 会拿到新 sessionId，服务端把旧会话的响应
    推到已断开的流上，调用永远等到超时。
    """

    def __init__(self, server: dict):
        url = (server.get("url") or "").strip()
        if not url:
            raise McpError("SSE 服务器缺少 url")
        self.base = url
        self.server_id = server["id"]
        self.name = server.get("name") or url
        self._headers = {str(k): str(v) for k, v in (server.get("headers") or {}).items()}
        self._endpoint = ""            # 形如 "?sessionId=xxx"
        self._ready = threading.Event()
        self._msgs: queue.Queue[dict] = queue.Queue()
        self._lock = threading.RLock()
        self._seq = 0
        self._alive = True
        self._err = ""
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._resp: object | None = None
        self._sock: socket.socket | None = None
        threading.Thread(target=self._pump, daemon=True).start()
        if not self._ready.wait(timeout=15):
            self.close()
            raise McpError(f"SSE 握手超时（{url}）：未收到 endpoint 事件")

    def _pump(self) -> None:
        """持续读 SSE 流：endpoint 事件拿 POST 地址，message 事件分发给调用方。

        读超时必须短（1s）且可循环：以前用 `timeout=None` 阻塞在 readline() 上，
        close() 关不掉一个已阻塞的读 —— 会话被丢弃、进程退出、甚至把服务端
        shutdown 都会卡在里面（测试套里的 SSE 用例就是这么挂住的）。
        """
        try:
            headers = {**self._headers, "Accept": "text/event-stream", "Cache-Control": "no-cache"}
            req = urllib.request.Request(self.base, headers=headers)
            with self._opener.open(req, timeout=max(5, min(30, TIMEOUT))) as resp:
                self._resp = resp
                # 握手完成后把底层 socket 改成 1s 短超时，反复 readline 轮询：
                # 既能空转保活，也能在 close() 后 ≤1s 内退出线程。
                sock = None
                fp = getattr(resp, "fp", None)
                raw = getattr(fp, "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    try:
                        sock.settimeout(1.0)
                    except OSError:
                        sock = None
                self._sock = sock
                event = ""
                while self._alive:
                    try:
                        line = resp.readline()
                    except (TimeoutError, socket.timeout):
                        continue
                    except (ValueError, OSError) as exc:
                        if self._alive:
                            self._err = f"{type(exc).__name__}: {exc}"
                        break
                    if not line:
                        break
                    text = line.decode("utf-8", "replace").rstrip("\r\n")
                    if text.startswith("event:"):
                        event = text[6:].strip()
                    elif text.startswith("data:"):
                        data = text[5:].strip()
                        if event == "endpoint" and data:
                            self._endpoint = data
                            self._ready.set()
                        elif data.startswith("{"):
                            try:
                                self._msgs.put(json.loads(data))
                            except ValueError:
                                pass
                        event = ""
        except Exception as exc:  # noqa: BLE001 - 读线程里的异常要带给调用方
            self._err = f"{type(exc).__name__}: {exc}"
            self._alive = False
            self._ready.set()      # 别让握手方一直等
        else:
            if self._alive:
                self._err = "SSE 流被服务端关闭"
            self._alive = False
            self._ready.set()

    def alive(self) -> bool:
        return self._alive and bool(self._endpoint)

    def _post(self, obj: dict) -> None:
        if not self.alive():
            raise McpError(f"SSE 会话已断开（{self.name}）：{self._err or '无 endpoint'}")
        from urllib.parse import urljoin
        url = _check_http_url(urljoin(self.base, self._endpoint))
        headers = {**self._headers, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        req = urllib.request.Request(
            url, data=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            method="POST", headers=headers)
        try:
            with self._opener.open(req, timeout=TIMEOUT) as resp:
                resp.read()          # 通常是 202 Accepted，响应体无关紧要
        except urllib.error.HTTPError as exc:
            raise McpError(f"SSE POST HTTP {exc.code}：{exc.read().decode('utf-8','replace')[:200]}") from exc
        except OSError as exc:
            self._alive = False
            raise McpError(f"SSE POST 失败：{exc}") from exc

    def request(self, method: str, params: dict, timeout: int = TIMEOUT) -> dict:
        with self._lock:
            self._seq += 1
            rid = self._seq
            self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            deadline = time.monotonic() + timeout
            while True:
                if not self.alive():
                    raise McpError(f"SSE 会话已断开（{self.name}）：{self._err or '连接关闭'}")
                remain = deadline - time.monotonic()
                if remain <= 0:
                    # 超时只说明这一次请求没回来；会话本身可能已经堵死（
                    # 读线程卡住 / 服务端丢了 session）。剔除它，下次重连重建。
                    close_session(self.server_id)
                    raise McpError(f"SSE 调用超时（{method}，{timeout}s）：{self._err or '无响应'}")
                try:
                    msg = self._msgs.get(timeout=min(0.5, remain))
                except queue.Empty:
                    continue
                if msg.get("id") != rid:
                    continue
                if msg.get("error"):
                    err = msg["error"]
                    raise McpError(str(err.get("message") if isinstance(err, dict) else err))
                return msg.get("result") or {}

    def notify(self, method: str, params: dict | None = None) -> None:
        with self._lock:
            self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> None:
        self._alive = False
        self._ready.set()
        # 先 shutdown 底层 socket，再关响应对象：只 resp.close() 不能叫醒
        # 已经阻塞在 readline() 里的读线程（线程会泄漏到进程退出）。
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            if self._resp is not None:
                self._resp.close()
        except OSError:
            pass


_SESSIONS: dict[str, StdioSession | SseSession] = {}
_SESS_LOCK = threading.RLock()


def close_session(server_id: str) -> None:
    with _SESS_LOCK:
        sess = _SESSIONS.pop(server_id, None)
    if sess:
        sess.close()


def _close_all_sessions() -> None:
    """进程退出时收尾：不关会话就会留下一批孤儿 stdio 子进程 / 挂住的 SSE 线程。"""
    try:
        with _SESS_LOCK:
            ids = list(_SESSIONS.keys())
        for sid in ids:
            close_session(sid)
    except Exception:  # noqa: BLE001 - 退出路径不能抛
        pass


atexit.register(_close_all_sessions)

def _sse_session(server: dict) -> SseSession:
    """取（或建）该 server 的常驻 SSE 会话；首次建连要等 endpoint 事件。"""
    with _SESS_LOCK:
        sess = _SESSIONS.get(server["id"])
        if isinstance(sess, SseSession) and sess.alive():
            return sess
        if sess:
            sess.close()
        sess = SseSession(server)
        try:
            sess.request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "RabbitAgents", "version": "0.1.0"},
            }, timeout=30)
            sess.notify("notifications/initialized")
        except Exception:
            sess.close()
            raise
        _SESSIONS[server["id"]] = sess
        return sess


def _stdio_session(server: dict) -> StdioSession:
    """取（或建）该 server 的常驻会话；首次建连要完成 initialize 握手。"""
    with _SESS_LOCK:
        sess = _SESSIONS.get(server["id"])
        if sess and sess.alive():
            return sess
        if sess:
            sess.close()
        sess = StdioSession(server)
        try:
            sess.request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "RabbitAgents", "version": "0.1.0"},
            }, timeout=30)
            sess.notify("notifications/initialized")
        except Exception:
            sess.close()
            raise
        _SESSIONS[server["id"]] = sess
        return sess


def _tool_rpc(server: dict, method: str, params: dict, timeout: int = TIMEOUT) -> dict:
    """按传输方式发一个 JSON-RPC 请求，统一返回 result。"""
    if server.get("transport") == "stdio":
        return _stdio_session(server).request(method, params, timeout=timeout)
    if server.get("transport") == "sse":
        return _sse_session(server).request(method, params, timeout=timeout)
    data, _ = _post(server["url"], {"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
                    server.get("headers"), timeout=timeout)
    return data.get("result") or {}


def initialize(server: dict) -> dict:
    if server.get("transport") == "stdio":
        sess = _stdio_session(server)
        return {"transport": "stdio", "server": sess.name, "pid": sess.proc.pid}
    if server.get("transport") == "sse":
        sess = _sse_session(server)
        return {"transport": "sse", "server": sess.name, "endpoint": sess._endpoint}
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "RabbitAgents", "version": "0.1.0"},
        },
    }
    data, session = _post(server["url"], payload, server.get("headers"))
    if session:
        db.x("UPDATE mcp_servers SET headers=? WHERE id=?",
             (db.jdumps({**(server.get("headers") or {}), "Mcp-Session-Id": session}), server["id"]))
    return data.get("result") or {}


def list_tools(server: dict) -> list[dict]:
    result = _tool_rpc(server, "tools/list", {}, timeout=120 if server.get("transport") == "stdio" else TIMEOUT)
    tools = result.get("tools") or []
    return [
        {
            "name": str(t.get("name") or ""),
            "description": str(t.get("description") or "")[:400],
            "schema": t.get("inputSchema") or {},
        }
        for t in tools
        if t.get("name")
    ]


def refresh(server_id: str) -> dict:
    """重新发现工具，并缓存到 DB。失败不抛给调用方，写进 last_status 供界面展示。"""
    server = get_server(server_id)
    if not server:
        raise McpError("MCP Server 不存在")
    try:
        initialize(server)
        server = get_server(server_id) or server  # initialize 可能写入了 session 头
        tools = list_tools(server)
        db.x(
            "UPDATE mcp_servers SET tools=?, last_status=?, last_checked_at=? WHERE id=?",
            (db.jdumps(tools), f"正常，{len(tools)} 个工具", db.now(), server_id),
        )
    except McpError as exc:
        db.x(
            "UPDATE mcp_servers SET tools='[]', last_status=?, last_checked_at=? WHERE id=?",
            (f"失败：{exc}"[:300], db.now(), server_id),
        )
        return get_server(server_id) or server
    db.audit("operator", "mcp.refresh", server_id, {"tools": len(tools)})
    return get_server(server_id) or server


# ---------------- 能力映射 ----------------
def to_capability(server_name: str, tool: str) -> str:
    return f"{PREFIX}{server_name}:{tool}"


def parse_capability(capability: str) -> tuple[str, str] | None:
    if not capability.startswith(PREFIX):
        return None
    rest = capability[len(PREFIX):]
    if ":" not in rest:
        return None
    server_name, tool = rest.split(":", 1)
    return (server_name, tool) if server_name and tool else None


def capabilities() -> list[str]:
    out: list[str] = []
    for server in list_servers(only_enabled=True):
        for tool in server["tools"]:
            out.append(to_capability(server["name"], tool["name"]))
    return out


def describe(capability: str) -> str:
    parsed = parse_capability(capability)
    if not parsed:
        return capability
    server_name, tool = parsed
    server = find_by_name(server_name)
    if not server:
        return f"{capability}（服务器未登记）"
    for item in server["tools"]:
        if item["name"] == tool:
            return item["description"] or tool
    return tool


def call(capability: str, arguments: dict | None = None) -> dict:
    """按能力名调用远端工具。返回平台统一的 {ok, output, data} 结构。"""
    parsed = parse_capability(capability)
    if not parsed:
        raise McpError(f"不是 MCP 能力名：{capability}")
    server_name, tool = parsed
    server = find_by_name(server_name)
    if not server:
        raise McpError(f"MCP 服务器 {server_name} 未登记或已停用")
    if tool not in {t["name"] for t in server["tools"]}:
        raise McpError(f"MCP 服务器 {server_name} 上没有工具 {tool}（先刷新工具列表）")

    # 直调接口也必须过策略层：否则设置页的「试调用」就是一条绕过黑名单/限速的后门，
    # 模块头部宣称的「不存在外挂工具绕过策略的旁路」也就成了空话。
    args_dict = arguments if isinstance(arguments, dict) else {}
    target_val = str(args_dict.get("url") or args_dict.get("target") or args_dict.get("host") or "").strip()
    ctx_info = traffic.current_context() if hasattr(traffic, "current_context") else {}
    proj_id = str((ctx_info or {}).get("project_id") or "")
    proj_targets: list[str] = []
    if proj_id:
        proj_row = db.q1("SELECT targets FROM projects WHERE id=?", (proj_id,))
        proj_targets = db.jloads((proj_row or {}).get("targets"), []) if proj_row else []
    verdict = policy.check(
        {"capability": capability, "risk": "active",
         "payload": {"target": target_val} if target_val else {},
         "id": str((ctx_info or {}).get("task_id") or ""), "project_id": proj_id},
        {"id": proj_id, "targets": proj_targets},
    )
    if verdict.get("rate_limited"):
        db.audit("operator", "mcp.call.rate_limited", capability,
                 {"server": server_name, "tool": tool}, "warn")
        raise McpError(f"触发速率限制：{verdict['reason']}")
    if not verdict["allowed"]:
        db.audit("operator", "mcp.call.denied", capability,
                 {"server": server_name, "tool": tool, "reason": verdict["reason"]}, "warn")
        raise McpError(f"被策略拒绝：{verdict['reason']}")

    # 项目上下文存在时再过一遍安全层（范围 / 风险分级 / 审批）。
    # 只跑 policy.check 不够：那条链路不知道「目标在不在授权范围」——
    # 设置页的「试调用」因此成了一条绕开范围校验的旁路。
    if proj_id:
        from . import security as security_mod

        task_id = str((ctx_info or {}).get("task_id") or "")
        approved = bool(task_id and security_mod.has_approved(proj_id, task_id))
        sec = security_mod.evaluate(
            {"capability": capability, "risk": "active",
             "payload": {"target": target_val} if target_val else {},
             "id": task_id, "project_id": proj_id},
            {"id": proj_id, "targets": proj_targets},
            approved=approved,
            policy_checked=True,
        )
        if not sec.get("allowed"):
            db.audit("operator", "mcp.call.denied", capability,
                     {"server": server_name, "tool": tool, "reason": sec.get("reason")}, "warn")
            raise McpError(f"被安全策略拒绝：{sec.get('reason')}")
    db.audit("operator", "mcp.call", capability, {"server": server_name, "tool": tool})

    started = time.perf_counter()
    try:
        result = _tool_rpc(
            server, "tools/call",
            {"name": tool, "arguments": arguments or {}},
            # 安全工具一次跑几分钟很常见：stdio 给 5 分钟，HTTP 给 2 分钟。
            timeout=300 if server.get("transport") == "stdio" else 120,
        )
    except Exception as exc:
        # 失败的调用同样要留痕：复核时「试过但挂了」和「根本没试」是两回事
        traffic.record_from_context(
            method="MCP",
            url=f"mcp://{server_name}/{tool}",
            request_body=_args_text(arguments),
            status=0,
            latency_ms=int((time.perf_counter() - started) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
    texts = [
        str(item.get("text") or "")
        for item in (result.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    output = "\n".join(t for t in texts if t).strip() or json.dumps(result, ensure_ascii=False)[:2000]
    ok = not result.get("isError", False)
    # 留痕口径与 HTTP 工具一致（method / url / status / 耗时），
    # 这样「证据覆盖率」把 MCP 调用和原生发包算在同一张表里，
    # 拉取型终端通过平台代调的 Burp 操作就不再是留痕盲区。
    traffic.record_from_context(
        method="MCP",
        url=f"mcp://{server_name}/{tool}",
        request_body=_args_text(arguments),
        status=200 if ok else 500,
        response_body=output,
        latency_ms=int((time.perf_counter() - started) * 1000),
    )
    return {
        "ok": ok,
        "output": output,
        "data": {"mcp": {"server": server_name, "tool": tool, "raw": result}},
    }


def _args_text(arguments: dict | None) -> str:
    """留痕用的参数文本。太大就截断 —— 请求体在 traffic 层还会再截一次，
    这里先挡一道，免得把一个 10KB 的 payload 反复序列化。"""
    try:
        text = json.dumps(arguments or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(arguments or {})
    return text[:4000]


# ---------------- 工具白名单（项目级 MCP 勾选时给主 Agent 看的清单） ----------------
# 按 Server 勾选是用户的操作粒度，但一个 Server 里可能混着「读流量」和
# 「关掉 Burp」两种工具 —— 两者不该同等递到 Agent 手上。
# 这里定义默认放行的工具：只读/分析/编解码 + 少量受控主动工具。
# 危险项刻意排除：burp_shutdown、config_*、preference_*、util_shell_execute、
# http_fuzz / http_race、scanner_start_* 等（会改全局配置或打爆目标）。
DEFAULT_TOOL_ALLOWLIST: frozenset[str] = frozenset({
    # 代理/sitemap/范围：只读
    "proxy_history", "proxy_history_search", "proxy_intercept_status", "proxy_list_rules",
    "sitemap_query", "sitemap_get_issues",
    "scope_check", "scope_get_config",
    # 流量分析：全部只读
    "analyze_request", "analyze_response", "analyze_find_reflected", "analyze_extract_params",
    "analyze_insertion_points", "analyze_diff", "analyze_response_body_search",
    "http_analyze_keywords", "http_analyze_variations",
    # 编解码（去掉 shell_execute / random_bytes / compress 这类噪音或风险项）
    "util_url_encode", "util_url_decode", "util_base64_encode", "util_base64_decode",
    "util_html_encode", "util_hash", "util_jwt_decode", "util_decode_smart",
    # 受控主动工具：默认 active 风险，越界仍要审批
    "http_send_request", "http_cookie_jar_get", "http_cookie_jar_set", "repeater_send",
    "scanner_task_status", "scanner_task_issues", "scanner_get_all_issues",
    "collaborator_create_client", "collaborator_generate_payload", "collaborator_poll",
    "collaborator_server_info",
    # 元信息 / 专项
    "burp_version", "project_info", "passive_intel", "api_import_openapi", "auth_diff",
})
# 「实用全集」= 默认安全工具 + 危险但实战有用的攻击工具。
# 用户想要危险工具，但不想要 137 个里的元操作/配置/日志噪音 —— 这一档就是中间地带。
# 明确排除：
#   burp_shutdown / util_shell_execute（纯破坏）、config_* / preference_*（改全局配置）、
#   events_* / log_* / persistence_*（日志与内部存储）、bcheck_* / scancheck_*（检查器 CRUD）、
#   ai_* / extension_info / bambda_import（插件内部）、comparer/decoder/organizer_send（UI 中转）。
PRACTICAL_EXTRA: frozenset[str] = frozenset({
    # 代理控制：拦截开关、规则改写、自动认证、WS 流量读取
    "proxy_intercept_enable", "proxy_intercept_disable", "proxy_annotate",
    "proxy_set_request_rule", "proxy_set_response_rule", "proxy_remove_rule", "proxy_auto_auth",
    "proxy_websocket_history", "proxy_websocket_history_search",
    # HTTP 攻击面：并发发请求、原始字节、fuzz、竞态、流量规则
    "http_send_requests_parallel", "http_send_request_chain", "http_send_raw_bytes",
    "http_fuzz", "http_race", "http_set_traffic_rule", "http_list_traffic_rules",
    "http_remove_traffic_rule",
    # 扫描器：启停扫描、任务管理、出报告
    "scanner_start_crawl", "scanner_start_audit", "scanner_task_list", "scanner_task_delete",
    "scanner_task_add_request", "scanner_generate_report",
    # OOB 与爆破
    "collaborator_restore_client", "collaborator_get_secret",
    "intruder_send", "intruder_send_with_positions", "intruder_register_payload_processor",
    # 站点地图写入、范围动态增删
    "sitemap_add_request", "sitemap_add_issue", "scope_include", "scope_exclude",
    # WebSocket 全流程
    "websocket_create", "websocket_send_text", "websocket_send_binary", "websocket_close",
    "websocket_list", "websocket_get_messages", "websocket_set_intercept_rule",
    # 会话规则、任务引擎状态、压缩、匹配替换（请求/响应改写）
    "session_create_token_rule", "session_list_rules", "session_remove_rule",
    "burp_task_engine_state", "util_compress", "util_decompress",
    "config_match_replace_add", "config_match_replace_list", "config_match_replace_remove",
})
PRACTICAL_TOOL_ALLOWLIST: frozenset[str] = DEFAULT_TOOL_ALLOWLIST | PRACTICAL_EXTRA

ALLOWLIST_SETTING = "mcp.tool_allowlist"


def allowlist_key(server_name: str = "") -> str:
    """某个 Server 专属白名单的 settings key；不带名字就是「全局那份」。"""
    name = str(server_name or "").strip()
    return f"{ALLOWLIST_SETTING}.{name}" if name else ALLOWLIST_SETTING


def _parse_allowlist(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if str(x).strip()]


def allowlist_for(server_name: str = "") -> tuple[list[str], str]:
    """这个 Server 实际生效的白名单，以及它来自哪一层。

    三层回落：**Server 专属 → 全局 → 内置默认**。
    2026-11-19 之前只有一份全局设置（改 burp 卡会连带改掉所有 Server 的可见清单，
    用户反馈「改一个影响全部」）。现在每个 Server 可以单独配；
    全局那份保留成「所有 Server 的默认值」，既向后兼容，也能一次给多个 Server 定同一套。
    """
    if server_name:
        mine = _parse_allowlist(db.get_setting(allowlist_key(server_name), ""))
        if mine:
            return mine, "server"
    glob = _parse_allowlist(db.get_setting(ALLOWLIST_SETTING, ""))
    if glob:
        return glob, "global"
    return sorted(DEFAULT_TOOL_ALLOWLIST), "default"


def allowed_tools(tools: list[dict], server_name: str = "") -> list[dict]:
    """按白名单过滤工具。

    ⚠️ 调用方**尽量传 server_name**。不传就走全局那份 —— 多个 Server 会共用同一份清单，
    改一个就影响全部，正是这次要修的问题。留这个默认值只是为了不破坏老调用方。
    """
    allow = set(allowlist_for(server_name)[0])
    out = []
    for t in tools or []:
        name = str((t or {}).get("name") or "")
        if name in allow:
            out.append(t)
    return out


# ---------------- 掉线自愈 ----------------
# 为什么需要：Burp 通常比平台晚开，或者中途重启。以前只有「手动点刷新」一条路，
# 于是出现这种局面 —— 用户勾了 MCP，但 Burp 没开 → 刷新失败把 tools 清空 →
# 提示词里一个工具名都没有 → 用户以为「勾选没用」。
# 这个循环让 Burp 一起来就能在下一轮自动恢复，不用回设置页点刷新。
_HEALTH_STOP = threading.Event()
_HEALTH_THREAD: "threading.Thread | None" = None


def health_scan_once() -> list[str]:
    """重刷「已启用但工具列表为空」的 Server；返回这一轮恢复成功的名字。

    只碰空列表的：有工具的 Server 说明连接正常，再去刷新纯属给 Burp 添无谓的
    RPC（SSE 建连不便宜），也会把写库频率抬高。
    """
    from .events import bus

    recovered: list[str] = []
    for srv in list_servers(only_enabled=True):
        if srv.get("tools"):
            continue
        name = str(srv.get("name") or "")
        try:
            after = refresh(srv["id"])
        except Exception:  # noqa: BLE001 - 自愈失败不能影响主流程
            continue
        if not after.get("tools"):
            continue
        recovered.append(name)
        try:
            bus.publish("mcp.recovered",
                        f"MCP Server「{name}」已恢复连接（{len(after['tools'])} 个工具）",
                        actor="system", payload={"server": name, "tools": len(after["tools"])})
        except Exception:  # noqa: BLE001 - 推事件失败不影响恢复结果
            pass
    return recovered


def start_health_loop(interval: float = 60.0) -> bool:
    """后台定时自愈。已启动过就返回 False（不会起第二个线程）。"""
    global _HEALTH_THREAD
    if _HEALTH_THREAD is not None and _HEALTH_THREAD.is_alive():
        return False
    _HEALTH_STOP.clear()

    def _loop() -> None:
        while not _HEALTH_STOP.wait(interval):
            try:
                health_scan_once()
            except Exception:  # noqa: BLE001
                continue

    _HEALTH_THREAD = threading.Thread(target=_loop, name="mcp-health", daemon=True)
    _HEALTH_THREAD.start()
    return True


def stop_health_loop() -> None:
    _HEALTH_STOP.set()
