"""技能包（playbook）加载器：SKILL.md 风格 frontmatter + 正文，按任务能力注入。
- frontmatter 描述 name / description / capabilities（逗号分隔的能力名）；
- 正文是方法论指南，派发时由 engine._context 注入任务上下文；
- 内置包随仓库分发（skills/*.md），用户可往 skills/custom/ 里放自己的，
  同名时 custom 覆盖 builtin —— 用户的方法论优先。

两种组织形态（2026-11-09 起）
============================
1. **单文件技能**：`skills/<name>.md`，正文即方法论（recon / web-vuln / code-audit …）。
2. **技能包**：`skills/<pack>/SKILL.md` + `references/` + `scripts/`。
   SKILL.md 是流程控制器，`references/*.md` 是**按需加载**的命令速查 ——
   全部塞进提示词会撑爆上下文（jiejieskill 的 references 有 16 个文件、18 万字符）。
   所以注入的是 SKILL.md 正文 + 一份「参考文件索引」（路径 + 标题），
   Agent 需要哪个方向再去读对应文件。

为什么不把 references 也当技能注册：它们没有 frontmatter、没有 capabilities，
注册进来只会在 `/api/skills` 里刷出一堆永远注入不到的条目。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import config

SKILLS_DIR = config.ROOT / "skills"
CUSTOM_SUBDIR = "custom"
# 技能包内这些子目录是「按需加载的素材」，不是技能入口
ASSET_DIRS = {"references", "reference", "scripts", "assets", "templates", "wordlists"}
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)


def _discover() -> list[Path]:
    """找出真正的技能入口文件（不含 references/scripts 里的素材）。"""
    found: list[Path] = []
    for path in sorted(SKILLS_DIR.rglob("*.md")):
        parts = path.relative_to(SKILLS_DIR).parts
        if len(parts) == 1:
            found.append(path)          # skills/<name>.md
            continue
        if parts[0] == CUSTOM_SUBDIR and len(parts) == 2:
            found.append(path)          # skills/custom/<name>.md
            continue
        # 技能包：只认 <pack>/SKILL.md，其它（references/…）一律不当技能
        if len(parts) == 2 and path.name.lower() == "skill.md":
            found.append(path)
    return found


def _rel(path: Path) -> str:
    """仓库相对路径（posix 风格）：写进提示词给 Agent 直接打开用。"""
    try:
        return path.relative_to(config.ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _first_heading(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[:40]:
            line = line.strip()
            if line.startswith("#"):
                return line.lstrip("#").strip() or path.stem
    except OSError:
        pass
    return path.stem


def _pack_index(entry: Path) -> str:
    """技能包的参考文件索引（不加载正文，只给路径与标题）。"""
    root = entry.parent
    refs = sorted((root / "references").glob("*.md")) if (root / "references").is_dir() else []
    scripts = sorted((root / "scripts").glob("*.py")) if (root / "scripts").is_dir() else []
    if not refs and not scripts:
        return ""
    lines = [
        "",
        "---",
        "",
        "## 参考文件（按需读取，不要一次性全读）",
        "",
        f"本技能包在 `{_rel(root)}`。先按当前任务的方向挑 1–2 个文件，用文件读取工具打开；"
        "命令速查、payload、清单都在里面。SKILL.md 正文里写的 `references/xxx.md`、"
        f"`scripts/xxx.py` 都是相对 `{_rel(root)}/` 的路径。",
        "若正文提到本仓库没有内置的其它技能（如 `app-pentest` / `secknowledge`），"
        "按其描述的通用流程执行，或在产出里说明「缺该专项技能、需要补充」，不要假装用过。",
        "",
    ]
    for path in refs:
        lines.append(f"- `{_rel(path)}` —— {_first_heading(path)}")
    if scripts:
        lines += ["", "自带脚本（零依赖 Python，可直接执行；先看 `--help`）："]
        for path in scripts:
            lines.append(f"- `python {_rel(path)} --help`")
    return "\n".join(lines)


def _parse(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not raw.strip():
        return None
    meta: dict[str, str] = {}
    body = raw
    match = _FRONT.match(raw)
    if match:
        for line in match.group(1).splitlines():
            line = line.replace("\\---", "---")
            if ":" in line:
                key, _, value = line.partition(":")
                meta[key.strip().lower()] = value.strip().strip('"').strip("'")
        body = raw[match.end():]
    body = body.strip()
    is_pack = path.name.lower() == "skill.md" and path.parent != SKILLS_DIR
    index_body = ""
    if is_pack:
        # 流程控制器 + 参考文件索引（正文不展开 references）
        index_body = _pack_index(path)
        body = (body + "\n" + index_body).strip()
    caps = re.split(r"[,，;；]", str(meta.get("capabilities") or ""))
    if path.parent.name == CUSTOM_SUBDIR:
        source = "custom"
    elif is_pack:
        source = "pack"
    else:
        source = "builtin"
    return {
        "name": str(meta.get("name") or path.stem),
        "description": str(meta.get("description") or ""),
        "capabilities": [c.strip().lower() for c in caps if c.strip()],
        "body": body,
        # 省 token 模式：只给「一句摘要 + 参考文件索引」，让 Agent 自己去读需要的文件。
        # 2 万字的 SKILL.md 每次派单都发一遍是最大的一笔输入成本。
        "index_body": (
            f"## 技能包：{meta.get('name') or path.stem}\n\n"
            f"{str(meta.get('description') or '').strip()}\n\n"
            "任务开始前先读 `SKILL.md` 本体（路径见下），再按方向挑 1–2 个 references 文件。\n"
            f"\n- `{_rel(path)}` —— 技能主文档（流程纪律 / 阶段 / 检查项）\n"
            + index_body
        ).strip() if is_pack else body,
        "source": source,
        "file": path.name if not is_pack else f"{path.parent.name}/SKILL.md",
    }


def list_skills() -> list[dict]:
    """列出全部技能包；custom 覆盖同名 builtin（用户方法论优先）。"""
    builtin: dict[str, dict] = {}
    custom: dict[str, dict] = {}
    for path in _discover():
        parsed = _parse(path)
        if not parsed:
            continue
        (custom if parsed["source"] == "custom" else builtin)[parsed["name"]] = parsed
    merged = dict(builtin)
    merged.update(custom)
    return sorted(merged.values(), key=lambda s: s["name"])


def for_capability(capability: str, mode: str = "full") -> str:
    """按任务能力取技能正文；同一能力命中多个 playbook 时**全部拼接**。

    早先只返回第一个匹配（按 name 字母序），于是后加入的技能虽然在
    `list_skills()` / `/api/skills` 里可见，却永远注入不到任务上下文 ——
    jiejieskill 纳入后就是这个状态：四个桥执行 `agent_task` 任务时
    只拿到通用守则，拿不到 PTES 全流程方法论。

    改成按 name 顺序拼接全部命中项：
    - 只有一个匹配时**不加任何分隔符**，返回值与旧版逐字节一致；
    - 多个匹配时用 Markdown 注释标出每段来源再拼接，便于外部 Agent
      区分「通用守则」与「专项方法论」，也便于事后追溯；
    - custom 覆盖 builtin 的机制不变（合并已在 list_skills 完成）。

    `mode="index"` 是省 token 模式：技能包只注入「摘要 + 参考文件索引」，
    正文让 Agent 自己去读（见 settings `skills.inject.mode`）。
    """
    cap = str(capability or "").strip().lower()
    if not cap:
        return ""
    use_index = str(mode or "full").strip().lower() in ("index", "index_only", "lite", "slim")
    matched = []
    for skill in list_skills():
        if cap not in skill["capabilities"]:
            continue
        text = skill.get("index_body") if use_index else skill["body"]
        if text:
            matched.append((skill, text))
    if not matched:
        return ""
    if len(matched) == 1:
        return matched[0][1]
    parts = [f"<!-- playbook: {s['name']} -->\n\n{t}" for s, t in matched]
    return "\n\n---\n\n".join(parts)
