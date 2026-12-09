"""CLI 协议探测：给一个可执行文件，推断通用通道该怎么配。

为什么有这个东西
----------------
通用通道要手填四个字段（bin / args / prompt_via / output），而 CLI 世界
没有标准：有的要子命令 `run`，有的提示词走 stdin，有的输出 NDJSON。
填错的表现是「桥显示在线但一条任务也跑不成」，很难排查。

这个模块做的是**只读探测**：跑 --help 与一句无害提示词，用桥侧同款解析逻辑
（`tools/generic_provider.py`）分析输出，给出带置信度的配置建议。

安全边界（硬约束）
------------------
- 只执行用户明确指定的 bin，不加 shell、不拼字符串命令
- stdin 默认 DEVNULL；试 stdin 模式时才喂一句无害提示词
- 每次执行 20s 超时，超时 kill
- 提示词固定为「回复两个字：就绪」，不写文件、不改配置、不传凭据
- **不写盘**：探测结果只返回给调用方，由用户在界面上确认后才落配置

能力边界（不假装）
------------------
- 探测不出来就明确标 low confidence / unknown，不瞎猜
- 认证类问题（未登录/没额度）探测不出来，那是 check_ready.py 的活
- 探测用的一次调用可能消耗 token，提示词已压到最短
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from shutil import which

try:  # 作为包导入（tests: from tools import probe_protocol）
    from . import _runtime as _rt
except ImportError:  # 作为脚本运行（python tools/probe_protocol.py）
    # 不能写 `from tools import _runtime`：脚本模式下 sys.path[0] 就是 tools/，
    # 而机器上可能装着 PyPI 的同名 `tools` 包，会优先命中它并报 ImportError。
    import _runtime as _rt  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent

# 无害的最小提示词：不诱导写文件、不联网、不执行破坏性动作
PROBE_PROMPT = "回复两个字：就绪"

TIMEOUT = 20

# 常见子命令：从 --help 的 usage 行里找，命中就作为固定参数。
# 不放单字母（p）和 prompt —— usage 里的 `<prompt>` 是参数占位符，
# 会被 \bp\b 误判成子命令，导致 configs.args 里多一个不存在的 run 参数。
_SUBCOMMANDS = ("run", "exec", "chat", "ask")

# 非交互「标志」形态：有些 CLI 没有子命令，靠一个 flag 进入单轮模式
# （grok 的 -p/--single、codex 的 --json、各种 --print/--headless）。
# 不识别它们就会把 TUI 拉起来 —— 探测卡到超时，用户屏幕上还多一个黑窗口。
# 只收「不带值」的标志；带值的（--output-format json）不猜，留给人工。
_NONINTERACTIVE_FLAGS = (
    "--single", "-p", "--print", "--headless", "--non-interactive",
    "--no-tui", "--quiet", "-q",
)

# stdout 保护上限（跟 generic_provider 对齐）
MAX_OUTPUT = 4 * 1024 * 1024


def _clean_env() -> dict:
    """去掉代理与打包痕迹，跟 check_ready 一致（本机探测不能被代理劫持）。"""
    drop = {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
            "ALL_PROXY", "all_proxy", "_MEIPASS", "_MEIPASS2", "_MEIPASS_ORIG",
            "PYTHONHOME", "PYTHONPATH"}
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("_MEI")}
    return env


def _run(argv: list[str], stdin_text: str | None = None, timeout: int = TIMEOUT) -> tuple[str, str, int]:
    """有界执行，返回 (stdout, stderr, returncode)；超时 kill 并回收。"""
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env=_clean_env(), cwd=str(ROOT),
            # 探测一个 TUI 型 CLI 时，它会抢先创建控制台窗口；隐藏掉，
            # 否则用户屏幕上莫名多一个黑框（实测 grok 就是这样）。
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        return "", f"{type(exc).__name__}: {exc}", -1
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        # .cmd 包装下真正干活的是 node 子进程：只杀外层 cmd 会留下孤儿，
        # 它继续持有 stdout 管道，communicate() 于是又卡满第二个超时。
        _rt.kill_tree(proc.pid)
        proc.kill()
        try:
            out, err = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:  # pragma: no cover
            out, err = "", ""
        err = (err or "") + "\n[探测超时，已终止]"
    return (out or "")[:MAX_OUTPUT], (err or "")[:MAX_OUTPUT], proc.returncode if proc.returncode is not None else -1


def _detect_subcommand(help_text: str) -> str:
    """从 --help 文本里找子命令；找不到返回空串。

    只看 usage / commands 附近，避免把正文里的普通单词当子命令。
    """
    if not help_text:
        return ""
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        low = line.lower()
        if "usage:" not in low and "commands:" not in low and "available commands" not in low:
            continue
        chunk = " ".join(lines[i:i + 6]).lower()
        # 剥掉 <...> / [...] 占位符，避免把 `<prompt>` / `[run]` 当子命令
        chunk = re.sub(r"[<\[][^>\]]*[>\]]", " ", chunk)
        # usage 形态：cli run [options]
        for sub in _SUBCOMMANDS:
            if re.search(rf"\b{sub}\b", chunk):
                return sub
    return ""


def _detect_noninteractive_flag(help_text: str) -> str:
    """从 --help 里找「单轮/非交互」标志，找到返回它（如 -p / --single）。

    判据：该标志的说明行里出现 single-turn / non-interactive / headless /
    print the response / no tui 这类字眼。只认不带值的标志 ——
    `--output-format <FORMAT>` 这种需要额外参数的，猜错就是一条坏命令。
    """
    if not help_text:
        return ""
    lines = help_text.splitlines()
    hints = ("single-turn", "single turn", "non-interactive", "noninteractive",
             "headless", "print the response", "prints the response", "no tui",
             "without the interactive")
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("-"):
            continue
        # 标志本身不能带 <占位符>（带值的标志不会自己生效）
        flag_part = stripped.split()[0].rstrip(",")
        if "<" in stripped.split(flag_part, 1)[-1][:40] and "[" not in stripped:
            continue
        # 说明可能在同一行，也可能在下一行（clap 的长格式）
        context = " ".join(lines[i:i + 3]).lower()
        if any(hint in context for hint in hints):
            # 优先长标志，读起来更清楚
            tokens = [t.strip(",") for t in re.split(r"[\s,/]+", stripped) if t.startswith("-")]
            for cand in _NONINTERACTIVE_FLAGS:
                if cand in tokens or flag_part == cand:
                    return cand
    return ""


def _looks_like_tui(text: str) -> bool:
    """输出里出现大量 ANSI 转义/光标控制 → 多半是把 TUI 拉起来了。"""
    if not text:
        return False
    esc = text.count("\x1b[")
    # 正常 CLI 输出偶尔也有颜色；超过这个量基本是全屏刷界面
    return esc > 20 or "\x1b[?1049h" in text or "\x1b[?47h" in text


def _analyze_output(stdout: str) -> tuple[str, str, str]:
    """判断输出形态与正文路径，返回 (output, text_path, evidence)。

    判定顺序跟 bridge 侧 extract_body 完全对齐：
    json 整段 → ndjson 逐行 → text。能抽出正文才算命中。
    """
    raw = (stdout or "").strip()
    if not raw:
        return "text", "", "无输出，按纯文本兜底"

    # 1) 整段 JSON
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            for key in ("text", "content", "result", "output", "response", "answer", "message"):
                if isinstance(obj.get(key), str) and obj[key].strip():
                    return "json", key, f"整段 JSON，正文字段 {key}"
            for key in ("result", "data", "message", "output", "response", "payload"):
                inner = obj.get(key)
                if isinstance(inner, dict):
                    for k2 in ("text", "content", "result", "output", "response"):
                        if isinstance(inner.get(k2), str) and inner[k2].strip():
                            return "json", f"{key}.{k2}", f"整段 JSON，正文字段 {key}.{k2}"
            return "json", "", "整段 JSON，正文路径需人工确认"
    except ValueError:
        pass

    # 2) NDJSON：逐行找带正文的 JSON 对象
    json_lines = 0
    body_path = ""
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        json_lines += 1
        if body_path:
            continue
        for key in ("text", "content", "result", "output", "response", "answer", "message"):
            if isinstance(obj.get(key), str) and obj[key].strip():
                body_path = key
                break
    if json_lines >= 2:
        return "ndjson", body_path, f"检测到 {json_lines} 行 JSON 事件" + (f"，正文在 {body_path}" if body_path else "，正文路径需人工确认")

    # 3) 纯文本
    return "text", "", "输出为纯文本"


def _looks_like_error(text: str) -> tuple[str, str]:
    """识别常见失败提示，返回 (结论, 原始证据行)。

    带原始行是为了让用户直接看到该跑哪条命令 —— 「可能需要登录」这种话
    没法定向，而 CLI 往往已经把 `xxx login --device-code` 打出来了。
    """
    low = (text or "").lower()
    for needle, why in (
        ("not signed in", "未登录"),
        ("not logged in", "未登录"),
        ("authentication required", "未登录"),
        ("unauthorized", "未授权"),
        ("invalid api key", "API key 无效"),
        ("insufficient balance", "余额不足"),
        ("usage limit", "用量上限"),
        ("api key", "可能缺 API key"),
    ):
        if needle in low:
            return why, _first_matching_line(text, needle)
    return "", ""


def _first_matching_line(text: str, needle: str, limit: int = 200) -> str:
    """挑出第一行含关键词的原文；若该行以冒号结尾，把下一行也带上。

    CLI 常把命令单独放一行（`... run:\n  grok login --device-code`），
    只取第一行会把最有用的那条命令丢掉。
    """
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if needle in line.lower():
            out = line.strip()
            if out.endswith(":") and i + 1 < len(lines):
                nxt = lines[i + 1].strip()
                if nxt:
                    out = f"{out} {nxt}"
            return out[:limit]
    return ""


def probe(bin_path: str, timeout: int = TIMEOUT) -> dict:
    """探测一个 CLI，返回配置建议。

    返回结构：
    {
      "ok": bool,
      "bin": str,
      "resolved": bool,
      "config": {"bin":..., "args":[], "prompt_via":"argv",
                 "output":"text", "text_path":""},
      "confidence": "high|medium|low",
      "evidence": [str, ...],
      "warning": str,
    }
    """
    result: dict = {
        "ok": False,
        "bin": bin_path,
        "resolved": False,
        "config": {"bin": bin_path, "args": [], "prompt_via": "argv",
                   "output": "text", "text_path": ""},
        "confidence": "low",
        "evidence": [],
        "warning": "",
    }
    bin_path = (bin_path or "").strip()
    if not bin_path:
        result["warning"] = "bin 不能为空"
        return result

    # 解析可执行文件：与 generic_provider.resolve_bin 同一口径。
    # 这一步除了 which，还会认包管理器目录（WinGet/Scoop/pnpm/Bun/Volta…）
    # 与空壳 .cmd —— 否则刚装完没刷新 PATH 时，探测会先报「找不到」，
    # 让用户以为这个 CLI 装坏了。
    resolved_bin = ""
    try:
        from tools import generic_provider as _gp
        resolved_bin = _gp.resolve_bin({"bin": bin_path})
    except Exception:  # noqa: BLE001 - 模块不可用时退回老的 which/路径判定
        resolved_bin = ""
    if resolved_bin:
        result["resolved"] = True
        # 用户填的是命令名、但它来自非 PATH 目录：把真实路径写进建议配置，
        # 否则保存后会指向一个「现在 which 得到、重启后又找不到」的名字。
        if (bin_path == resolved_bin or
                (os.sep not in bin_path and not (os.altsep and os.altsep in bin_path)
                 and not which(bin_path))):
            result["config"]["bin"] = resolved_bin
    else:
        raw = Path(bin_path)
        if (os.sep in bin_path or (os.altsep and os.altsep in bin_path)) and raw.is_file():
            # 文件在、但 cli_usable 判定不可用：典型的卸载残留空壳 .cmd。
            result["warning"] = (
                f"{bin_path} 存在，但它指向的入口（js/exe）已经不在了 —— "
                f"多半是卸载残留的空壳 .cmd/.bat。重装该 CLI，或改填真实的 "
                f"可执行文件路径。")
            return result
        result["warning"] = f"找不到可执行文件 {bin_path}；请填完整路径或确认已在 PATH"
        return result

    evidence: list[str] = []

    # 1) --help：先找非交互标志，再找子命令。
    #    顺序有讲究 —— TUI 型 CLI（grok）有子命令但直接跑提示词会开全屏界面，
    #    真正让它吐正文的是 -p/--single 这类标志。
    #    这里只依赖 tools/_runtime（零依赖），不再 import bridge_agent：
    #    打包成 exe 后桥模块是动态加载的，拖它进来会连带缺标准库而崩。
    cmd_head = _rt.cli_argv(resolved_bin)
    help_out, help_err, _ = _run([*cmd_head, "--help"], timeout=timeout)
    help_text = help_out or help_err
    flag = _detect_noninteractive_flag(help_text)
    sub = _detect_subcommand(help_text)
    if flag:
        result["config"]["args"] = [flag]
        evidence.append(f"--help 显示非交互标志 {flag}（单轮模式），已作为固定参数")
    elif sub:
        result["config"]["args"] = [sub]
        evidence.append(f"--help 显示子命令 {sub}，已作为固定参数")
    else:
        evidence.append("--help 未发现子命令或非交互标志，args 留空")

    # 2) 试 argv 模式（桥默认方式）
    argv = [*cmd_head, *result["config"]["args"], PROBE_PROMPT]
    out, err, code = _run(argv, timeout=timeout)
    combined = out or err
    err_hint, err_line = _looks_like_error(combined)
    if err_hint:
        detail = f"（原始输出：{err_line}）" if err_line else ""
        result["warning"] = (f"CLI 报告{err_hint}{detail}。"
                             f"参数已探测，但要先完成登录/授权才能真正跑任务。")

    if _looks_like_tui(combined):
        evidence.append("输出含大量终端控制序列 —— 像交互式 TUI，不是单轮输出")
        if not result["warning"]:
            result["warning"] = ("这个 CLI 默认会打开全屏界面。已在表单里保留探测到的参数，"
                                 "但请确认它支持单轮模式（如 -p / --single 子命令）。")
        out = ""  # TUI 的输出不能当正文

    got_body = bool((out or "").strip())
    if not got_body:
        # 3) argv 没输出，试 stdin 模式
        out2, err2, code2 = _run([*cmd_head, *result["config"]["args"]],
                                 stdin_text=PROBE_PROMPT, timeout=timeout)
        if (out2 or "").strip() and not _looks_like_tui(out2):
            result["config"]["prompt_via"] = "stdin"
            out = out2
            evidence.append("argv 模式无输出，stdin 模式有输出，提示词改用标准输入")
        else:
            evidence.append(f"argv 退出码 {code}、stdin 退出码 {code2} 均无输出，配置需人工确认")
    else:
        evidence.append("argv 模式拿到输出，提示词走参数末尾")

    # 4) 分析输出形态
    if (out or "").strip():
        mode, path, why = _analyze_output(out)
        result["config"]["output"] = mode
        result["config"]["text_path"] = path
        evidence.append(why)
        result["ok"] = True
        # 置信度：拿到正文 + 有 help 佐证（子命令或单轮标志）= high；只拿到正文 = medium
        result["confidence"] = "high" if ((flag or sub) and got_body) else "medium"
    else:
        evidence.append("没能拿到正文，保持默认 text 配置")

    result["evidence"] = evidence
    return result


if __name__ == "__main__":  # pragma: no cover - 手工调试入口
    import sys
    if len(sys.argv) < 2:
        print("用法: python tools/probe_protocol.py <bin路径或命令名>")
        raise SystemExit(2)
    print(json.dumps(probe(sys.argv[1]), ensure_ascii=False, indent=2))
