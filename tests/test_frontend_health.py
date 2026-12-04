"""前端健康检查：函数重名、动作注册、CSS 变量完整性。

这些是"测试全绿但一用就坏"的高发区：
- 多文件共享全局作用域 → 同名函数被静默覆盖（今天删模板的 bug 就是这么来的）
- actAttr 写错名字 → 点了没反应，只在 console 留 warn
- var(--x) 拼错变量名 → 颜色静默失效，肉眼才发现

这里用静态扫描守住这三条，比断言"某个字符串存在"可靠得多。
"""
from __future__ import annotations

import glob
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def _js_files() -> list[Path]:
    return sorted(Path(p) for p in glob.glob(str(FRONTEND / "*.js")) if not p.endswith(".bak"))


class TestNoFunctionOverride(unittest.TestCase):
    def test_no_duplicate_top_level_functions(self):
        """顶层同名函数会被后加载的静默覆盖，必须零重复。"""
        defs: dict[str, list[str]] = {}
        for f in _js_files():
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                m = re.match(r"^(?:async\s+)?function\s+(\w+)\s*\(", line)
                if m:
                    defs.setdefault(m.group(1), []).append(f"{f.name}:{i}")
        dup = {k: v for k, v in defs.items() if len(v) > 1}
        self.assertEqual(dup, {}, f"重复定义：{dup}")


class TestNoDuplicateTopLevelDeclarations(unittest.TestCase):
    def test_no_duplicate_const_let_declarations(self):
        """同文件顶层 const/let 重名 → SyntaxError，整个文件加载失败（比函数覆盖更响，
        但同样是一行代码毁掉一个视图）。跨文件共享状态已收敛进 STATE（2026-12-02 优化）。
        """
        for f in _js_files():
            seen: dict[str, int] = {}
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                m = re.match(r"^(?:const|let|var)\s+(\w+)\s*[=;]", line)
                if m:
                    seen.setdefault(m.group(1), []).append(i)
            dup = {k: v for k, v in seen.items() if len(v) > 1}
            self.assertEqual(
                dup, {}, f"{f.name} 顶层重复声明（会 SyntaxError）：{dup}"
            )


class TestActionsRegistered(unittest.TestCase):
    def setUp(self):
        core = (FRONTEND / "app-core.js").read_text(encoding="utf-8")
        m = re.search(r"function buildActions\(\) \{\s*ACTIONS = \{(.*?)\n  \};", core, re.S)
        self.assertIsNotNone(m, "找不到 ACTIONS 表")
        keys: set[str] = set()
        for line in m.group(1).splitlines():
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            for item in line.rstrip(",").split(","):
                item = item.strip()
                if item:
                    keys.add(item.split(":", 1)[0].strip() if ":" in item else item)
        self.keys = keys

    def test_all_referenced_actions_exist(self):
        """每个动作都要能找到定义，否则 buildActions 直接抛错、全站按钮失灵。"""
        available: set[str] = set()
        for f in _js_files():
            src = f.read_text(encoding="utf-8")
            available |= set(re.findall(r"^(?:async\s+)?function\s+(\w+)", src, re.M))
            available |= set(re.findall(r"^(?:const|let|var)\s+(\w+)\s*=", src, re.M))
            available |= set(re.findall(r"^window\.(\w+)\s*=", src, re.M))
        missing = sorted(self.keys - available)
        self.assertEqual(missing, [], f"动作引用了不存在的函数：{missing}")

    def test_no_action_used_but_unregistered(self):
        """actAttr 用的名字必须已注册，否则点按钮只在控制台留 warn。

        toggleExpand 例外：ui-kit.js 用专用事件委托处理并阻止冒泡，不走表。
        """
        used: set[str] = set()
        for f in _js_files():
            src = f.read_text(encoding="utf-8")
            used |= set(re.findall(r'actAttr\(\s*"(\w+)"', src))
            used |= set(re.findall(r'data-act="(\w+)"', src))
        exempt = {"toggleExpand"}
        missing = sorted(used - self.keys - exempt)
        self.assertEqual(missing, [], f"用了但没注册的动作：{missing}")


class TestCssVariablesDefined(unittest.TestCase):
    def test_no_undefined_var_without_fallback(self):
        """var(--x) 没定义也没 fallback → 样式静默失效（今天修过 --text-secondary）。

        带 fallback 的 var(--x, default) 是合法的动态变量用法，不在此列。
        """
        css = (FRONTEND / "style.css").read_text(encoding="utf-8")
        defined = set(re.findall(r"(--[\w-]+)\s*:", css))
        used = set()
        for m in re.finditer(r"var\(\s*(--[\w-]+)\s*([,)])", css):
            name, terminator = m.group(1), m.group(2)
            if terminator == ")":     # 没有 fallback
                used.add(name)
        missing = sorted(used - defined)
        self.assertEqual(missing, [], f"未定义且无 fallback 的 CSS 变量：{missing}")


if __name__ == "__main__":
    unittest.main()
