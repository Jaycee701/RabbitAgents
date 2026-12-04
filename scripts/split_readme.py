"""一次性脚本：把 README.md 按 ## 章节拆进 docs/，README 留索引（2026-12-03）。"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS = ROOT / "docs"
DOCS.mkdir(exist_ok=True)

text = README.read_text(encoding="utf-8")
lines = text.splitlines(keepends=True)

# 修掉重复的章节号（5.2.2 出现两次：Agent 自由模式 / 零限制）
fixed = []
for ln in lines:
    if ln.startswith("### 5.2.2 零限制"):
        ln = ln.replace("### 5.2.2 零限制", "### 5.2.3 零限制")
    fixed.append(ln)
lines = fixed

# 找所有 ^## 章节边界
starts = [i for i, ln in enumerate(lines) if ln.startswith("## ")]
# 文件头（H1 + 引言，到第一个 ## 前）
head = lines[: starts[0]]
sections = []
for k, s in enumerate(starts):
    e = starts[k + 1] if k + 1 < len(starts) else len(lines)
    body = "".join(lines[s:e])
    title = lines[s].strip().lstrip("# ").strip()
    sections.append((title, body))

# 章节 → docs 文件映射（按章号前缀）
def dest(title: str) -> str:
    m = re.match(r"(\d+)\.", title)
    n = int(m.group(1)) if m else 0
    return {
        1: "quick-start.md", 2: "architecture.md", 3: "architecture.md",
        4: "scheduling.md", 5: "security.md", 6: "integrations.md",
        7: "api.md", 8: "layout.md", 9: "testing.md", 10: "limits.md",
    }.get(n, "misc.md")

buckets: dict[str, list[str]] = {}
order: list[str] = []
for title, body in sections:
    f = dest(title)
    if f not in buckets:
        buckets[f] = []
        order.append(f)
    buckets[f].append(body)

for f in order:
    (DOCS / f).write_text("".join(buckets[f]), encoding="utf-8")

NAV = """## 文档导航

整份文档按主题拆在 [`docs/`](docs/)（2026-12-03 拆分，README 只做索引导航）：

| 主题 | 文件 | 内容 |
|---|---|---|
| 快速开始 | [docs/quick-start.md](docs/quick-start.md) | 安装、启动、首次运行的 Agent 池问题 |
| 架构 | [docs/architecture.md](docs/architecture.md) | 界面四区、Rabbit Master 八模块、分发机制、lane 协同、规划模式、编排、技能包、ROE |
| 调度 | [docs/scheduling.md](docs/scheduling.md) | 调度与状态机、并发与原子抢占 |
| 安全 | [docs/security.md](docs/security.md) | 安全模型、加固修复、取消人为限制、评审修复与优化、自由模式、成本 |
| 接入 | [docs/integrations.md](docs/integrations.md) | native / 推送型 / 拉取型 / MCP / 桥 / 通用 CLI / 定时重扫 / 容器 |
| API | [docs/api.md](docs/api.md) | HTTP API 一览 |
| 目录 | [docs/layout.md](docs/layout.md) | 项目目录结构 |
| 测试 | [docs/testing.md](docs/testing.md) | 测试套件与运行方式 |
| 能力边界 | [docs/limits.md](docs/limits.md) | 明确没做的（别当成已完工产品） |
"""

README.write_text(
    "".join(head).rstrip() + "\n\n" + NAV + "\n<!-- 章节正文已移至 docs/，本文件只做导航 -->\n",
    encoding="utf-8",
)
print(f"split: {len(sections)} sections -> {len(order)} docs files")
for f in order:
    print(" -", f, f"({len(buckets[f])} sections)")
