"""通用 CLI provider：不改代码就能接一个新 CLI。

为什么有这个东西
----------------
桥对每个 CLI 都要手写四件事：拼命令（`provider_argv`）、抓正文
（`parse_output`）、认失败（`CLI_FAILURE_PATTERNS`）、判静默
（`STREAM_PROVIDERS`）。前 6 个 provider 是逐个踩坑踩出来的，代价是
「想接新 CLI 就得改 Python」。

而 CLI 世界没有标准：有的用 `-p`，有的用子命令 `exec`，有的把正文塞进
NDJSON 的 result 字段，关权限弹窗的参数各不相同。所以这里不做「智能猜测」，
只做一个只读配置的执行通道 —— 用户在 `generic_providers.json` 里写清楚
「可执行文件 + 固定参数 + 提示词怎么投 + 输出是什么形态」，桥照单执行。

能力边界（说清楚，不假装）
--------------------------
拿得到：命令行拼装、提示词投递、正文抽取、JSON/NDJSON 容错解析。
拿不到：事件级步骤树（`summarize_steps` 对 generic 恒返回空）、
        per-provider 的认证文案（generic 走通用失败扫描，不会告诉你该跑
        哪条 login 命令）、静默判死（不在 `STREAM_PROVIDERS` 里，只受总超时约束）。

配置形态
--------
```json
{
  "version": 1,
  "providers": {
    "opencode": {
      "name": "OpenCode",
      "bin": "opencode",
      "args": ["run", "--print-logs", "false"],
      "prompt_via": "argv",
      "output": "text",
      "text_path": "",
      "cwd": "",
      "env": {}
    }
  }
}
```

`prompt_via`：`argv` 追加到参数末尾；`stdin` 写进标准输入。
`output`：`text` 整段就是正文；`json` 整体一个 JSON；`ndjson` 逐行 JSON。
`text_path`：`json`/`ndjson` 时从对象里取正文的点分路径（如 `result.text`），
留空则按 `_BODY_KEYS` 顺序自动找。
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

# 项目根（tools/ 的上一级）
ROOT = Path(__file__).resolve().parent.parent
PROVIDERS_PATH = ROOT / "generic_providers.json"

PROMPT_VIA = ("argv", "stdin")
OUTPUT_MODES = ("text", "json", "ndjson")

# 自动找正文时按这个顺序试：越靠前越可能是「给人看的那段话」。
_BODY_KEYS = ("text", "content", "result", "output", "response", "answer", "message")
# JSON 里可能再套一层容器，正文常藏在里面。
_NEST_KEYS = ("result", "data", "message", "output", "response", "payload")
# 一次输出的保护上限：CLI 偶尔会把整个日志打出来，别把内存吃满。
MAX_STDOUT = 4 * 1024 * 1024


def _read() -> dict:
    try:
        raw = PROVIDERS_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1, "providers": {}}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{PROVIDERS_PATH.name} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{PROVIDERS_PATH.name} 顶层必须是对象")
    data.setdefault("providers", {})
    if not isinstance(data["providers"], dict):
        raise ValueError(f"{PROVIDERS_PATH.name} 的 providers 必须是对象")
    return data


_SAVE_LOCK = __import__("threading").Lock()


def _save(data: dict) -> None:
    """原子替换：同目录临时文件 + os.replace，写一半断电也不会坏配置。"""
    import os
    import tempfile

    with _SAVE_LOCK:
        PROVIDERS_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=PROVIDERS_PATH.name + ".", suffix=".tmp",
                                        dir=str(PROVIDERS_PATH.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            os.replace(tmp_name, PROVIDERS_PATH)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def validate(gid: str, cfg: dict) -> dict:
    """校验并规范化一条配置；错在哪就直说，不做默认值掩盖。"""
    gid = str(gid or "").strip()
    if not gid:
        raise ValueError("provider id 不能为空")
    if not isinstance(cfg, dict):
        raise ValueError(f"{gid} 的配置必须是对象")

    bin_ = str(cfg.get("bin") or "").strip()
    if not bin_:
        raise ValueError(f"{gid} 缺 bin（要执行的可执行文件名或绝对路径）")
    if "\n" in bin_ or "\r" in bin_:
        raise ValueError(f"{gid} 的 bin 不能含换行")

    args = cfg.get("args") if cfg.get("args") is not None else []
    if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
        raise ValueError(f"{gid} 的 args 必须是字符串数组")

    prompt_via = str(cfg.get("prompt_via") or "argv").strip().lower()
    if prompt_via not in PROMPT_VIA:
        raise ValueError(f"{gid} 的 prompt_via 只能是 {' / '.join(PROMPT_VIA)}")

    output = str(cfg.get("output") or "text").strip().lower()
    if output not in OUTPUT_MODES:
        raise ValueError(f"{gid} 的 output 只能是 {' / '.join(OUTPUT_MODES)}")

    env = cfg.get("env") if cfg.get("env") is not None else {}
    if not isinstance(env, dict):
        raise ValueError(f"{gid} 的 env 必须是对象")
    env = {str(k): str(v) for k, v in env.items()}

    return {
        "id": gid,
        "name": str(cfg.get("name") or gid).strip() or gid,
        "bin": bin_,
        "args": [str(a) for a in args],
        "prompt_via": prompt_via,
        "output": output,
        "text_path": str(cfg.get("text_path") or "").strip(),
        "cwd": str(cfg.get("cwd") or "").strip(),
        "env": env,
        "notes": str(cfg.get("notes") or "").strip(),
    }


def load(gid: str) -> dict:
    """取一条配置。没注册过就报错，附上文件路径 —— 让人知道该去改哪个文件。"""
    gid = str(gid or "").strip()
    data = _read()
    cfg = (data.get("providers") or {}).get(gid)
    if cfg is None:
        known = ", ".join(sorted(data.get("providers") or {})) or "（空）"
        raise ValueError(f"generic_providers.json 里没有 {gid}。已注册：{known}。"
                         f"文件路径：{PROVIDERS_PATH}")
    return validate(gid, cfg)


def save(gid: str, cfg: dict) -> dict:
    data = _read()
    clean = validate(gid, cfg)
    data["providers"][clean["id"]] = {k: v for k, v in clean.items() if k != "id"}
    data["version"] = int(data.get("version") or 1)
    _save(data)
    return clean


def remove(gid: str) -> bool:
    data = _read()
    existed = data["providers"].pop(str(gid or "").strip(), None) is not None
    if existed:
        _save(data)
    return existed


def list_all() -> dict:
    """给控制台用：所有已注册配置 + 每个的可执行文件能否找到。"""
    data = _read()
    out = []
    for gid in sorted(data.get("providers") or {}):
        try:
            clean = validate(gid, data["providers"][gid])
        except ValueError as exc:
            out.append({"id": gid, "valid": False, "error": str(exc)})
            continue
        out.append({**clean, "valid": True, "resolved": resolve_bin(clean)})
    return {"providers": out, "path": str(PROVIDERS_PATH)}


def _catalog_mod():
    """懒加载 backend.catalog；拿不到就返回 None。

    为什么不能顶层 import：`backend/catalog.py` 会从路径动态加载本模块
    （见 catalog._generic），顶层反向 import 会绕成一个环。这里只在真正
    需要「非 PATH 目录 / 空壳 .cmd 校验」时试一次，失败就退回纯 which。
    """
    try:
        from backend import catalog as _cat
        return _cat
    except Exception:  # noqa: BLE001 - 独立运行/裁剪环境下拿不到目录就不强求
        return None


def _usable(path) -> bool:
    """候选文件是否真能执行：优先用 catalog.cli_usable（认空壳 .cmd）。"""
    p = Path(path)
    cat = _catalog_mod()
    if cat is not None:
        try:
            return bool(cat.cli_usable(p))
        except Exception:  # noqa: BLE001 - 目录侧出错不该让命令拼装失败
            pass
    try:
        return p.is_file()
    except OSError:
        return False


def _fallback_bin(bin_: str, cfg: dict) -> str:
    """PATH 上找不到时，去包管理器目录与目录项自己的安装习惯里再找一遍。

    只做 is_file / 空壳判定，不执行任何东西。刚装完还没刷新 PATH
    （资源管理器未重启）是这一步存在的主要理由。
    """
    cat = _catalog_mod()
    if cat is None:
        return ""
    gid = str(cfg.get("id") or "").strip()
    if gid:
        entry = next((e for e in cat.catalog() if str(e.get("id")) == gid), None)
        if entry and bin_.lower() in [n.lower() for n in cat._cli_names(entry)]:
            try:
                hit = cat._find_cli(entry)
            except Exception:  # noqa: BLE001
                hit = ""
            if hit:
                return hit
    dirs = list(cat._package_manager_dirs())
    npm_dir = cat._npm_bin_dir()
    if npm_dir is not None:
        dirs.insert(0, npm_dir)
    for d in dirs:
        for suffix in cat._EXE_SUFFIXES:
            cand = Path(d) / f"{bin_}{suffix}"
            if _usable(cand):
                return str(cand)
    return ""


def resolve_bin(cfg: dict) -> str:
    """把 bin 解析成可执行路径。含路径分隔符就按路径认，否则查 PATH。

    与网页端/启动器同一口径：PATH 上命中空壳 .cmd 时继续往下找，找不到再
    退到包管理器目录 —— 否则「卸载残留的空壳」会被当成可用，直到派单才报错。
    """
    bin_ = str(cfg.get("bin") or "")
    if not bin_:
        return ""
    if os.sep in bin_ or (os.altsep and os.altsep in bin_):
        return bin_ if _usable(bin_) else ""
    found = shutil.which(bin_) or ""
    if found and not _broken_shim(found):
        return found
    return _fallback_bin(bin_, cfg)


def _broken_shim(found: str) -> bool:
    """which 命中的 .cmd/.bat 是否只是空壳。

    只对真实存在的 .cmd/.bat 判定：非 shim 的 which 结果（以及测试里 mock 出来
    的假路径）一律当成可用，避免把「能找到」变成「必须能 stat」。
    """
    if not found.lower().endswith((".cmd", ".bat")):
        return False
    try:
        if not Path(found).is_file():
            return False
    except OSError:
        return False
    return not _usable(found)


def argv_for(cfg: dict, prompt: str) -> tuple[list[str], str | None]:
    """返回 (argv, stdin 文本)。stdin 为 None 表示提示词走参数。

    `bin` 原样放第一个 —— 它可能是绝对路径、PATH 里的名字、或 .cmd shim。
    上层若需要绕开 cmd.exe 二次解析，自己套 `shim_entry_argv`（桥已有）。
    """
    argv = [str(cfg["bin"]), *cfg.get("args", [])]
    if cfg.get("prompt_via") == "stdin":
        return argv, prompt
    return [*argv, prompt], None


def _dig(obj: dict, path: str):
    """按 `a.b.c` 取值；任一层缺失返回 None。"""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _body_from_obj(obj: dict, text_path: str = "") -> str:
    """从一个 JSON 对象里挑出「给人看的正文」。挑不到返回空串。"""
    if text_path:
        got = _dig(obj, text_path)
        return _text(got)
    for key in _BODY_KEYS:
        got = _text(obj.get(key))
        if got:
            return got
    for key in _NEST_KEYS:
        inner = obj.get(key)
        if isinstance(inner, dict):
            got = _body_from_obj(inner)
            if got:
                return got
    return ""


def _text(value) -> str:
    """把任意值压成文本：字符串原样，列表拼起来，其它类型不硬转。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_text(v) for v in value]
        return "\n".join(p for p in parts if p).strip()
    return ""


