"""交付物读回：把 Agent 写在磁盘上的文件当成任务产出的一部分。

为什么需要
==========
外部 CLI Agent 很自然的交付方式是「把报告写到 workspace/<目标>/reports/xxx.md，
然后回一句路径」。
平台以前只认 `output` 正文 —— 于是这种交付被判「只返回了落盘路径」，
任务失败、自动重发、再失败。真实一轮渗透里就有任务这样被反复打回。

现在两条路都收：
- 桥侧（`tools/bridge_agent.py`）：CLI 跑完立刻读回它写在工作目录里的文件；
- 平台侧（`engine._settle`）：对 http 型 Agent / 老桥兜底读一次。

安全边界
--------
只读**仓库目录内**、后缀在白名单里的普通文件，单文件与总量都有上限，
绝不跟随仓库外的路径（防止 Agent 诱导平台读任意文件）。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import config

ALLOWED_SUFFIXES = {".md", ".txt", ".json", ".csv", ".html", ".htm", ".log",
                    ".xml", ".yaml", ".yml", ".sql", ".ndjson"}
_MAX_FILES = 3
_MAX_BYTES = 400_000
# 只认「像文件路径」的片段：带目录分隔符 + 常见后缀。
# 不认 http:// 开头的 URL（会被 urlparse 拦掉），也不认单个裸文件名（容易误伤）。
_PATH_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:[\\/]|\.{0,2}[\\/])?(?:[\w.\-]+[\\/])+[\w.\-]+\.(?:md|txt|json|csv|html?|log|xml|yaml|yml|sql|ndjson))",
    re.IGNORECASE,
)


def candidate_paths(text: str) -> list[str]:
    """从正文里提取候选文件路径（去重、保序）。"""
    seen: set[str] = set()
    out: list[str] = []
    # 先剥除 URL，避免 https://example.com/reports/test.json 里的路径段被误匹配
    scrubbed = re.sub(r"https?://\S+", " ", str(text or ""), flags=re.IGNORECASE)
    for match in _PATH_RE.finditer(scrubbed):
        raw = match.group("path").strip().strip("`'\"")
        if "://" in raw or raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
    return out


def ingest(text: str, root: Path | str | None = None,
           max_files: int = _MAX_FILES, max_bytes: int = _MAX_BYTES) -> tuple[str, list[dict]]:
    """把正文里提到的文件内容读回来，返回 (新正文, 读到的文件列表)。

    没有可读文件时原样返回，不改变输出。
    """
    body = str(text or "")
    base = Path(root or config.ROOT).resolve()
    parts: list[str] = []
    used: list[dict] = []
    total = 0
    for raw in candidate_paths(body):
        if len(used) >= max_files or total >= max_bytes:
            break
        path = Path(raw)
        if not path.is_absolute():
            path = base / path
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        # 必须落在根目录内：不许 ../ 跳出去，也不许读系统文件
        if resolved != base and base not in resolved.parents:
            continue
        if resolved.suffix.lower() not in ALLOWED_SUFFIXES or not resolved.is_file():
            continue
        try:
            room = max_bytes - total
            with resolved.open("rb") as fh:
                raw_bytes = fh.read(room * 4 + 4096)
            data = raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            continue
        if not data.strip():
            continue
        if len(data) > room:
            data = data[:room] + "\n…（文件过长，已截断）"
        total += len(data)
        rel = resolved.relative_to(base).as_posix()
        parts.append(f"\n\n### 交付物：`{rel}`\n\n{data}")
        used.append({"path": rel, "chars": len(data)})
    if not used:
        return body, []
    return body + "".join(parts), used


def looks_like_pointer(text: str) -> bool:
    """正文是不是「基本只有文件路径」（用来决定要不要兜底读文件）。"""
    body = str(text or "").strip()
    if not body:
        return False
    paths = candidate_paths(body)
    if not paths:
        return False
    # 去掉路径本身后剩下多少内容：很少 → 说明它只是指了个文件
    stripped = body
    for p in paths:
        stripped = stripped.replace(p, "")
    return len(stripped.strip()) < 400
