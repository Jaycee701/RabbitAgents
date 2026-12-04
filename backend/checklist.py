"""攻击面参考视图：把技能包里的漏洞目录变成规划时的一张地图。

定位（2026-11-13 与用户对齐）
------------------------------
用户要「很全面」，但不要「按 66 项打勾的模板」。所以这里只做一件事：
把 `skills/jiejieskill/references/vuln-catalog.md` 的**类别 + 条目名**抽出来，
在规划提示词里给主 Agent 看一遍，让它知道这类目标通常要覆盖哪些面。

**它不是打勾表**：
- 是否适用由主 Agent 按目标技术栈 / 业务形态判断；
- 清单外的攻击面同样要覆盖，所以规范要求它在 coverage 里单列「清单外」；
- 平台不按这张表校验任务是否齐全 —— 只要求它逐类交代「测 / 不测 + 原因」。

解析失败时静默返回空（不阻断规划），改 md 后按 mtime 自动重载。
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CATALOG = ROOT.parent / "skills" / "jiejieskill" / "references" / "vuln-catalog.md"

_lock = threading.Lock()
_cache: list[dict] | None = None
_cache_mtime: float = -1.0

_CAT_RE = re.compile(r"^##\s+(\d+)\.\s*(.+?)（(\d+)\s*项）")
_ITEM_RE = re.compile(r"^\|\s*\d+\.\d+\s*\|\s*([^|]+?)\s*\|")


def load() -> list[dict]:
    """解析漏洞目录：返回 [{no, title, declared, items:[名称]}]。"""
    global _cache, _cache_mtime
    try:
        mtime = CATALOG.stat().st_mtime
    except OSError:
        return []
    with _lock:
        if _cache is not None and mtime == _cache_mtime:
            return _cache
        cats: list[dict] = []
        cur: dict | None = None
        try:
            for line in CATALOG.read_text(encoding="utf-8").splitlines():
                m = _CAT_RE.match(line)
                if m:
                    cur = {
                        "no": int(m.group(1)),
                        "title": m.group(2).strip(),
                        "declared": int(m.group(3)),
                        "items": [],
                    }
                    cats.append(cur)
                    continue
                if cur is None:
                    continue
                im = _ITEM_RE.match(line)
                if im:
                    name = re.sub(r"\s+", "", im.group(1))[:40]
                    if name:
                        cur["items"].append(name)
        except OSError:
            return []
        _cache, _cache_mtime = cats, mtime
        return cats


def block(max_items: int = 8) -> str:
    """生成注入 build_prompt 的「攻击面参考视图」段落。"""
    cats = load()
    total = sum(len(c["items"]) for c in cats)
    if not cats or total < 10:
        return ""
    lines = [
        "",
        f"【攻击面参考视图 · 来自技能包漏洞目录（{len(cats)} 类 {total} 项，是下限不是上限）】",
        "这张清单是给你「别漏面」用的地图，**不是打勾表**：是否适用由你按目标的技术栈、",
        "业务形态与授权范围判断；因目标特性产生的清单外攻击面，同样要覆盖。",
    ]
    for c in cats:
        # 只列每类前 8 个代表项 + 总数：66 项全列要 2000 字，
        # 而模型需要的只是「这类有哪些面」，不是逐项对照表。
        shown = c["items"][:max_items]
        more = f" 等 {len(c['items'])} 项" if len(c["items"]) > max_items else ""
        lines.append(f"  {c['no']} {c['title']}：{' / '.join(shown)}{more}")
    lines += [
        "",
        "写 coverage 时请按上面各类逐条交代：本目标适用哪些（映射到 step_key）、跳了哪些、",
        "为什么跳；并单列「清单外的攻击面」。只挑其中几条测、对其余只字不提，视为规划缺陷。",
    ]
    return "\n".join(lines)