def extract_body(cfg: dict, stdout: str) -> tuple[str, dict]:
    """把原始 stdout 变成 (正文, 附加信息)。

    容错优先：解析不出来就退回原始文本，**绝不交空正文** —— 空正文会被平台
    当成「Agent 没干活」，但真实情况往往只是 CLI 输出格式与配置不符，
    原文至少让人能看出发生了什么。
    """
    raw = (stdout or "")[:MAX_STDOUT]
    mode = cfg.get("output") or "text"
    text_path = cfg.get("text_path") or ""

    if mode == "text":
        return raw.strip(), {}

    if mode == "json":
        try:
            obj = json.loads(raw)
        except ValueError:
            return raw.strip(), {"generic_fallback": "输出的不是合法 JSON，已按原文回传"}
        if not isinstance(obj, dict):
            return raw.strip(), {"generic_fallback": "JSON 顶层不是对象，已按原文回传"}
        body = _body_from_obj(obj, text_path)
        if body:
            return body, {"generic_json": True}
        # JSON 是合法的，但结构里找不到"给人看的那段话"：仍把原文交出去，
        # 并标明原因 —— 否则平台会看到一条「Agent 什么都没说」的成功任务。
        return raw.strip(), {"generic_json": True,
                             "generic_fallback": "JSON 合法但没找到正文字段"
                                                 "（设 text_path 或检查 CLI 输出结构），已按原文回传"}

    # ndjson：逐行解析，忽略非 JSON 行（CLI 常把日志混在 stdout 里）
    body, events = "", 0
    last_hit = None
    for line in raw.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        events += 1
        got = _body_from_obj(obj, text_path)
        if got:
            body, last_hit = got, obj
    extra: dict = {"generic_ndjson_events": events}
    if body:
        # 只把会话 id / 错误标志这类轻量字段带出去，不搬运整个事件对象
        for key in ("session_id", "thread_id", "conversation_id", "id"):
            value = (last_hit or {}).get(key)
            if isinstance(value, (str, int)) and str(value):
                extra["session_id"] = str(value)
                break
        for key in ("error", "is_error"):
            value = (last_hit or {}).get(key)
            if value:
                extra["is_error"] = True
                break
        return body, extra
    if events:
        return raw.strip(), {**extra, "generic_fallback": f"解析了 {events} 条事件但没找到正文，已按原文回传"}
    return raw.strip(), {"generic_fallback": "没有可解析的事件行，已按原文回传"}
