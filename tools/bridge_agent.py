#!/usr/bin/env python3
"""外部 Agent 桥：把 dsh（DeepSeek Harness）/ WorkBuddy CLI 接成拉取型 Worker。

为什么是「拉取」而不是「推送」
------------------------------
两个外部 Agent 都是**单进程命令行**工具，没有常驻 HTTP 服务可供回调：
    dsh --profile headless "<task>"          # 答一个任务，打印结果，退出
    codebuddy -p "<task>" --output-format json
所以平台侧不可能主动 POST 任务给它们，只能由本桥作为 Worker 去 claim，
执行完再 report。这样也天然绕开了 NAT/防火墙问题，且复用平台既有的
「claim 前必过 security.evaluate」这条安全约束 —— 换入口不等于开后门。

dsh 通道的两个运行时
-------------------
机器上可能同时存在两份 dsh，行为和能力并不一样：

    桌面安装（推荐）  D:\\dsh\\DeepSeek Harness.exe + resources/app.asar/...dsh-desktop-host/lib/cli.js
                     0.2.1+；headless 支持 --json 事件流；不读 GUI 登录态，要 DEEPSEEK_API_KEY；
                     用 Electron 当 Node 跑（ELECTRON_RUN_AS_NODE=1），不必经过 .cmd。
    PATH 里的 dsh     npm 全局安装（本机是 0.1.0-rc.6）；Windows 上是 .cmd，必须 cmd /c；
                     老版本 headless 没有 --json，只能拿 stdout 纯文本。

所以这里按运行时自动选（--dsh-mode auto，默认）：
    桌面装好 且 环境里有 DEEPSEEK_API_KEY  → 桌面 + --json（推荐）
    否则                                  → PATH 上的 dsh + 纯文本
理由：桌面 headless 不读 GUI 登录态，没 key 硬用它只会把本来能跑的老 CLI 挤掉。
`--dsh-mode desktop|path` 可强制，`--dsh-json on|off` 单独控制事件流。

提示词怎么投递也跟着运行时走，因为两代的 CLI 约定不同：
    桌面 0.2.x  headless 支持「省略位置参数就从 stdin 读」→ 提示词走 stdin，命令行只剩开关；
    PATH 0.1.x  只认位置参数，没有 stdin 支持 → 提示词只能进 argv（这是老 CLI 的硬约束，
                也是优先用桌面运行时的理由之一：Windows 命令行 32K 上限 + cmd /c 二次解析引号）。

用法
----
    python tools/bridge_agent.py --provider echo --once        # 自检，不调外部 CLI
    python tools/bridge_agent.py --provider dsh                # 常驻
    python tools/bridge_agent.py --provider codebuddy --max-tasks 3
    python tools/bridge_agent.py --provider dsh --dry-run      # 只打印将要执行的命令
    python tools/bridge_agent.py --provider dsh --dsh-mode path --dsh-json on   # 强制某个组合

设计取舍
--------
- **默认最小权限**：codebuddy 默认 `--tools ""`（纯对话，不给文件/命令工具）；
  要放开得显式 `--cb-tools "default"`。因为外部 Agent 的工具调用**不经过**
  RabbitAgents 的 policy/审批层，平台管不到它用手还是用刀。
- **桥不再声明能力标签**：2026-11-12 起平台不给 Agent 打 capabilities / skills /
  affinity 标签，也不按标签派单。桥只上报自然语言能力自述（strengths）、
  accept 权限边界与并发数；任务归谁由主 Agent 整体分析任务、研判各 Agent
  能力后分配决定。要定向就只启动一个桥，或用主 Agent 会话引导分工。
- **输出截断**：CLI 可能吐几 MB，任务表是全量存的，这里按 --max-output 截断。
- **执行期心跳**：CLI 一跑就是几分钟，而平台 60s 没有心跳就把 Worker 标离线。
  所以任务在飞的时候由后台线程续心跳，界面才不会显示「离线」。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

# Windows 控制台默认 GBK：中文没问题，但 `·` `✓` 这类符号会抛
# UnicodeEncodeError。桥是长期驻留进程，一次 print 崩溃就等于终端掉线，
# 而且崩溃点可能落在「任务已领取、结果还没上报」之间 —— 所以统一 UTF-8 + replace。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

try:  # 作为包导入（tests: from tools import bridge_agent）
    from . import generic_provider
except ImportError:  # 作为脚本运行（python tools/bridge_agent.py）
    import generic_provider  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
# 桥状态目录是运行期数据，默认落到 data/（已被 .gitignore 忽略）。
# 2026-12-03 之前放 tools/.bridge 且被版本库追踪，桥一注册就改 git 状态；
# 测试仍可用 RABBIT_BRIDGE_STATE_DIR 指到临时目录。
STATE_DIR = Path(
    os.environ.get("RABBIT_BRIDGE_STATE_DIR") or (ROOT / "data" / "bridge-state")
).resolve()


def _load_project_dotenv(path: Path | None = None) -> None:
    """加载项目 .env 到环境（不覆盖已有环境变量）。

    Agent 池「API 配置」写的就是这个文件；桥是独立进程，backend.config
    的 loader 管不到它，所以桥自己在启动早期读一次。显式环境变量优先级更高，
    方便临时换 key/端点而不动本地文件。
    """
    target = path or (ROOT / ".env")
    if not target.is_file():
        return
    try:
        for raw in target.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$", raw)
            if not m:
                continue
            key, value = m.group(1), m.group(2).strip().strip('"').strip("'")
            if key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_project_dotenv()
DEFAULT_BASE = os.environ.get("RABBIT_BASE_URL", "http://127.0.0.1:8000")
# 任务侧的 capability 只是 DB 兼容列（风险层/报告层仍读它），不再是分类标签，
# 也不参与分发。统一写通用占位值，避免平台制造出新的能力类别。
TASK_CAPABILITY_PLACEHOLDER = "agent_task"

# codebuddy 的 CLI 入口：桌面版安装目录里那份，和桌面进程共享同一套产品配置
CB_BIN_CANDIDATES = [
    Path(r"E:\软件\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
    Path(r"C:\Program Files\WorkBuddy\resources\app.asar.unpacked\cli\bin\codebuddy"),
]

# dsh 桌面运行时：安装根目录下的 Electron 可执行 + asar 里的 CLI 入口
DSH_CLI_JS_REL = Path("resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js")
DSH_EXE_CANDIDATES = [
    # UI 里配的本地路径优先（打包到别的机器后安装位置通常不同）
    *([Path(p)] if (p := os.environ.get("RABBIT_CLI_DSH") or "").strip() else []),
    Path(os.environ.get("DSH_ELECTRON") or r"D:\dsh\DeepSeek Harness.exe"),
    Path(r"C:\Program Files\DeepSeek Harness\DeepSeek Harness.exe"),
    Path(os.environ.get("LOCALAPPDATA") or ".") / "Programs" / "DeepSeek Harness" / "DeepSeek Harness.exe",
]


# ---------------- HTTP ----------------
# 本地平台请求必须绕过系统代理。
# 实测坑三：WorkBuddy 桌面把 HTTP_PROXY=http://127.0.0.1:13198 写进了环境变量，
# 而 urllib.request.urlopen 默认读环境里的 proxy，会把「访问 127.0.0.1:8000」
# 也塞进代理 —— 代理进程不在时返回
#   HTTP 502: upstream connect failed: 由于目标计算机积极拒绝，无法连接
# 看起来像「后端没起来」，实际后端好好的。清代理只对子进程有效（clean_env），
# 桥自己发出去的请求同样中招，所以这里显式装一个空 ProxyHandler。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(base: str, path: str, body: dict | None = None, timeout: int = 30,
        method: str = "") -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    verb = method or ("POST" if data else "GET")
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=verb)
    if data:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"error": f"HTTP {exc.code}: {raw[:200]}"}
        if isinstance(payload, dict):
            # 带上状态码：上层靠它区分「队列空了」和「Worker 已被平台删掉」
            # —— 以前的 404 表现和空队列一模一样，桥会永久静默空转。
            payload.setdefault("_status", exc.code)
        return payload
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "_network_error": True}


# ---------------- 任务 → 提示词 ----------------
# 前缀缓存友好顺序（Prefix Caching）：
# 1. 全局静态前缀（角色说明 + 固定执行纪律 + findings 交付格式契约）：跨所有任务 100% 一致；
# 2. 项目级常量前缀（项目 / 目标 / 授权范围 + MCP 工具调用教程 + 平台上下文头部的 ROE/方法论/凭据）：同项目跨任务一致；
# 3. 单任务动态后缀（上游产出/线索 + 本路分工 + 目标/描述/交付物/验收标准/任务标识/附加参数）：放最后。
# 同时兼顾 `_clip_middle` 保首尾策略：超长命令行裁剪中间段（上游长文），首部规则契约与尾部本任务要求均完整保留。
PROMPT_HEAD = """你在执行 RabbitAgents 编排平台派发的一个任务。平台上还有调度器与审查员，你只需把这一件事做完。

约束：
1. 只做授权范围内的事；越界就停下来说明原因，不要"顺手"扩大范围。
2. **结论必须可复核**：发请求、跑命令、读文件都要留下实际命令/请求与关键输出；
   没有实证的推断标「待核实」，不要写成已确认结论。
3. 需要时用命令行工具、脚本或资料检索去验证假设 —— 但检索不能替代实际测试；
   工具与命令遵守「工具使用准则」：限速、非破坏、遇异常即停。
4. 不要输出寒暄和过程旁白，最后用 Markdown 给结果正文。
   正文就是答案本身：不要贴你的工具调用记录、不要复述文件原文。
   **输出预算**：正文写结论与证据定位即可，目标控制在 3000 字内；
   证据用「命令 + 关键输出片段 + 文件路径/行号」引用，不整段重贴响应体或源码；
   同一事实出现一次就够，不要在正文、findings、总结里重复三遍。
5. **上下文预算**：每次工具输出会被计入 token，整页 HTML / 大段 JS 会瞬间吃掉上百万 token。
   读页面时先按需截取，不要整页塞进上下文：
   - HTTP 用 `curl -I` 看头、`curl -s ... | head -c 4000` 看正文开头；
   - 需要定位元素用 grep/sed 取 `<form>`、`<script src>`、响应头等关键片段；
   - 同一 URL 已抓过就复用落盘副本，不重复抓；
   - 大文件先给结论与定位（行号/片段），需要全文时再分段读。
6. **够用即止**：达成验收标准就收尾，别为"更全面"继续探索。每多一轮工具调用，
   之后每一轮都要重读前面全部内容（实测轮次中位 77 步，单次缓存可达百万 token）。
   新线索写进 findings 就停；同一 URL/文件不重复取；探扫按验收标准做完即止。
{findings_contract}
项目：{project}
项目目标：{goal}
授权范围：{targets}
{mcp_block}{context}
{lane}协作要求：{collab_rule}
目标：
{objective}

要做的事：
{brief}

交付物：{deliverable}
验收标准：{acceptance}
{constraints}（任务标识：{title} · task_id={task_id} · 能力 {capability} · 风险 {risk}）
{mcp_task_hint}{payload}"""

# 输出与轮次纪律：给运维一个显式开关，而不是只在 prompt 里"希望"模型自觉。
# 实测轮次中位 77、最大 133，限制能砍掉尾部超长执行；但也可能截断正常任务，
# 所以默认 0（不限），由调用方按项目性质决定。
MAX_TURNS_DEFAULT = 0

# findings 结构化契约：平台靠它入库、去重、复核、生成报告。
# 只有正文、没有这个 JSON 块，平台就只能当成一段散文 —— 报告里的
# 「关键发现」「严重度统计」「证据链」全部为空（真实踩过：6 个任务、0 条 findings）。
FINDINGS_CONTRACT = """
## 交付格式（硬性）

正文最后必须追加一个 ```json 代码块，供平台入库与复核（正文照常写 Markdown）：

```json
{"findings": [
  {"title": "简短标题", "severity": "critical|high|medium|low|info",
   "confidence": "confirmed|suspected",
   "target": "受影响 URL / 主机", "location": "参数、路径或文件:行号",
   "detail": "问题是什么、影响面", "repro": "复现步骤",
   "evidence": {"request": "原始请求或命令", "response": "关键响应/输出（截断到 2000 字）"}}
]}
```

- 没有发现就写 `{"findings": []}`，**不要编造**；把「待核实」的猜测写成 confirmed 会被复核打回。
- `confirmed` 只给你亲自复现过的结论；只有迹象、没复现的用 `suspected`。
- `evidence` 放原始请求/响应或命令输出，平台会把它挂到报告的证据链上。
"""

# 多路并行时的分工说明。写得具体一点，否则几个外部 Agent 会交出几乎一样的废话，
# 汇总时无从对比，等于白并行。
LANE_BLOCK = """你的分工：第 {lane} 路 · {lane_label}
你的职责：{role}
{peers_line}
交付物：{deliverable}
"""

# 有同伴时的说明
LANE_PEERS = "其他路在并行做别的侧面（{peers}）。你的产出只对自己这一路负责，"
LANE_PEERS_SOLO = "你是本次唯一执行者，独立完成全部内容。"

LANE_PEERS_TAIL = """不要试图替别人把活也干了 —— 汇总由平台统一做，你只管好自己这一份，
并且**不要**输出「其他人可能会说什么」之类的猜测。"""

# 无 lane 时的单路说明（老任务路径）
LANE_SOLO = """你是本次唯一执行者，独立完成全部内容。交付物：{deliverable}
"""

# 汇总节点的规则：几路产出摆在面前，最容易犯的错是各说各话却当成一个结论。
LANE_COLLAB_RULE = (
    "如果与其他路的结果有冲突，明确指出冲突点并说明你的判断依据，不要含糊带过。"
)


def _lane_block(payload: dict) -> tuple[str, str]:
    """根据 payload 里的 lane 信息拼出分工说明，返回 (分工块, 协作规则)。"""
    lane = payload.get("lane")
    deliverable = payload.get("deliverable") or "该任务的结论与证据"
    if not lane:
        # 没有 lane 标记 = 单路任务。仍然要求它自洽，但要说明没有并行对照。
        return LANE_SOLO.format(deliverable=deliverable), (
            "独立完成；若发现信息不足，说明缺什么而不是编造。"
        )
    role = payload.get("role") or payload.get("lane_label") or "完成分配的任务"
    peers = str(payload.get("peers") or "").strip()
    if peers:
        peers_line = LANE_PEERS.format(peers=peers) + "\n" + LANE_PEERS_TAIL
    else:
        # 没拿到同伴清单（平台没注入或只有一路）：别编一个占位符糊弄 Agent
        peers_line = LANE_PEERS_SOLO
    block = LANE_BLOCK.format(
        lane=lane,
        lane_label=payload.get("lane_label") or "",
        role=role,
        peers_line=peers_line,
        deliverable=deliverable,
    )
    return block, LANE_COLLAB_RULE


# 平台上下文的注入上限（字符）。超了按块截断并标注，而不是整段丢弃 ——
# 早先整段都没送出去（build_prompt 从不读 job["context"]），这是本项目
# 最大的能力漏点：方法论、ROE、上游结论、编排 API 全都停在平台侧。
# 数值与 engine._context 的 playbook 上限（32000）配套：技能包 SKILL.md 约 2 万字，
# 再加 ROE/上游/经验，正常任务不会触顶；触顶时截断并留标记。
# Windows CreateProcess 命令行上限 32767（cmd.exe 只有 8191）。
# 提示词经 argv 投递时，平台拼的上下文块必须留余量，否则 spawn 直接抛
# "The command line is too long."（2026-11-10 实测：上游 299KB → 上下文 22KB，
# 经 cmd /c 必炸）。裁的是平台自己的上游情报，不动目标 / 交付物 / 验收标准。
ARGV_SAFE_CHARS = 30000
# .cmd / .bat 包装（claude.CMD / pi.CMD）必须经 cmd.exe 转发，硬上限 8191，
# 与直接可执行文件的 32767 差一个量级。用同一个阈值等于对它们没有守卫：
# 复核类任务带全部上游结论，提示词常 2-4 万字，既不触发压缩又不超 30000，
# 结果每次 spawn 都炸在 "The command line is too long."（2026-11-13 实测 10 次）。
ARGV_SAFE_CHARS_CMD = 7000
CONTEXT_MAX_CHARS = 24000


def _clip_middle(text: str, limit: int) -> str:
    """压缩超长提示词时**保首尾**：开头是项目/目标/ROE，结尾是验收标准与
    findings 契约，中间的上游结论是可再生的情报，砍它代价最小。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.45)
    tail = limit - head
    return text[:head] + "\n…（中段上游结论已压缩以适配命令行长度）…\n" + text[-tail:]
PLAYBOOK_MAX_CHARS = 32000
UPSTREAM_ITEM_CHARS = 2500
UPSTREAM_MAX_ITEMS = 6
_FINDINGS_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]+?)```")


def _strip_findings_fence(text: str, has_findings: bool = False) -> str:
    """剥离上游产出正文里与结构化 findings 重复的 JSON 代码块。"""
    s = str(text or "")
    if "findings" not in s or "```" not in s:
        return s

    def _repl(m: re.Match) -> str:
        raw = m.group(1).strip()
        if "findings" not in raw or not raw.startswith("{"):
            return m.group(0)
        try:
            obj = json.loads(raw)
        except ValueError:
            return m.group(0)
        if isinstance(obj, dict) and isinstance(obj.get("findings"), list):
            if not obj["findings"] or has_findings:
                return ""
        return m.group(0)

    return _FINDINGS_FENCE_RE.sub(_repl, s).rstrip()


def _context_block(ctx: dict, stats_out: dict | None = None) -> str:
    """把平台攒好的作业上下文渲染成提示词段落。

    送达的内容（缺哪块就不渲染哪块）：
    - ROE（交战规则，最高优先级）
    - playbook（按任务能力注入的方法论）
    - 工具使用准则
    - 项目凭据（仅本项目验证用）
    - 上游已完成结论（含 findings，避免重复劳动）
    - 其他任务的过程线索（traces）
    - 分路结论冲突提示
    - 编排角色与平台 API（lead 才能派分支）
    - 已审核的历史经验（memory）

    为什么必须送：外部 CLI 没有平台状态，它唯一的信息来源就是这段提示词。
    只给一句任务描述，等于把「多 Agent 协同」降级成「多次单 Agent 问答」。
    """
    if not isinstance(ctx, dict) or not ctx:
        if stats_out is not None:
            stats_out.update({
                "context_truncated": False,
                "context_chars_original": 0,
                "context_chars_final": 0,
            })
        return ""
    sections: list[str] = []

    roe = str(ctx.get("roe") or "").strip()
    if roe:
        sections.append("### 交战规则（ROE，与默认习惯冲突时以它为准）\n" + _clip(roe, 3000))

    playbook = str(ctx.get("playbook") or "").strip()
    if playbook:
        sections.append("### 方法论（playbook，按本任务能力注入）\n"
                        + _clip(playbook, PLAYBOOK_MAX_CHARS))

    guide = str(ctx.get("tool_guidelines") or "").strip()
    if guide:
        sections.append("### 工具使用准则\n" + _clip(guide, 2000))

    creds = ctx.get("credentials")
    if isinstance(creds, dict) and creds:
        lines = [f"- {k}：{_clip(v, 500)}" for k, v in list(creds.items())[:20]]
        sections.append("### 本项目凭据（只用于本项目验证；不要外传、不要写进报告）\n"
                        + "\n".join(lines))

    upstream = ctx.get("upstream")
    if isinstance(upstream, list) and upstream:
        lines: list[str] = []
        for item in upstream[:UPSTREAM_MAX_ITEMS]:
            if not isinstance(item, dict):
                continue
            lines.append(f"#### 上游任务：{item.get('title') or '-'}"
                         f"（{item.get('capability') or '-'}）")
            item_findings = [f for f in (item.get("findings") or []) if isinstance(f, dict)]
            for finding in item_findings[:12]:
                sev = str(finding.get("severity") or "?").upper()
                conf = str(finding.get("confidence") or "").strip()
                loc = " ".join(x for x in (
                    str(finding.get("target") or "").strip(),
                    str(finding.get("location") or "").strip(),
                ) if x)
                tag = f"{sev}/{conf}" if conf else sev
                where = f" ({_clip(loc, 120)})" if loc else ""
                lines.append(f"- [{tag}] {finding.get('title') or ''}{where}："
                             + _clip(finding.get("detail") or "", 300))
            cleaned_out = _strip_findings_fence(
                item.get("output") or "",
                has_findings=bool(item_findings),
            )
            body = _clip(cleaned_out, UPSTREAM_ITEM_CHARS)
            if body:
                lines.append(body)
        sections.append("### 上游已完成的结论（供参考；是否复测、如何复测由你判断）\n" + "\n".join(lines))

    traces = ctx.get("related_traces")
    if isinstance(traces, list) and traces:
        lines = []
        for hit in traces[:5]:
            if not isinstance(hit, dict):
                continue
            lines.append(f"- {hit.get('task_title') or '-'}（{hit.get('agent_name') or '-'}）："
                         + _clip(hit.get("snippet") or "", 500))
        if lines:
            sections.append("### 其他执行者的过程线索（只是线索，不是结论）\n" + "\n".join(lines))

    conflicts = str(ctx.get("conflicts") or "").strip()
    if conflicts:
        sections.append("### 分路结论冲突（汇总时必须正面处理，不能含糊带过）\n"
                        + _clip(conflicts, 3000))

    orch = ctx.get("orchestration")
    if isinstance(orch, dict) and orch:
        role_name = str(orch.get("role") or "-")
        api = orch.get("api") or {}
        roster = orch.get("roster") or []
        if role_name == "executor":
            # 普通叶子任务：保留按需分叉能力与在线同伴边界，省略 lead 专属管理接口与全员长篇自述
            lines = ["- 角色：executor（常规单点任务直接做完；确需多入口并行验证或独立复核时才派生子任务，派生后本任务挂起等回传）"]
            if isinstance(api, dict) and api.get("create_child"):
                lines.append(f"- 按需派生接口 create_child：{api['create_child']}")
            if roster:
                peers = []
                for slot in roster[:8]:
                    if not isinstance(slot, dict) or not slot.get("name"):
                        continue
                    acc = slot.get("accept") or []
                    if isinstance(acc, list) and acc and acc != ["不限"]:
                        peers.append(f"{slot['name']}[{'/'.join(str(x) for x in acc[:3])}]")
                    else:
                        peers.append(str(slot["name"]))
                if peers:
                    lines.append("- 在线可指名 executor：" + "、".join(peers))
        else:
            lines = [f"- 你在任务树里的角色：{role_name}"]
            if orch.get("brief"):
                lines.append(f"- 协作要求：{orch['brief']}")
            if isinstance(api, dict):
                for name, desc in api.items():
                    lines.append(f"- 平台接口 {name}：{desc}")
            if roster:
                names = []
                for slot in roster[:8]:
                    if isinstance(slot, dict):
                        names.append(f"{slot.get('name')}"
                                     f"（{slot.get('strengths') or slot.get('kind') or '-'}）")
                if names:
                    lines.append("- 可派分支的终端：" + "、".join(names))
        sections.append("### 编排能力（你是 lead 时用得上）\n" + "\n".join(lines))

    memories = ctx.get("memories")
    if isinstance(memories, list) and memories:
        lines = []
        for item in memories[:5]:
            if isinstance(item, dict):
                lines.append(f"- {item.get('title') or '-'}："
                             + _clip(item.get("content") or "", 300))
        if lines:
            sections.append("### 历史经验（已审核记忆，仅供参考，不能放大授权范围）\n"
                            + "\n".join(lines))

    if not sections:
        if stats_out is not None:
            stats_out.update({
                "context_truncated": False,
                "context_chars_original": 0,
                "context_chars_final": 0,
            })
        return ""
    blob = "【平台上下文】\n" + "\n\n".join(sections)
    clipped = _clip(blob, CONTEXT_MAX_CHARS)
    if stats_out is not None:
        # 平台上下文压缩过去只在文本里留一句「另有 N 字未显示」，
        # 事后完全无法回答「有多少任务被砍过上下文」。这里把口径回传，
        # 由平台落 executions.meta，metrics.quality 再做聚合。
        stats_out.update({
            # 不能用 len(clipped) < len(blob) 判断：_clip 会追加「另有 N 字未显示」，
            # 刚超限那点长度会被标注本身补回来，判断会漏。
            "context_truncated": len(blob) > CONTEXT_MAX_CHARS,
            "context_chars_original": len(blob),
            "context_chars_final": len(clipped),
        })
    return "\n" + clipped + "\n"


_SEVERITY_MAP = {
    "critical": "critical", "严重": "critical", "致命": "critical", "危急": "critical",
    "high": "high", "高危": "high", "高": "high",
    "medium": "medium", "中危": "medium", "中等": "medium",
    "low": "low", "低危": "low", "低": "low",
    "info": "info", "information": "info", "信息": "info", "提示": "info",
}

# 契约模板里的占位符：Agent 如果把示例块原样抄回来，不能被当成真实发现。
_PLACEHOLDER_TITLES = {"简短标题", "标题", "title", "...", "示例"}
_PLACEHOLDER_VALUES = {"confirmed|suspected", "critical|high|medium|low|info"}


def extract_findings(text: str) -> list[dict]:
    """从外部 Agent 的正文里抽出 findings JSON 块。

    只认**带 findings 键的 JSON 代码块**（或直接是一个 findings 数组），
    避免把任务里其它结构化产物误当成漏洞清单。
    """
    import re as _re

    body = str(text or "")
    if not body.strip():
        return []
    candidates: list = []
    for block in _re.findall(r"```(?:json)?\s*(.+?)```", body, flags=_re.DOTALL):
        raw = block.strip()
        if not raw or ("findings" not in raw and not raw.startswith("[")):
            continue
        try:
            import json as _json

            candidates.append(_json.loads(raw))
        except ValueError:
            continue
    if not candidates:
        return []
    picked = candidates[-1]
    if isinstance(picked, dict):
        items = picked.get("findings")
    elif isinstance(picked, list):
        items = picked
    else:
        items = None
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title or title in _PLACEHOLDER_TITLES:
            continue
        raw_sev = str(item.get("severity") or "info").strip().lower()
        if raw_sev in _PLACEHOLDER_VALUES or "|" in raw_sev:
            continue
        severity = _SEVERITY_MAP.get(raw_sev, "info")
        evidence = item.get("evidence")
        if isinstance(evidence, str):
            evidence = {"raw": _clip(evidence, 2000)}
        elif isinstance(evidence, dict):
            evidence = {str(k): _clip(v, 2000) for k, v in evidence.items()}
        else:
            evidence = {}
        out.append({
            "title": title[:200],
            "severity": severity,
            "confidence": str(item.get("confidence") or "").strip().lower()[:20] or "suspected",
            "target": str(item.get("target") or "").strip()[:300],
            "location": str(item.get("location") or "").strip()[:300],
            "detail": str(item.get("detail") or "").strip()[:2000],
            "repro": str(item.get("repro") or "").strip()[:1500],
            "evidence": evidence,
        })
    return out[:200]


# ---------------- 交付物读回 ----------------
# 外部 CLI 很自然的交付是「写到 workspace/<目标>/reports/xxx.md 再回一句路径」。平台只认正文，
# 这种交付会被判「只回了落盘路径」。这里在 CLI 跑完后把文件读回来拼进正文，
# 让「写文件」也是一种合法交付。只读工作目录内、白名单后缀的文件。
_ARTIFACT_SUFFIXES = {".md", ".txt", ".json", ".csv", ".html", ".htm", ".log",
                      ".xml", ".yaml", ".yml", ".sql", ".ndjson"}
_ARTIFACT_MAX_FILES = 3
_ARTIFACT_MAX_BYTES = 400_000
_ARTIFACT_PATH_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:[\\/]|\.{0,2}[\\/])?(?:[\w.\-]+[\\/])+[\w.\-]+\.(?:md|txt|json|csv|html?|log|xml|yaml|yml|sql|ndjson))",
    re.IGNORECASE,
)


def ingest_artifacts(text: str, root: Path | str | None = None,
                     max_files: int = _ARTIFACT_MAX_FILES,
                     max_bytes: int = _ARTIFACT_MAX_BYTES) -> tuple[str, list[dict]]:
    """把正文里提到的文件内容读回来，返回 (新正文, 读到的文件列表)。"""
    import re as _re

    body = str(text or "")
    base = Path(root or ROOT).resolve()
    parts: list[str] = []
    used: list[dict] = []
    total = 0
    seen: set[str] = set()
    for match in _re.finditer(_ARTIFACT_PATH_RE, body):
        raw = match.group("path").strip().strip("`'\"")
        if "://" in raw or raw in seen:
            continue
        seen.add(raw)
        if len(used) >= max_files or total >= max_bytes:
            break
        path = Path(raw)
        if not path.is_absolute():
            path = base / path
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved != base and base not in resolved.parents:
            continue
        if resolved.suffix.lower() not in _ARTIFACT_SUFFIXES or not resolved.is_file():
            continue
        try:
            data = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not data.strip():
            continue
        room = max_bytes - total
        if len(data) > room:
            data = data[:room] + "\n…（文件过长，已截断）"
        total += len(data)
        rel = resolved.relative_to(base).as_posix()
        parts.append(f"\n\n### 交付物：`{rel}`\n\n{data}")
        used.append({"path": rel, "chars": len(data)})
    if not used:
        return body, []
    return body + "".join(parts), used


_MCP_TOOLS_CACHE: dict[str, tuple[float, list]] = {}
_MCP_CACHE_TTL = 60.0


def _mcp_project_tools(project_id: str, base: str) -> list:
    """问平台「这个项目能用哪些 MCP 工具」，按项目短缓存。"""
    now = time.time()
    hit = _MCP_TOOLS_CACHE.get(project_id)
    if hit and now - hit[0] < _MCP_CACHE_TTL:
        return hit[1]
    try:
        d = api(base, f"/api/projects/{project_id}/mcp-servers", timeout=8)
    except Exception:  # noqa: BLE001
        return []
    if d.get("error"):
        return []
    picked = d.get("mcp_servers") or []
    avail = [x for x in (d.get("available") or [])
             if x.get("tool_names") and x.get("name") in picked]
    _MCP_TOOLS_CACHE[project_id] = (now, avail)
    return avail


def _mcp_call_block(job: dict, base: str) -> str:
    """把「怎么用 Burp」写进执行提示词，而不是指望终端自己有 MCP 客户端。

    为什么不用终端原生 MCP：Claude Code 2.1.325 连 BurpMCP-Ultra 的 SSE 一直
    报 `Error POSTing to endpoint (HTTP 404)`，带不带尾斜杠都一样（实测）；
    dsh / pi 也不保证支持。但这些终端都能跑 curl —— 于是把网关的调用方式
    直接给它们，任何终端都能在任务中间**反复**调 Burp，而不是只能等平台
    在规划时排一个死板的步骤。

    只在项目勾了 Server 时才加，没勾的项目一个字都不多花。
    """
    if not base:
        return ""
    project = job.get("project") or {}
    pid = str(project.get("id") or "")
    if not pid:
        return ""
    servers = project.get("mcp_servers") or []
    if isinstance(servers, str):
        try:
            servers = json.loads(servers)
        except (ValueError, TypeError):
            servers = []
    if not isinstance(servers, list) or not servers:
        return ""
    avail = _mcp_project_tools(pid, base)
    if not avail:
        return ""
    names: list[str] = []
    for srv in avail:
        for t in srv.get("tool_names") or []:
            names.append(f"{srv['name']}:{t}")
    if not names:
        return ""
    root = base.rstrip("/")
    # 教程区使用固定占位符 `<本任务task_id>`，保持同项目跨任务前缀 100% 一致以命中 Prefix Cache；
    # 具体 task_id 在提示词文末动态任务块里显式给出，平台靠它把调用记进 traffic_log。
    # schema 查询示例要带一个具体 server 名，取清单里第一个（通常是 burp）
    srv0 = names[0].split(":", 1)[0] if names else "burp"
    return "\n".join([
        "",
        "【可用的 Burp 工具（平台 MCP 网关，任务进行中随时可调）】",
        "这些工具不在你的内置工具列表里 —— 要用就发一条 HTTP 请求，不用等谁给你授权：",
        # --noproxy 不能省：这台机器上 HTTP_PROXY/ALL_PROXY 都指着本地代理，
        # 代理偶发挂掉时 curl 会拿到 502，Agent 就会以为「平台不支持 MCP」。
        # 写 127.0.0.1 而不是 '*'，是为了 CMD 下不带引号也能用。
        f"  curl -s --noproxy 127.0.0.1 -X POST {root}/api/mcp/call \\",
        "    -H 'Content-Type: application/json' \\",
        '    -d \'{"capability":"mcp:<server>:<tool>","task_id":"<本任务task_id>","arguments":{...}}\'',
        "（`task_id` 别删：把 `<本任务task_id>` 换成文末任务标识里的 task_id，平台靠它把调用记到本任务名下；它不影响调用结果。）",
        "返回 JSON，`result.output` 是工具原始回包；单次几毫秒，可以反复试、连续调。",
        "回包可能很大（整页 HTML 几十 KB）。**别整段读进上下文**，先看摘要再截断正文：",
        '  ... | jq -r \'.result.output | fromjson | {status_code, response_body_length}\'',
        '  ... | jq -r \'.result.output | fromjson | .response_body[:2000]\''
        "   ← 正文只取前 2KB，够判断就行",
        "参数不确定就先查 schema（同一个本地接口，不花 token）：",
        f'  curl -s --noproxy 127.0.0.1 "{root}/api/mcp/tools?server=' + srv0 + '&tool=repeater_send"',
        "返回里的 `inputSchema` 就是这个工具要的 `arguments` 结构，照着填，别猜字段名。",
        "⚠️ BurpMCP-Ultra 的 inputSchema 是空的（只回 {\"type\":\"object\"}），查了也没用 ——"
        "改包用下面这两个，参数已实测，直接照抄格式：",
        '  · http_send_request（按字段发）:',
        '      {"url":"http://host/path","method":"GET",'
        '"headers":{"X-Test":"1"},"body":""}',
        "      url 必填；method 默认 GET；headers 是对象不是数组；body 传字符串。",
        '  · repeater_send（整段原始报文，会在 Burp 里建 Repeater tab，便于人接手继续改）:',
        '      {"request":"GET /path HTTP/1.1\\r\\nHost: host\\r\\nX-Test: 1\\r\\n\\r\\n",'
        '"host":"host","port":8000,"secure":false}',
        "      request/host/port 三个必填，HTTPS 目标把 secure 设 true；"
        "只带 url 会报 Missing required parameter: request。",
        "可用工具（下面每个前面加 `mcp:` 就是完整 capability，例：mcp:" + names[0] + "）：",
        "  " + ", ".join(names),
        "【改包 → 发包】这是 Burp 在这儿最值钱的用法，比让终端自己拼 curl 稳：",
        "  ① `proxy_history` / `proxy_history_search` 取原始报文（没有就自己构造一条）；",
        "  ② 按需求改字段（参数、头、Cookie、body、路径）；",
        "  ③ `repeater_send` 或 `http_send_request` 发出去，回包就在 `result.output`；",
        "  ④ 需要留证据的，把改前/改后的报文写进 findings 的 request/response。",
        "⚠️ 这两个工具是「直接发出去」，回包就在 `result.output`；"
        "**它们不会出现在 proxy_history / sitemap 里**（那两个只记经过代理的流量）——"
        "发完别去历史里找自己的请求，找不到是正常的，不是没发成功。",
        "要让请求进 Burp 历史：得让流量真的走 Burp 代理（浏览器/终端把 proxy 指向 Burp），"
        "不是用这两个工具代发。",
        "如果返回「未登记 / 没有工具 / 连接失败」：先 GET 一次 "
        f'"{root}/api/mcp/tools?server=' + srv0 + '" 看工具在不在线；'
        "还失败就是 Burp 或 MCP 插件没启动 —— 属于环境问题，**不要反复重试，也不要编造回包**。",
        "返回空 ≠ 目标无漏洞，只说明 Burp 没代理过该流量 —— 该自己发包的照旧自己发。",
    ])


def build_prompt(job: dict, base: str = "") -> dict:
    """把平台派下来的任务翻译成给外部 Agent 的提示词。

    **规划任务例外**：它是主 Agent 的「拆解 + 分派」职责，提示词由平台
    在 `agent_plan.build_prompt()` 里写好（含属下列表与 JSON schema）。
    再套一层「你在执行平台派发的任务」的模板会把 schema 说明冲散，
    所以这种情况直接原样透传。
    """
    task = job.get("task") or {}
    payload = task.get("payload") or {}
    if (task.get("capability") == "planning") or payload.get("plan_prompt"):
        prompt = str(payload.get("plan_prompt") or task.get("description") or "").strip()
        return {"text": prompt, "via": "stdin", "plan": True,
                "context_stats": {"context_truncated": False,
                                  "context_chars_original": len(prompt),
                                  "context_chars_final": len(prompt)}}

    # 主 Agent 编排会话（steer）：不套「平台派发任务」模板、不强制 findings 契约，
    # 但要给足项目态势、对话历史与编排 API —— 操作员发的是引导，不是问答。
    # 工具**不关**：主 Agent 可能需要用编排 API 真的派生/调整任务。
    if payload.get("steer"):
        project = job.get("project") or {}
        msg = (task.get("description") or "").strip()
        hist = str(payload.get("chat_history") or "").strip()
        orch = str(payload.get("orch_api") or "").strip()
        results = (task.get("meta") or {}).get("children_results") or []
        if results:
            # 分支已回传 → 这一轮是汇总轮。
            # 没有这个分支，主 Agent 会拿着最初那条「请派一个子任务…」的原话
            # 无限重复派生：它每次被重新派发都看不到自己已经干过什么
            # （实测同一任务连开 3 个「统计行数」分支，状态在 Ready/Blocked
            #  之间打转，永远收不了尾）。回传结果就在 meta 里，喂给它是正解。
            lines = []
            for r in results[:12]:
                body_txt = str(r.get("output") or "").strip().replace("\n", " ")
                lines.append(f"- [{r.get('status') or '?'}] {r.get('title') or ''}：{body_txt[:600]}")
            head = (
                "你是本项目的主 Agent。你之前派发的分支已经全部回传，"
                "这一轮请**直接汇总**，不要重复派生已经完成的分支。\n"
                f"项目：{project.get('name') or '-'}\n\n"
                "【分支回传】\n" + "\n".join(lines) + "\n\n"
                f"【原始引导】{msg}\n\n"
                "请基于回传结果给出结论。只有在汇总中发现真实缺口、"
                "且确有必要时才按编排 API 再派生；能收尾就收尾。\n\n"
                + (orch + "\n\n" if orch else "")
            )
            body2 = (hist + "\n\n" if hist else "") + "请回复汇总结果。"
            text = head + body2
            return {"text": text, "via": "stdin", "plan": False, "steer": True,
                    "context_stats": {"context_truncated": False,
                                      "context_chars_original": len(text),
                                      "context_chars_final": len(text)}}
        head = (
            "你是本项目的主 Agent，操作员正在通过编排会话给你新的引导。\n"
            f"项目：{project.get('name') or '-'}\n"
            f"目标：{str(payload.get('project_goal') or '')[:1000] or '（未填写）'}\n"
            f"授权范围：{payload.get('project_targets') or '[]'}\n\n"
            "直接给出判断与下一步安排；需要改变执行时，按下面的编排 API 派生或调整任务。\n"
            "不要输出 findings JSON 契约，不要编造已完成的测试结果。\n\n"
            + (orch + "\n\n" if orch else "")
        )
        body = (hist + "\n\n" if hist else "") + f"【新的引导】{msg}\n\n请回复。"
        text = head + body
        return {"text": text, "via": "stdin", "plan": False, "steer": True,
                "context_stats": {"context_truncated": False,
                                  "context_chars_original": len(text),
                                  "context_chars_final": len(text)}}

    project = job.get("project") or {}
    targets = project.get("targets") or []
    payload_txt = ""
    if payload:
        # 2026-11-12：主 Agent 的分析产物（整体分析 / 各执行者能力研判 /
        # 为什么这一步给你）单独成段送进正文。塞进 JSON 会被转义成一行，
        # 外部 Agent 根本读不进去 —— 而这三段正是它理解「为什么是我」的依据。
        plan_bits: list[str] = []
        analysis_txt = str(payload.get("plan_analysis") or "").strip()
        if analysis_txt:
            plan_bits.append("【主 Agent 的任务整体分析】\n" + analysis_txt)
        reason_txt = str(payload.get("match_reason") or "").strip()
        if reason_txt:
            plan_bits.append("【为什么这一步交给你】\n" + reason_txt)
        assessment = payload.get("agent_assessment") or []
        if isinstance(assessment, list):
            # 全花名册研判（4 条 1465 字）在每个任务里重复一遍是浪费：
            # 执行者只需要知道自己的定位和协作对象，不需要读别人的完整评估。
            # 但 job 里没传 agent_id/name，无法可靠判断「哪条是自己」——
            # 猜错会把「为什么选我」也砍掉，那是实打实的降能力。
            # 所以稳妥做法：每条保留前 90 字（核心判断句），尾部完整版仍在
            # 规划任务与事件流存档。4×90≈360 字，比 1465 字省 75%，且不误伤。
            rows = []
            for row in assessment[:8]:
                if not isinstance(row, dict):
                    continue
                n = str(row.get("name") or "未命名").strip()
                a = str(row.get("assessment") or "").strip()
                if len(a) > 90:
                    a = a[:90] + "…"
                rows.append(f"- {n}：{a}")
            if rows:
                plan_bits.append("【能力研判摘要（完整版见规划存档）】\n" + "\n".join(rows))
        if plan_bits:
            payload_txt = "\n".join(plan_bits) + "\n"
        # upstream 不进正文：那是平台内部的上游产出快照，对外部 Agent 是噪音。
        # 三个分析字段已单独成段，JSON 里不再重复。
        skip = {"upstream", "peers", "plan_analysis", "agent_assessment", "match_reason"}
        shown = {k: v for k, v in payload.items() if k not in skip}
        if shown:
            payload_txt += "附加参数：" + json.dumps(shown, ensure_ascii=False) + "\n"
    # 任务标题是平台侧的短标签（比如「外部 Agent 执行」），真正要做什么在 description 里，
    # 把 description 顶到正文位置，别让外部 Agent 对着一个空泛标题猜。
    brief = (task.get("description") or "").strip() or (task.get("title") or "").strip() or "完成分配的任务"
    lane_block, collab_rule = _lane_block(payload)

    # 结构化契约：目标 / 交付物 / 验收标准 / 约束。
    # 没有就退回到描述/标题，别留空 —— 留空等于让 Agent 自己猜验收标准。
    objective = (task.get("objective") or "").strip() or brief
    deliverable = (task.get("deliverable") or "").strip() or payload.get("deliverable") or "结论与可复核证据"
    acceptance = (task.get("acceptance") or "").strip() or "产出非空，且给出可复核的具体依据"
    constraints = task.get("constraints") or []
    if isinstance(constraints, str):
        constraints = [constraints]
    # 平台级成本纪律（不经过主 Agent）：2026-11-13 实测，执行者把整页 26KB HTML
    # 塞进上下文，一次调用烧掉 281 万 token、$3。这类浪费不该由主 Agent 逐个提醒。
    constraints = list(constraints) + [
        "遵守正文里的「上下文预算」：只取必要片段、复用已抓内容，不整页回灌",
    ]
    constraints_txt = ""
    if constraints:
        constraints_txt = "附加约束：\n" + "\n".join(f"- {c}" for c in constraints) + "\n"

    # 平台上下文必须送达：ROE / 方法论 / 上游结论 / 过程线索 / 编排 API / 历史经验。
    # 这部分以前只存在于 job["context"]，桥从不读取 —— 外部 Agent 等于在
    # 「没有交战规则、没有方法论、不知道别人测过什么」的状态下单打独斗。
    context_stats: dict = {}
    context_txt = _context_block(job.get("context") or {}, context_stats)

    # 项目勾了 MCP Server 才有这段：放在项目级固定前缀区（不含逐任务变化的 tid），
    # 让同项目所有任务的静态规则 + findings 契约 + 项目信息 + MCP 教程 + ROE 共享完整前缀缓存。
    mcp_txt = _mcp_call_block(job, base)
    mcp_block = (mcp_txt + "\n") if mcp_txt else ""
    task_id = str(task.get("id") or "").strip() or "-"
    mcp_task_hint = f'本任务 MCP 调用 task_id："{task_id}"\n' if (mcp_txt and task_id != "-") else ""
    # 规划任务不要求 findings（它的产出是计划 JSON），其余任务都要结构化漏洞清单。
    findings_contract = FINDINGS_CONTRACT if task.get("capability") != "planning" else ""

    text = PROMPT_HEAD.format(
        findings_contract=findings_contract,
        project=project.get("name") or project.get("id") or "-",
        goal=(project.get("goal") or "").strip()[:2000] or "（未填写）",
        targets=", ".join(str(t) for t in targets) or "未声明（按只读处理）",
        mcp_block=mcp_block,
        context=context_txt,
        lane=lane_block,
        collab_rule=collab_rule,
        objective=objective,
        brief=brief,
        deliverable=deliverable,
        acceptance=acceptance,
        constraints=constraints_txt,
        title=task.get("title") or "-",
        task_id=task_id,
        capability=task.get("capability") or "-",
        risk=task.get("risk") or "passive",
        mcp_task_hint=mcp_task_hint,
        payload=payload_txt,
    )
    return {"text": text, "lane": payload.get("lane"), "role": payload.get("role"),
            "context_stats": context_stats}


# ---------------- 外部 CLI 的「假成功」识别 ----------------
# 这些 CLT 的一个共性：认证/额度出问题时**退出码仍是 0**，错误信息打在 stdout。
# 不识别的话，平台会把「Authentication required」当成任务产出，显示 Completed。
CLI_FAILURE_PATTERNS: list[tuple[str, str, str]] = [
    # (kind, 匹配串, 给用户看的话)
    ("auth", "authentication required",
     "WorkBuddy CLI 未登录。在终端跑一次 codebuddy 输入 /login 完成授权，"
     "或设置 CODEBUDDY_API_KEY 环境变量。"),
    ("auth", "please use /login",
     "WorkBuddy CLI 未登录。在终端跑一次 codebuddy 输入 /login 完成授权。"),
    ("quota", "insufficient balance",
     "DeepSeek 账户余额不足（key 本身有效）。去 https://platform.deepseek.com/top_up 充值。"),
    ("quota", "quota: insufficient",
     "DeepSeek 账户余额不足（key 本身有效）。去 https://platform.deepseek.com/top_up 充值。"),
    ("auth", "invalid api key",
     "API key 无效，请检查 DEEPSEEK_API_KEY。"),
    ("auth", "401 unauthorized",
     "鉴权失败（401），请检查 key 或重新登录。"),
    ("transport", "transport failed",
     "模型服务连接中断（TRANSPORT）。常见原因：网络抖动或代理干扰、API 限流、"
     "或 dsh 的 baseURL 指向了不存在的本地桥。先确认配置指向 api.deepseek.com，"
     "再重试；偶发一两次可以直接重新排队。"),
    # claude（Claude Code headless）—— 退出码同样可能是 0
    ("auth", "please run /login",
     "Claude Code 未登录：在终端跑一次 `claude` 并输入 /login，或配置 API key。"),
    ("auth", "oauth token has expired",
     "Claude 登录态已过期：在终端重新 `claude` /login。"),
    ("quota", "credit balance is too low",
     "Claude 账户额度不足。请检查 Console 余额或订阅状态。"),
    ("quota", "usage limit reached",
     "Claude 用量已达订阅上限。等额度恢复，或改用 API key 计费。"),
    # pi
    ("auth", "not logged in",
     "pi CLI 未登录：先在终端跑一次 `pi` 完成登录（`pi auth status` 查看凭证）。"),
    ("auth", "no api key",
     "pi CLI 缺少 API key：`pi auth print-api-key --provider <name>` 检查，或补齐 pi 配置。"),
]

# codex / gemini 的 auth 命中后覆盖成各自的登录指引（见 detect_cli_failure_for）。
_CLI_AUTH_HINTS: dict[str, str] = {
    "codex": "Codex CLI 未登录：终端里跑一次 `codex login`，或设置 CODEX_API_KEY。",
    "gemini": "Gemini CLI 未登录：终端里跑一次 `gemini` 完成登录，或设置 GEMINI_API_KEY。",
}


def _pi_error_text(stdout: str) -> str:
    """从 pi 的 JSON 事件流里**只**挑出真正的错误文本。

    为什么不能直接扫全文：pi 的 agent_end 事件带着完整对话，里面有 system prompt、
    工具说明（含 "login" 之类的词）、以及上一轮的历史消息。早期把整段拿去匹配
    CLI_FAILURE_PATTERNS，于是 pi 明明在正常答题，也会因为 system prompt 里
    恰好出现 "not logged in" 被误判成「未登录」，错误文案还张冠李戴成 WorkBuddy 的。
    这里只取结构化的错误字段：stopReason=error 的 errorMessage、type=error 的 message。
    """
    bits: list[str] = []
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or "")
        if kind == "error":
            bits.append(str(obj.get("message") or obj.get("error") or ""))
        msg = obj.get("message")
        if isinstance(msg, dict):
            if str(msg.get("stopReason") or "") == "error":
                bits.append(str(msg.get("errorMessage") or ""))
        if str(obj.get("stopReason") or "") == "error":
            bits.append(str(obj.get("errorMessage") or ""))
    return "\n".join(b for b in bits if b.strip())


def detect_cli_failure(stdout: str, stderr: str, body: str) -> dict | None:
    """判断这次 CLI 输出是不是「假成功」。命中返回 {kind, message}，否则 None。

    只扫**输出正文**，不扫命令行本身 —— 否则任务描述里恰好写了
    "Authentication required" 就会被误判。所以优先级是：
    先看 stdout（CLI 的错误通常在这里），再看去掉正文后的 stderr。
    """
    haystack = f"{stdout or ''}\n{stderr or ''}".lower()
    if not haystack.strip():
        return None
    for kind, needle, message in CLI_FAILURE_PATTERNS:
        if needle in haystack:
            return {"kind": kind, "message": message}
    return None


def _claude_error_text(stdout: str) -> str:
    """从 claude 的 stream-json 事件流里**只**挑出真正的错误文本。

    为什么不能扫全文：改成 `--output-format stream-json` 之后，stdout 是整个事件流，
    里面有 system/init 的工具清单、thinking 片段、以及模型正文。这些东西里出现
    "authentication required" / "please use /login" 这类字样完全可能（system prompt
    讲登录、工具说明提到 auth），一扫全文就命中 CLI_FAILURE_PATTERNS，
    于是**一次成功的执行被报成「WorkBuddy CLI 未登录」**——
    实测就是这样：claude 实打实跑了 8 轮、产出完整正文，平台却收到一句 83 字符的错误提示。

    这和 pi 当初的坑是同一个（见 _pi_error_text），只是换了个 provider。
    这里只认结构化错误：
      - `type=result` 且 `is_error=true`  → result 字段就是错误说明
      - `type=error`                      → error / message 字段
    """
    bits: list[str] = []
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or "")
        if kind == "result" and obj.get("is_error"):
            bits.append(str(obj.get("result") or obj.get("error") or ""))
        elif kind == "error":
            bits.append(str(obj.get("error") or obj.get("message") or ""))
    return "\n".join(b for b in bits if b.strip())


def _dsh_error_text(stdout: str) -> str:
    """从 dsh 的 --json 事件流里只挑出结构化错误。

    和 claude/pi 同一个坑：dsh 用 --json 时 stdout 是整段 NDJSON（含工具调用、
    命中的 HTTP 响应、最终正文）。渗透任务里随手就会出现
    `HTTP/1.1 401 Unauthorized`、`Authentication required` —— 以前这里退回去扫
    整段 stdout，把一份完整报告判成「CLI 未登录」直接丢弃。

    只认结构化错误：type=error / is_error / 显式 error 字段。
    """
    bits: list[str] = []
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or obj.get("event") or "")
        if kind in ("error", "fatal", "turn.failed") or obj.get("is_error"):
            bits.append(str(obj.get("error") or obj.get("message")
                            or obj.get("result") or obj.get("detail") or ""))
    return "\n".join(b for b in bits if b.strip())


def _looks_like_cli_error_banner(body: str) -> bool:
    """这段「正文」看起来是 CLI 自己的错误横幅，而不是一份交付物？

    判据刻意保守：必须**短**，且不像报告/代码/HTTP 原文。真实报告里出现
    `401 Unauthorized` 属于取证内容，绝不能据此判失败；而 CLI 真没登录时，
    正文通常只有一两行 `Authentication required. Please use /login`。
    """
    text = (body or "").strip()
    if not text or len(text) > 500:
        return False
    low = text.lower()
    # 抓到的是目标站点的响应原文：那是证据，不是 CLI 报错。
    if "http/1." in low or "http/2" in low or "<html" in low:
        return False
    # markdown 报告/表格/代码块 —— 明显是交付物。
    if re.search(r"(?m)^(#{1,4}\s|\|\s*-{2,}|\x60\x60\x60)", text):
        return False
    return True


def detect_cli_failure_for(provider: str, stdout: str, stderr: str, body: str,
                           returncode: int = 0, used_json: bool = False,
                           is_error: bool = False) -> dict | None:
    """按 provider 决定「扫哪里」，避免把交付物里的字样当成 CLI 报错。

    背景（都是真事故）
    ------------------
    - pi / claude / codex / gemini 的事件流里带着完整对话与 system prompt，
      扫全文会把「正常回答」判成未登录（见各自 `_*_error_text`）。
    - dsh --json、codebuddy、generic 的输出本来就是**结果正文**，但渗透报告
      里天然出现 `HTTP/1.1 401 Unauthorized`、`Authentication required` ——
      这些是取证证据，不是 CLI 自己的失败信号。以前一律扫全文，等于「谁扫到
      未授权页面，谁的整份报告就被丢掉」，任务被标 Failed 且原因错误。

    现在的规则
    ----------
    1. 结构化错误（事件流里的 error / is_error）永远优先，命中就按失败处理；
    2. 退出码非 0 或结构化 is_error：说明这次执行确实出错，允许扫正文与 stderr；
    3. 正常退出且没有结构化错误：只认「短错误横幅」形式的正文
       （见 `_looks_like_cli_error_banner`），完整报告里的字样一律不算。

    认证类命中的提示文案按 provider 换成本家的登录指引 —— 全局模式表里的
    auth 文案是 WorkBuddy/pi 写的，张冠李戴会误导用户去跑错命令。
    """
    if provider == "pi":
        # pi 的历史行为保持不变：只认 stopReason/error 事件。
        err_text = _pi_error_text(stdout)
        return detect_cli_failure(err_text, "", "") if err_text else None

    is_stream = provider in ("claude", "codex", "gemini") or (
        provider == "dsh" and (used_json or str(stdout or "").lstrip().startswith("{")))

    structured = ""
    if is_stream:
        structured = {
            "claude": _claude_error_text,
            "codex": _codex_error_text,
            "gemini": _gemini_error_text,
            "dsh": _dsh_error_text,
        }[provider](stdout)

    if structured:
        hit = detect_cli_failure(structured, stderr, "")
    elif returncode != 0 or is_error:
        # 确实失败了才允许扫全文（含工具输出）：这是排障信息最全的一路。
        # 注意 detect_cli_failure 只吃前两个参数，正文必须显式传进第一个位置。
        hit = detect_cli_failure(body if is_stream else (stdout or body), stderr, "")
    else:
        # 正常退出：只认 stderr 与「短错误横幅」，完整报告里的 401/未授权字样不算。
        banner = body if _looks_like_cli_error_banner(body) else ""
        hit = detect_cli_failure(banner, stderr, "")

    if hit and provider in _CLI_AUTH_HINTS and hit["kind"] == "auth":
        hit = {**hit, "message": _CLI_AUTH_HINTS[provider]}
    return hit



# ---------------- provider ----------------
# shim 解析搬到了 tools/_runtime.py：探针/启动器只需要这一小段逻辑，
# 不该为了它把整个桥模块（含 concurrent.futures 等）拖进来。
# 这里保留同名符号作为稳定入口，既有调用方与测试无需改动。
try:  # 作为包导入（tests: from tools import bridge_agent）
    from . import _runtime as _rt
    _SHIM_ENTRY_RE = _rt._SHIM_ENTRY_RE
    _SHIM_NODE_RE = _rt._SHIM_NODE_RE
    _SHIM_QUOTED_ENTRY_RE = _rt._SHIM_QUOTED_ENTRY_RE
    cli_argv = _rt.cli_argv
    shim_entry_argv = _rt.shim_entry_argv
except ImportError:  # 作为脚本运行（python tools/bridge_agent.py）
    # 以前这里写的是 `from tools import _runtime`：脚本模式下 sys.path[0] 就是
    # tools/，机器上若装着 PyPI 的同名 `tools` 包，就会被它截胡并抛 ImportError
    # （「桥一启动就崩」且看不出原因）。这里直接按顶层模块导入 _runtime。
    import _runtime as _rt  # type: ignore[no-redef]
    _SHIM_ENTRY_RE = _rt._SHIM_ENTRY_RE
    _SHIM_NODE_RE = _rt._SHIM_NODE_RE
    _SHIM_QUOTED_ENTRY_RE = _rt._SHIM_QUOTED_ENTRY_RE
    cli_argv = _rt.cli_argv
    shim_entry_argv = _rt.shim_entry_argv


CLI_PATH_ENV = {
    "dsh": "RABBIT_CLI_DSH",
    "claude": "RABBIT_CLI_CLAUDE",
    "pi": "RABBIT_CLI_PI",
    "codex": "RABBIT_CLI_CODEX",
    "gemini": "RABBIT_CLI_GEMINI",
    "codebuddy": "RABBIT_CLI_CODEBUDDY",
}


def _cli_usable(p: str) -> bool:
    """候选文件是否真能执行。优先用 catalog.cli_usable（认空壳 .cmd）。"""
    if not p:
        return False
    try:
        from backend import catalog as _cat
        return bool(_cat.cli_usable(p))
    except Exception:  # noqa: BLE001 - 独立运行/裁剪环境：退回纯 is_file
        try:
            return Path(p).is_file()
        except OSError:
            return False


def _find_cli(name: str) -> str:
    """定位 CLI：UI 配置的本地路径 → PATH → 目录扫描（包管理器/安装习惯）。

    与网页端、启动器共用 backend.catalog 的扫描口径 —— 否则「平台显示已装、
    桥却说找不到」这种分裂会一直存在（典型：WinGet/Scoop/pnpm 目录不在 PATH）。
    """
    configured = (os.environ.get(CLI_PATH_ENV.get(name, "") or "") or "").strip()
    if configured and _cli_usable(configured):
        return configured
    found = shutil.which(name)
    # PATH 上命中空壳 .cmd（卸载残留、入口已删）时继续往下找，
    # 别把一个「看着在、跑起来必报错」的路径交给桥。
    if found and _cli_usable(found):
        return found
    try:
        from backend import catalog as _cat
        hit = str(_cat.scan_provider(name).get("path") or "")
    except Exception:  # noqa: BLE001 - 目录模块不可用时保持原有行为
        hit = ""
    if hit and _cli_usable(hit):
        return hit
    if name == "pi":
        home = Path.home() / ".pi" / "agent" / "bin"
        for cand in (home / "pi.cmd", home / "pi", home / "pi.ps1"):
            if _cli_usable(str(cand)):
                return str(cand)
    raise RuntimeError(
        f"找不到 {name} CLI：确认已安装并在 PATH 上，或用 --{name}-bin 指定完整路径"
    )


def _claude_bin(args: argparse.Namespace) -> str:
    return (getattr(args, "claude_bin", "") or "").strip() or _find_cli("claude")


def _pi_bin(args: argparse.Namespace) -> str:
    return (getattr(args, "pi_bin", "") or "").strip() or _find_cli("pi")


def _codex_bin(args: argparse.Namespace) -> str:
    return (getattr(args, "codex_bin", "") or "").strip() or _find_cli("codex")


def _gemini_bin(args: argparse.Namespace) -> str:
    return (getattr(args, "gemini_bin", "") or "").strip() or _find_cli("gemini")


def _cli_node() -> str:
    node = shutil.which("node")
    if node:
        return node
    raise RuntimeError("找不到 node，无法启动 codebuddy CLI")


def _cb_bin() -> str:
    """codebuddy CLI 路径：Agent 池配置（.env）→ 桌面版安装目录候选。"""
    configured = (os.environ.get("RABBIT_CLI_CODEBUDDY") or "").strip()
    if configured and Path(configured).is_file():
        return configured
    for p in CB_BIN_CANDIDATES:
        if p.is_file():
            return str(p)
    raise RuntimeError("找不到 codebuddy CLI，可用 --cb-bin 指定路径")


def dsh_desktop_pair(exe_hint: str = "", cli_hint: str = "") -> tuple[str, str] | None:
    """找桌面运行时（Electron 可执行 + asar 里的 CLI 入口）。

    注意：cli.js 在 `resources/app.asar` 里，普通 Python 进程**看不到** asar 内部的文件，
    `Path(cli).is_file()` 永远是 False。所以这里只确认安装目录确实带有 app.asar，
    再把 asar 内部路径交给 Electron 自己去解析（它能读 asar）。
    """
    if exe_hint and cli_hint:
        return str(exe_hint), str(cli_hint)
    candidates = [Path(exe_hint)] if exe_hint else DSH_EXE_CANDIDATES
    for exe in candidates:
        if not exe.is_file():
            continue
        cli = exe.parent / DSH_CLI_JS_REL
        archive = exe.parent / "resources" / "app.asar"
        if cli.is_file() or archive.is_file():
            return str(exe), str(cli)
    return None


def _dotenv_key_value(cwd: Path | None = None) -> str:
    """从 .env 里取出 DEEPSEEK_API_KEY 的值。

    为什么需要它：`desktop_key_source()` 只回答「有没有 key」（用来决定走桌面
    还是 PATH 运行时），但**决定之后还得真的把 key 交给子进程**。
    之前只有 has_key 没有取值，于是选了桌面运行时、子进程却拿不到 key，
    报的是 `failed to apply loader entry credentials (dsh-credentials-local)`——
    看着像运行时坏了，其实是钥匙没递进去。
    """
    bases = [Path(cwd) if cwd else ROOT]
    bases.append(Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")))
    for base in bases:
        env_file = base / ".env"
        try:
            text = env_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() == "DEEPSEEK_API_KEY":
                val = value.strip().strip("'\"")
                if val:
                    return val
    return ""


def _dotenv_has_key(path: Path) -> bool:
    """.env 里是否声明了非空的 DEEPSEEK_API_KEY。

    DSH headless 的钥匙来源顺序是：启动环境 → <cwd>/.env → $DSH_HOME/.env，
    所以「环境变量为空」不等于「没有 key」——不查 .env 就会误判并退回老 CLI。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "DEEPSEEK_API_KEY" and value.strip().strip("'\""):
            return True
    return False


def desktop_key_source(cwd: Path | None = None) -> str:
    """桌面运行时的 headless 不读 GUI 登录态，只认环境变量与 .env。

    @returns key 的来源（便于在日志里说清为什么选了这条路），找不到返回空串。
    """
    if (os.environ.get("DEEPSEEK_API_KEY") or "").strip():
        return "环境变量"
    bases = [Path(cwd) if cwd else ROOT]
    bases.append(Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")))
    for base in bases:
        env_file = base / ".env"
        if _dotenv_has_key(env_file):
            return str(env_file)
    return ""


def dsh_invocation(args: argparse.Namespace) -> dict:
    """把「用哪份 dsh、走不走 --json、带什么环境」定型，便于 --dry-run 直接看。"""
    mode = (getattr(args, "dsh_mode", "auto") or "auto").lower()
    pair = None
    reason = ""
    key_src = desktop_key_source(getattr(args, "cwd", None))
    if mode in ("auto", "desktop"):
        pair = dsh_desktop_pair(getattr(args, "dsh_exe", ""), getattr(args, "dsh_cli_js", ""))
        if pair is None and mode == "desktop":
            raise RuntimeError("找不到 DeepSeek Harness 桌面运行时：用 --dsh-exe / --dsh-cli-js 指定")
        if pair is not None and mode == "auto" and not key_src:
            # 桌面 headless 不读 GUI 登录态；没有 key 时抢默认只会把能跑的 path 模式挤掉
            pair, reason = None, "桌面运行时装了，但没找到 DEEPSEEK_API_KEY（环境变量或 .env），改用 PATH 上的 dsh（它读 GUI 凭据）"
        elif pair is not None:
            reason = f"使用桌面运行时（0.2.x，支持 --json 事件流；key 来自{key_src}）"
    profile = getattr(args, "dsh_profile", "headless") or "headless"

    if pair:
        exe, cli = pair
        runtime = "desktop"
        # 桌面 0.2.x 的 headless 支持 --json；默认开，失败时 parse_output 会退回纯文本
        json_mode = (getattr(args, "dsh_json", "") or "on").lower() != "off"
        argv = [exe, "--expose-internals", cli, "--profile", profile]
        env = {"ELECTRON_RUN_AS_NODE": "1"}
        prompt_via = "stdin"
    else:
        dsh = getattr(args, "dsh_bin", "") or shutil.which("dsh") or "dsh"
        runtime = "path"
        reason = reason or "使用 PATH 上的 dsh（老 CLI 不认 --json，默认拿纯文本）"
        # PATH 上的老 CLI 不认 --json，默认关；要试就 --dsh-json on
        json_mode = (getattr(args, "dsh_json", "") or "off").lower() == "on"
        # 与其它 provider 一致走 cli_argv：能拆成 node / exe 直调就不套 cmd /c。
        # 之前这里硬编码 ["cmd","/c",dsh,...]，把 11-09 的 shim 直调修复整个绕过去了。
        argv = [*cli_argv(dsh), "--profile", profile]
        env = {}
        # 0.1.x 的 headless 只认位置参数，没有 stdin 支持
        prompt_via = "argv"

    if json_mode:
        argv.append("--json")
    # dsh headless 没有 --model；用 --patch 覆盖 profile 里的 agent-default-model。
    # 写进可隔离的 STATE_DIR，测试不会弄脏仓库。
    dsh_model = (os.environ.get("DEEPSEEK_MODEL") or "").strip()
    if dsh_model:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        patch = STATE_DIR / "dsh-model.patch.yml"
        content = (
            "- id: agent-default-model\n"
            "  config:\n"
            f"    model: {json.dumps(dsh_model, ensure_ascii=False)}\n"
        )
        # 并发 4 时四个 dsh 共用同一个 patch 文件：非原子写入会让另一个进程
        # 读到半截 YAML（Windows 上还直接报 sharing violation）。内容没变就
        # 不重写，变了就临时文件 + os.replace 原子替换。
        try:
            if not patch.is_file() or patch.read_text(encoding="utf-8") != content:
                tmp = patch.with_name(f"{patch.name}.{os.getpid()}.tmp")
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, patch)
        except OSError:
            # 写不了就让 dsh 用 profile 里的默认模型，而不是让整个任务崩掉
            print(f"[!] 写模型 patch 失败（{patch}），本次沿用 profile 默认模型")
            dsh_model = ""
        else:
            argv += ["--patch", str(patch)]
            reason += f"（模型 {dsh_model} 经临时 patch 覆盖）"
    permission = getattr(args, "dsh_permission", "") or ""
    if permission:
        env["DSH_PERMISSION_MODE"] = permission
    return {"argv": argv, "env": env, "runtime": runtime, "json": json_mode,
            "profile": profile, "reason": reason, "prompt_via": prompt_via}


def _generic_cfg(args: argparse.Namespace) -> dict:
    """generic provider 的配置。

    缓存到 args 上：一个桥进程可能连跑几百条任务，每条都重读磁盘没必要，
    而且中途改配置也不该让同一批任务用两套参数。要生效就重启桥。
    """
    cached = getattr(args, "generic", None)
    if isinstance(cached, dict) and cached:
        return cached
    cfg = generic_provider.load(getattr(args, "generic_id", "") or "")
    try:
        setattr(args, "generic", cfg)
    except AttributeError:  # 冻结的 Namespace（测试里偶尔会造）
        pass
    return cfg


def provider_argv(provider: str, prompt: str, args: argparse.Namespace,
                  no_tools: bool = False, resume_sid: str = "") -> list[str]:
    """构造 CLI 命令行。

    no_tools：这个任务是「只产出文本」的（典型是主 Agent 的拆解计划），
    必须把工具全关掉。原因不是省钱，是**正确性**：规划任务的期望输出是一段
    严格的 JSON，而带工具的 Agent 会先去 grep 代码库找线索，最后交回一坨
    「我搜到的文件内容」——平台解析不出计划，整条链路失败。

    resume_sid：要续传的 CLI 会话 id（同任务重试时平台随 claim 带回
    prev_session_id）。手动指定的 --claude-session 优先级更高。
    """
    """返回要执行的 argv。所有重活都在这里定型，便于 --dry-run 直接看。

    注意 dsh 的提示词怎么投递取决于运行时：桌面走 stdin（argv 里只有开关），
    PATH 上的 0.1.x 只认位置参数，只能把提示词接在 argv 末尾。
    """
    if provider == "echo":
        return [sys.executable, "-c", "import sys;print('[echo] ' + sys.stdin.read())"]
    if provider == "dsh":
        inv = dsh_invocation(args)
        return [*inv["argv"], prompt] if inv["prompt_via"] == "argv" else list(inv["argv"])
    if provider == "codebuddy":
        cb_target = args.cb_bin or _cb_bin()
        cb_low = cb_target.lower()
        if cb_low.endswith((".cmd", ".bat", ".exe")):
            head = cli_argv(cb_target)
        elif cb_low.endswith((".js", ".mjs", ".cjs")) or "." not in os.path.basename(cb_target):
            head = [_cli_node(), cb_target]
        else:
            head = [cb_target]
        return [
            *head,
            "-p", prompt,
            "--output-format", "json",
            "--tools", args.cb_tools,
            "--port", str(args.cb_port),
        ]
    if provider == "claude":
        # Claude Code headless：-p 一次性应答。
        #
        # 输出格式用 **stream-json** 而不是 json：
        #   json        → 只有末尾一条最终结果，中间过程（想了什么、调了哪个工具、
        #                 工具回了什么）全部丢失，前端只能显示「结论」。
        #   stream-json → 逐行 NDJSON，含 system/init、assistant(tool_use)、
        #                 user(tool_result)、assistant(text)、result —— 完整工作流，
        #                 正是「点开任务看执行进程」需要的。
        # --verbose 是 stream-json 的硬要求（不加会被 CLI 拒绝）。
        # 解析见 _parse_claude_stream，正文仍从末尾 result 取，与旧格式兼容。
        #
        # 白名单默认只读三件套 —— accept（平台侧硬过滤）与 --allowedTools
        # （CLI 侧白名单）必须一致，只给一边等于没给。
        # 选项在前、提示词永远最后：cmd /c 转发时末段参数最不容易被引号转义坑到。
        argv = [*cli_argv(_claude_bin(args)),
                "--output-format", "stream-json", "--verbose"]
        if no_tools:
            # claude 没有 --no-tools，用空白名单等价实现（白名单为空 = 什么都不许用）
            argv += ["--allowedTools", ""]
        elif (getattr(args, "claude_tools", "") or "").strip():
            argv += ["--allowedTools", str(args.claude_tools).strip()]
        claude_model = (getattr(args, "claude_model", "") or "").strip() \
            or (os.environ.get("ANTHROPIC_MODEL") or "").strip()
        if claude_model:
            argv += ["--model", claude_model]
        _mt = int(getattr(args, "max_turns", 0) or 0)
        if _mt > 0:
            # 轮次上限：实测中位 77 步、最长 133 步，尾部超长执行贡献了大部分
            # 缓存 token（133 步那次缓存 325 万）。限流能砍尾巴，但也可能截断
            # 正常任务，所以默认 0 不限，由运维按项目性质开。
            argv += ["--max-turns", str(_mt)]
        if (getattr(args, "claude_session", "") or "").strip():
            argv += ["--resume", str(args.claude_session).strip()]
        elif resume_sid:
            # 会话续传（重试/改派时平台带回的 prev_session_id）：
            # 接上原会话，前几次尝试已经探明的路径不必再摸一遍。
            argv += ["--resume", resume_sid]
        if getattr(args, "claude_dont_ask", True):
            # 无人值守权限收敛：--permission-prompts none 让所有需要人工批准的
            # 请求直接被拒（以 permission_denied 系统消息出现在事件流里），
            # 而不是挂在交互弹窗上等满超时 —— CLI 卡死的头号原因。
            # 旧版 CLI 不认识该参数：run_job 里检测到 unknown option 会自动
            # 摘掉重跑一次（claude_dont_ask 置 False 后不再加）。
            argv += ["--permission-prompts", "none"]
        argv += ["-p", prompt]
        return argv
    if provider == "pi":
        # pi 非交互：-p --mode json（逐事件 JSON，容错解析，见 _parse_pi_stream）。
        # --no-session 给一次性取证任务用：不在 ~/.pi 里留会话文件。
        #
        # 工具白名单必须显式给：pi 默认带 read/bash/edit/write 全套工具，
        # 收到平台那种长提示词（含「给出实际路径/命令」之类的话）就会自己去
        # 翻文件、跑命令、反复多轮 —— 实测同一句话短 prompt 1.5s 返回，
        # 完整桥 prompt 却挂 >120s（任务被平台判超时）。
        # 默认只读（read/grep/find/ls），与 accept=read 的档案一致；
        # 需要更大权限时用 --pi-tools 显式放开，像 --claude-tools 一样。
        argv = [*cli_argv(_pi_bin(args)), "-p", "--mode", "json"]
        if getattr(args, "pi_no_session", False):
            argv.append("--no-session")
        tools = str(getattr(args, "pi_tools", "") or "").strip()
        if no_tools:
            # 规划任务：pi 的 --no-tools 是正解（read/basg/edit/write 全关）
            argv.append("--no-tools")
        elif tools == "none":
            argv.append("--no-tools")
        elif tools:
            argv += ["--tools", tools]
        pi_model = (getattr(args, "pi_model", "") or "").strip() \
            or (os.environ.get("PI_MODEL") or "").strip()
        if pi_model:
            argv += ["--model", pi_model]
        argv.append(prompt)
        return argv
    if provider == "codex":
        # OpenAI Codex CLI 无头模式：codex exec --json。
        # stdout 是 JSONL 事件流（thread.started / item.* / turn.completed），
        # 进度流走 stderr —— 与 claude 的 stream-json 同构，解析见
        # _parse_codex_stream。--skip-git-repo-check 免掉「不在 git 仓库里」的
        # 拒绝（桥的工作目录不保证是仓库）。
        bin_ = _codex_bin(args)
        sandbox = (getattr(args, "codex_sandbox", "") or "").strip()
        if not sandbox:
            # 没显式指定时按 accept 边界推导：只读档案给 read-only，
            # 声明了 write/exec 才放开到 workspace-write（danger-full-access
            # 只该在容器里用，桥侧永不自动选它）。
            accept = {a.strip().lower() for a in str(getattr(args, "accept", "") or "").split(",")
                      if a.strip()}
            sandbox = "workspace-write" if accept & {"write", "exec"} else "read-only"
        if no_tools:
            # 规划任务：read-only 沙箱等价禁写；codex 没有 --no-tools。
            sandbox = "read-only"
        resume = (getattr(args, "codex_session", "") or "").strip() or resume_sid
        prefix = list(cli_argv(bin_))
        codex_model = (getattr(args, "codex_model", "") or "").strip() \
            or (os.environ.get("CODEX_MODEL") or "").strip()
        if codex_model:
            # codex 顶层 -c 覆盖 ~/.codex/config.toml；放在子命令前才生效
            prefix += ["-c", f"model={codex_model}"]
        if resume:
            # 续传走 exec resume 子命令：codex exec resume <SESSION_ID> [--json] "prompt"
            return [*prefix, "exec", "resume", resume,
                    "--json", "--skip-git-repo-check", "--sandbox", sandbox, prompt]
        return [*prefix, "exec", "--json", "--skip-git-repo-check",
                "--sandbox", sandbox, prompt]
    if provider == "gemini":
        # Gemini CLI 无头模式：-p --output-format stream-json。
        # 事件 init/message/tool_use/tool_result/error/result（官方支持），
        # 解析见 _parse_gemini_stream。续传 --resume <uuid>。
        bin_ = _gemini_bin(args)
        argv = [*cli_argv(bin_), "-p", "--output-format", "stream-json"]
        if no_tools:
            # 规划任务：plan 审批模式不执行工具，只产出计划文本。
            argv += ["--approval-mode", "plan"]
        else:
            approval = (getattr(args, "gemini_approval", "") or "").strip()
            if not approval:
                # 按 accept 边界推导审批模式：headless 下没有人点「允许」，
                # 权限弹窗 = 卡死，所以白名单必须在这里一次定死。
                accept = {a.strip().lower() for a in str(getattr(args, "accept", "") or "").split(",")
                          if a.strip()}
                approval = ("yolo" if "exec" in accept
                            else "auto_edit" if "write" in accept
                            else "default")
            argv += ["--approval-mode", approval]
        if (getattr(args, "gemini_model", "") or "").strip():
            argv += ["--model", str(args.gemini_model).strip()]
        resume = (getattr(args, "gemini_session", "") or "").strip() or resume_sid
        if resume:
            argv += ["--resume", resume]
        argv.append(prompt)
        return argv
    if provider == "generic":
        # 通用通道：命令全部来自 generic_providers.json，桥这边不猜。
        # 提示词投递方式（argv/stdin）由配置决定，argv 里不拼则返回纯命令。
        cfg = _generic_cfg(args)
        argv, _stdin = generic_provider.argv_for(cfg, prompt)
        if argv:
            argv = [*cli_argv(argv[0]), *argv[1:]]
        return argv
    raise ValueError(f"未知 provider: {provider}")


def clean_env() -> dict:
    """给子进程一个干净的环境。

    实测坑一：WorkBuddy 把自己的服务代理写进了 HTTP(S)_PROXY=http://127.0.0.1:29994，
    codebuddy CLI 内部 axios 在 setProxy 处直接抛
    `TypeError: Right-hand side of 'instanceof' is not callable`，
    连 --help 都跑不完。所以调外部 CLI 一律摘掉代理变量，走直连。

    实测坑二：桌面版打包的 `cli/dist` 里**只有 lite 产物**（`codebuddy-lite-wb.mjs`），
    没有 `dist/codebuddy.js`。入口靠 `CODEBUDDY_FORCE_LITE_WB_BUNDLE=1` 才会走那条分支；
    桌面版 spawn CLI 时会注入它，用户自己开 cmd 时没有，
    于是 `require('../dist/codebuddy')` 直接 MODULE_NOT_FOUND。
    桥必须自己补上，否则从一个干净的终端起桥，子进程必挂。
    """
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    env.setdefault("CODEBUDDY_FORCE_LITE_WB_BUNDLE", "1")
    return env


def _text_of(value) -> str:
    """把 CLI 给的「正文」统一成字符串。

    为什么需要这个：不同 provider/不同版本的正文形态并不一致 ——
    有时是纯字符串，有时是 Anthropic 风格的 content block 数组
    （`[{"type":"text","text":"..."}]`），有时整个是个 dict
    （`{"content":[{"type":"text","text":"..."}]}`）。

    早期解析器一律假设是字符串，于是遇到 dict 时 `str(dict)` 直接当正文存进任务，
    用户在平台里看到的就是 `{'content': [{'type': 'text', 'text': ...` 这种东西，
    主 Agent 的计划也因此「不可解析」。这里按结构逐层取证，取不到才退回原文。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        # 常见包装层：content / result / text / message
        for key in ("text", "content", "result", "message", "output"):
            if key in value:
                got = _text_of(value[key])
                if got.strip():
                    return got
        return ""
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            got = _text_of(item)
            if got.strip():
                parts.append(got)
        return "".join(parts)
    return str(value)


# ---- 用量提取（dsh / pi）----
# 这两家的事件 schema 没有公开文档，但 token 只会放在下面这几个容器键或平铺字段里。
# 命中才收，认不出就返回 None —— 平台侧 usage.normalize 做最终归一，绝不估算。
_USAGE_CONTAINER_KEYS = ("usage", "stats", "token_usage", "tokens", "usage_stats")
_TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "cached_input_tokens",
    "prompt_cache_hit_tokens", "cache_read_tokens", "cached_tokens",
    "promptTokenCount", "candidatesTokenCount", "totalTokenCount", "totalTokens",
    "inputTokens", "outputTokens",
)


def _usage_from_event(obj: dict) -> dict | None:
    """从一条 CLI 事件里认出用量字典；认不出返回 None（不猜、不编）。

    容器可能在顶层，也可能嵌在 message / data / event 里（pi 就藏在
    obj["message"]["usage"]）。逐层找，命中带 token 字段的那个就收。
    """
    if not isinstance(obj, dict):
        return None
    sources = [obj]
    for nest in ("message", "data", "event", "payload", "result"):
        inner = obj.get(nest)
        if isinstance(inner, dict):
            sources.append(inner)
    got: dict | None = None
    for src in sources:
        for key in _USAGE_CONTAINER_KEYS:
            payload = src.get(key)
            if isinstance(payload, dict) and any(k in payload for k in _TOKEN_FIELDS):
                got = dict(payload)
                break
        if got is not None:
            break
    if got is None:
        flat = {k: obj[k] for k in _TOKEN_FIELDS if k in obj}
        if flat:
            got = flat
    if got is None:
        return None
    for key in ("cost_usd", "total_cost_usd", "cost"):
        if obj.get(key) is not None:
            got.setdefault("cost_usd", obj[key])
            break
    return got


# pi 的单轮用量字段（实测 ~/.pi/agent/sessions/*.jsonl 里的 message.usage）：
#   input / output / cacheRead / cacheWrite / totalTokens / cost.total
# 口径与 Anthropic 一致：input **不含** cacheRead，所以映射到
# cache_read_input_tokens，让平台 usage.normalize 把缓存读加回 total。
# totalTokens 是「单轮」，累加后绝不能透传（normalize 会优先信它，把总数压小）。
_PI_USAGE_MAP = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_input_tokens",
    "cacheWrite": "cache_creation_input_tokens",
}


def _pi_usage_from_message(msg: dict) -> dict | None:
    """把 pi 一条 assistant message 的 usage 转成平台口径。"""
    if not isinstance(msg, dict):
        return None
    raw = msg.get("usage")
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for src, dst in _PI_USAGE_MAP.items():
        if isinstance(raw.get(src), (int, float)):
            out[dst] = raw[src]
    if not out:
        return None
    cost = raw.get("cost")
    if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)):
        out["cost_usd"] = cost["total"]
    return out


def _merge_usage(acc: dict, one: dict) -> dict:
    """pi 每条 assistant message 各报一轮用量，任务总量要累加。

    不累加 total_tokens：normalize 会按「分项之和 + 缓存」重算，
    透传单轮 total 只会把总数压小。
    """
    for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens", "prompt_tokens", "completion_tokens",
                "cache_read_tokens", "cached_input_tokens"):
        if isinstance(one.get(key), (int, float)):
            acc[key] = float(acc.get(key, 0)) + float(one[key])
    if isinstance(one.get("cost_usd"), (int, float)):
        acc["cost_usd"] = float(acc.get("cost_usd", 0)) + float(one["cost_usd"])
    return acc


def _absorb_usage(meta: dict, obj: dict) -> None:
    """把一条事件里的用量 / 模型名收进 meta（取最后一条，累计值通常在收尾事件）。

    meta 会原样作为回报的 data，平台 usage.from_result 依次查
    data.usage / data.token_usage / data 本身，所以放 data.usage 优先级最高。
    """
    u = _usage_from_event(obj)
    if u:
        meta["usage"] = u
    hint = obj.get("model") or obj.get("model_name") or obj.get("modelName")
    if isinstance(hint, str) and hint.strip():
        meta["model"] = hint.strip()


def _parse_dsh_stream(stdout: str) -> tuple[str, dict]:
    """解析 headless 的 NDJSON 事件流：final.text 是正文，另带会话/工具/收敛原因。"""
    events = 0
    texts: list[str] = []
    final = ""
    meta: dict = {"tool_calls": 0}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        events += 1
        _absorb_usage(meta, obj)
        kind = obj.get("type")
        if kind == "session":
            meta["session_id"] = obj.get("sessionId")
        elif kind == "text":
            texts.append(_text_of(obj.get("text")))
        elif kind == "final":
            final = _text_of(obj.get("text")) or final
        elif kind == "error":
            meta["error"] = str(obj.get("message") or "")
        elif kind == "tool_call":
            meta["tool_calls"] = int(meta.get("tool_calls") or 0) + 1
        elif kind == "status" and obj.get("phase") == "turn_end":
            meta["turn_reason"] = obj.get("reason")
    if events == 0:
        # 老 CLI 不认 --json、或直接打了一行错误：退回纯文本，别把输出吞掉
        return stdout.strip(), {}
    body = (final or "".join(texts)).strip()
    meta["events"] = events
    return body, {k: v for k, v in meta.items() if v is not None}


def _parse_claude_json(text: str) -> tuple[str, dict]:
    """claude -p --output-format json：末尾一条 JSON 对象，正文在 result 字段。

    与 codebuddy 的解析同构但字段不同（claude 带 subtype/is_error/total_cost_usd）。
    解析不出 JSON 时退回原文 —— 宁可上报原始输出，也不吞掉内容。
    """
    obj = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            obj = parsed
            break
    if not isinstance(obj, dict):
        return text, {}
    body = _text_of(obj.get("result"))
    meta: dict = {
        "session_id": obj.get("session_id"),
        "is_error": bool(obj.get("is_error")),
        "num_turns": obj.get("num_turns"),
        "duration_ms": obj.get("duration_ms"),
        "cost_usd": obj.get("total_cost_usd"),
        "subtype": obj.get("subtype"),
    }
    # subtype 非 success 且没有正文：把原因带上，别返回一个空成功
    if meta["subtype"] and meta["subtype"] != "success" and not body:
        meta["error"] = f"claude {meta['subtype']}"
    return str(body), {k: v for k, v in meta.items() if v not in (None, "", False)}


def _clip(s, limit: int) -> str:
    """按字符截断并标注省略了多少 —— 前端要能看出「这里被剪过」而不是以为就这么多。"""
    t = str(s or "").strip()
    if len(t) <= limit:
        return t
    return t[:limit] + f"…（另有 {len(t) - limit} 字未显示）"


def summarize_steps(raw_text: str, provider: str) -> list[dict]:
    """把 CLI 事件流压成「可渲染、可折叠、可追溯」的步骤序列。

    为什么要有这一步
    ----------------
    前端要展示的「执行进程」不是 CLI 的原始输出：claude 的 stream-json 一次能吐
    几十上百条事件，工具结果动辄几百 KB；把原文塞进数据库再丢给浏览器，
    库会胀、页面会卡，而且 90% 是噪音。

    所以在这里做一次**有损但够用**的归并，只保留五类：
      init    起手（模型、可用工具）—— 回答「它拿什么武器上场」
      tool    工具调用（名字 + 入参摘要）—— 回答「它做了什么」
      result  工具结果（截断）—— 回答「拿回了什么」
      text    模型正文（截断）—— 回答「它据此得出了什么」
      done    收尾（用量、耗时）—— 回答「花了多少」

    每条都保留 `i`（原始事件序号），点开步骤时能对上原始流，满足「可追溯」。

    不同 provider 的事件 schema 不一样，这里按 provider 分派；
    认不出的 provider / 解析不出事件，返回空数组 —— 前端据此显示
    「该终端不提供过程事件」，而不是编一段假的时间线。
    """
    if not raw_text:
        return []
    steps: list[dict] = []
    seq = 0

    for line in raw_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        seq += 1
        kind = ev.get("type")

        if provider == "claude":
            if kind == "system" and ev.get("subtype") == "init":
                steps.append({
                    "i": seq, "t": "init",
                    "model": str(ev.get("model") or ""),
                    "tools": [str(x) for x in (ev.get("tools") or [])][:24],
                })
            elif kind == "assistant":
                for c in ((ev.get("message") or {}).get("content") or []):
                    ct = c.get("type") if isinstance(c, dict) else None
                    if ct == "tool_use":
                        steps.append({
                            "i": seq, "t": "tool",
                            "name": str(c.get("name") or "?"),
                            "input": _clip(json.dumps(c.get("input") or {}, ensure_ascii=False), 400),
                        })
                    elif ct == "text":
                        txt = _clip(c.get("text"), 1200)
                        if txt:
                            steps.append({"i": seq, "t": "text", "text": txt})
            elif kind == "user":
                for c in ((ev.get("message") or {}).get("content") or []):
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        body = c.get("content")
                        if isinstance(body, list):
                            body = " ".join(
                                str(x.get("text") or "") for x in body if isinstance(x, dict)
                            )
                        steps.append({"i": seq, "t": "result", "text": _clip(body, 800)})
            elif kind == "result":
                steps.append({
                    "i": seq, "t": "done",
                    "usage": ev.get("usage") or {},
                    "cost": ev.get("total_cost_usd"),
                    "turns": ev.get("num_turns"),
                })

        elif provider == "dsh":
            # dsh 的 --json 事件流字段名随版本变，只认最稳定的几种形态
            etype = str(ev.get("type") or ev.get("event") or "")
            name = str(ev.get("name") or ev.get("tool") or "")
            if "tool" in etype and name:
                steps.append({"i": seq, "t": "tool", "name": name,
                              "input": _clip(json.dumps(ev.get("input") or {}, ensure_ascii=False), 400)})
            elif etype in ("message", "text", "assistant"):
                txt = _clip(_text_of(ev.get("text") or ev.get("content")), 1200)
                if txt:
                    steps.append({"i": seq, "t": "text", "text": txt})

        elif provider == "codex":
            # codex exec --json：item.* 事件承载动作，thread.started 起手，
            # turn.completed 收尾 —— 与 claude 的五类步骤对齐。
            if kind == "thread.started":
                steps.append({"i": seq, "t": "init", "model": str(ev.get("model") or "")})
            elif kind in ("item.completed", "item.started") and isinstance(ev.get("item"), dict):
                item = ev["item"]
                itype = str(item.get("type") or "")
                if itype == "command_execution":
                    steps.append({"i": seq, "t": "tool", "name": "bash",
                                  "input": _clip(str(item.get("command") or ""), 400),
                                  "exit_code": item.get("exit_code")})
                elif itype == "file_change":
                    steps.append({"i": seq, "t": "tool", "name": "file_change",
                                  "input": _clip(json.dumps(item.get("changes") or item, ensure_ascii=False), 400)})
                elif itype == "mcp_tool_call":
                    steps.append({"i": seq, "t": "tool", "name": str(item.get("tool") or "mcp"),
                                  "input": _clip(json.dumps(item.get("arguments") or {}, ensure_ascii=False), 400)})
                elif itype == "agent_message":
                    txt = _clip(_text_of(item.get("text")), 1200)
                    if txt and kind == "item.completed":
                        steps.append({"i": seq, "t": "text", "text": txt})
                elif itype == "error":
                    steps.append({"i": seq, "t": "text", "text": _clip(str(item.get("message") or "error"), 400)})
            elif kind == "turn.completed":
                steps.append({"i": seq, "t": "done", "usage": ev.get("usage") or {}})

        elif provider == "gemini":
            # gemini stream-json：init/message/tool_use/tool_result/result。
            if kind == "init":
                steps.append({"i": seq, "t": "init", "model": str(ev.get("model") or ""),
                              "tools": [str(x) for x in (ev.get("tools") or [])][:24]})
            elif kind == "tool_use":
                steps.append({"i": seq, "t": "tool", "name": str(ev.get("name") or ev.get("tool") or "?"),
                              "input": _clip(json.dumps(ev.get("args") or ev.get("input") or {},
                                                        ensure_ascii=False), 400)})
            elif kind == "tool_result":
                steps.append({"i": seq, "t": "result", "text": _clip(
                    _text_of(ev.get("output") or ev.get("result") or ev.get("content")), 800)})
            elif kind == "message":
                txt = _clip(_text_of(ev.get("content") or ev.get("text")), 1200)
                if txt:
                    steps.append({"i": seq, "t": "text", "text": txt})
            elif kind == "result":
                steps.append({"i": seq, "t": "done", "usage": ev.get("stats") or {}})

        else:
            # 其它 provider（dsh / pi / 以后新加的）：事件 schema 没有公开文档，
            # 但「用量」这件事各家只会放在这几个键上。认得出就补一条收尾步骤，
            # 认不出就跳过 —— 不猜、不编，平台那边自然会显示「未上报」。
            #
            # 为什么统一记成 t="done"：平台的用量提取（backend/usage.py）
            # 只认「最后一条收尾步骤」，多造一种形状就得在两边同时改，
            # 迟早漂移成两套口径。
            for key, out_key in (("usage", "usage"), ("stats", "stats"),
                                 ("token_usage", "usage"), ("tokens", "usage")):
                payload = ev.get(key)
                if isinstance(payload, dict) and payload:
                    steps.append({
                        "i": seq, "t": "done", out_key: payload,
                        "cost": ev.get("total_cost_usd") or ev.get("cost_usd"),
                    })
                    break

    # 统一收尾：把字节被劈开的残渣（\ufffd / surrogate）收成 …，
    # 既让人看得懂"此处有截断"，也避免带 surrogate 的字符串把上报 json 打挂。
    for st in steps:
        for key in ("text", "input", "title"):
            if isinstance(st.get(key), str):
                st[key] = _sanitize_text(st[key])
    return steps


def _parse_claude_stream(text: str) -> tuple[str, dict]:
    """claude --output-format stream-json：逐行 NDJSON，最后一条 result 带正文。

    与 _parse_claude_json 的区别：那个只认末尾单条 JSON；这里兼容整段事件流，
    并把过程压成 steps 一起返回，供「Agent 工作流详情」渲染。
    两者对「正文 / 元信息」的取法保持一致，避免同一个任务换格式后统计口径变了。
    """
    final_obj = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("type") == "result":
            final_obj = parsed
            break

    steps = summarize_steps(text, "claude")

    if not isinstance(final_obj, dict):
        # 没有 result 事件：可能中途被杀 / 版本差异。有 steps 就仍把过程交上去，
        # 正文退回原文（不做二次猜测）。
        if steps:
            return text, {"steps": steps, "stream_events": len(steps)}
        return _parse_claude_json(text)

    body = _text_of(final_obj.get("result"))
    meta: dict = {
        "session_id": final_obj.get("session_id"),
        "is_error": bool(final_obj.get("is_error")),
        "num_turns": final_obj.get("num_turns"),
        "duration_ms": final_obj.get("duration_ms"),
        "cost_usd": final_obj.get("total_cost_usd"),
        "subtype": final_obj.get("subtype"),
        "steps": steps,
    }
    if meta["subtype"] and meta["subtype"] != "success" and not body:
        meta["error"] = f"claude {meta['subtype']}"
    return str(body), {k: v for k, v in meta.items() if v not in (None, "", False)}


def _parse_pi_stream(text: str) -> tuple[str, dict]:
    """pi -p --mode json 的输出：逐行 JSON 事件，容错解析。

    pi 的事件 schema 在本机无法查到官方文档（GitHub 拉取失败），所以这里
    只做**保守**提取：result 字段 / assistant 消息文本，其它一律退回原文。
    宁可把事件流原样交上去让审查员看，也不猜错内容当成结论。

    用量另算：pi 把每条 assistant message 的 usage 藏在 message.usage 里，
    字段是 input/output/cacheRead/cacheWrite，且是**单轮**，要逐条累加。
    """
    texts: list[str] = []
    final = ""
    meta: dict = {}
    usage_acc: dict = {}
    events = 0
    for line in text.splitlines():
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
        _absorb_usage(meta, obj)
        kind = str(obj.get("type") or "")
        sid = obj.get("sessionId") or obj.get("session_id") or (obj.get("id") if kind == "session" else None)
        if sid:
            meta["session_id"] = sid
        if kind == "result" or "result" in obj:
            final = _text_of(obj.get("result")) or final
            if obj.get("stopReason"):
                meta["stop_reason"] = obj.get("stopReason")
        msg = obj.get("message")
        if isinstance(msg, dict):
            if msg.get("role") == "assistant":
                got = _text_of(msg.get("content"))
                if got.strip():
                    texts.append(got)
            one = _pi_usage_from_message(msg)
            if one:
                _merge_usage(usage_acc, one)
            model_hint = msg.get("model")
            if isinstance(model_hint, str) and model_hint.strip():
                meta["model"] = model_hint.strip()
        if kind == "error" or obj.get("error"):
            meta["error"] = str(obj.get("error") or obj.get("message") or "未知错误")
        if kind in ("tool_call", "tool_execution"):
            meta["tool_calls"] = int(meta.get("tool_calls") or 0) + 1
    if events == 0:
        return text, {}
    if usage_acc:
        meta["usage"] = usage_acc
    body = (final or "".join(texts)).strip()
    return body, {k: v for k, v in meta.items() if v not in (None, "")}


def _codex_error_text(stdout: str) -> str:
    """从 codex 的 JSONL 事件流里**只**挑结构化错误。

    与 _pi_error_text / _claude_error_text 同一条纪律：事件流里有 system
    提示与历史消息，扫全文必误判；只认 turn.failed / type=error 的字段。
    """
    bits: list[str] = []
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or "")
        if kind == "turn.failed":
            err = obj.get("error")
            if isinstance(err, dict):
                bits.append(str(err.get("message") or ""))
            elif err:
                bits.append(str(err))
        elif kind == "error":
            bits.append(str(obj.get("message") or obj.get("error") or ""))
        item = obj.get("item")
        if isinstance(item, dict) and item.get("type") == "error":
            bits.append(str(item.get("message") or ""))
    return "\n".join(b for b in bits if b.strip())


def _parse_codex_stream(text: str) -> tuple[str, dict]:
    """codex exec --json：stdout JSONL 事件流。

    正文取 agent_message（最后一条优先拼全部）；会话 id 在 thread.started 的
    thread_id；用量在 turn.completed 的 usage。认不出的行一律跳过 ——
    codex 的 item 类型还在扩（web_search / todo_list …），不能因为新类型
    就把整次执行判失败。
    """
    texts: list[str] = []
    meta: dict = {}
    events = 0
    for line in text.splitlines():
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
        kind = str(obj.get("type") or "")
        if kind == "thread.started":
            sid = obj.get("thread_id") or obj.get("session_id") or obj.get("threadId")
            if sid:
                meta["session_id"] = sid
        elif kind == "item.completed" or kind == "item.started":
            item = obj.get("item")
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype == "agent_message":
                got = _text_of(item.get("text"))
                if got.strip():
                    texts.append(got)
            elif itype == "command_execution":
                meta["commands"] = int(meta.get("commands") or 0) + 1
                if str(item.get("exit_code")) not in ("", "0", "None"):
                    meta["command_errors"] = int(meta.get("command_errors") or 0) + 1
            elif itype == "file_change":
                meta["file_changes"] = int(meta.get("file_changes") or 0) + 1
            elif itype == "error":
                meta["error"] = str(item.get("message") or "未知错误")
        elif kind == "turn.completed":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                meta["usage"] = usage
        elif kind == "turn.failed":
            err = obj.get("error")
            meta["error"] = (err.get("message") if isinstance(err, dict) else str(err)) or "turn failed"
        elif kind == "error":
            meta["error"] = str(obj.get("message") or obj.get("error") or "未知错误")
    if events == 0:
        return text, {}
    body = "\n\n".join(texts).strip()
    return body, {k: v for k, v in meta.items() if v not in (None, "")}


def _gemini_error_text(stdout: str) -> str:
    """从 gemini 的 stream-json 事件流里**只**挑结构化错误（纪律同上）。"""
    bits: list[str] = []
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or "")
        if kind == "error":
            bits.append(str(obj.get("message") or obj.get("error") or obj.get("content") or ""))
        elif kind == "result" and obj.get("error"):
            bits.append(str(obj.get("error") or ""))
    return "\n".join(b for b in bits if b.strip())


def _parse_gemini_stream(text: str) -> tuple[str, dict]:
    """gemini -p --output-format stream-json：逐行 JSON 事件，保守提取。

    gemini 的事件字段名同样随版本漂移（官方文档只有类型名 init/message/
    tool_use/tool_result/error/result），所以与 _parse_pi_stream 同一策略：
    result / message 取正文，其它一律退回原文，绝不猜。
    """
    texts: list[str] = []
    final = ""
    meta: dict = {}
    events = 0
    for line in text.splitlines():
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
        kind = str(obj.get("type") or "")
        sid = obj.get("sessionId") or obj.get("session_id") or obj.get("session-id")
        if sid and not meta.get("session_id"):
            meta["session_id"] = sid
        if kind == "result":
            final = _text_of(obj.get("result") or obj.get("response")) or final
            if obj.get("stats") and isinstance(obj.get("stats"), dict):
                meta["stats"] = obj["stats"]
        elif kind == "message":
            got = _text_of(obj.get("content") or obj.get("text"))
            if got.strip():
                texts.append(got)
        elif kind == "tool_use":
            meta["tool_calls"] = int(meta.get("tool_calls") or 0) + 1
        elif kind == "error" or obj.get("error"):
            meta["error"] = str(obj.get("message") or obj.get("error") or "未知错误")
    if events == 0:
        return text, {}
    body = (final or "\n".join(texts)).strip()
    return body, {k: v for k, v in meta.items() if v not in (None, "")}


def parse_output(provider: str, stdout: str, json_mode: bool = False,
                 cfg: dict | None = None) -> tuple[str, dict]:
    """把 CLI 的原始输出变成 (正文, 附加数据)。

    cfg 只给 generic 用：正文怎么取取决于配置里的 output / text_path，
    没有配置就退化成「整段当正文」，绝不交空字符串。
    """
    text = stdout.strip()
    if provider == "generic":
        return generic_provider.extract_body(cfg or {}, stdout)
    if provider == "codebuddy":
        # --output-format json 会打印一条 JSON，正文在 result 字段
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            body = _text_of(obj.get("result") or obj.get("text"))
            meta = {
                "session_id": obj.get("session_id"),
                "is_error": bool(obj.get("is_error")),
                "num_turns": obj.get("num_turns"),
                "duration_ms": obj.get("duration_ms"),
            }
            return str(body), meta
    if provider == "dsh" and json_mode:
        return _parse_dsh_stream(stdout)
    if provider == "claude":
        # 走 stream-json（见 cli_argv）：正文取末尾 result，过程压成 steps。
        # 若哪天退回 --output-format json，_parse_claude_stream 内部会回落到
        # _parse_claude_json，正文口径不变，只是没有 steps。
        return _parse_claude_stream(text)
    if provider == "pi":
        return _parse_pi_stream(text)
    if provider == "codex":
        return _parse_codex_stream(text)
    if provider == "gemini":
        return _parse_gemini_stream(text)
    return text, {}


_ACTIVE_EXECS: dict[str, str] = {}   # execution_id -> execution_id（同一进程内所有在飞执行）
_ACTIVE_LOCK = threading.Lock()

# 正在跑的 CLI 子进程集合 + 全局停机信号：Ctrl+C 时先把子进程树收掉，
# 否则 pool.shutdown(wait=True) 会等到 CLI 自己结束（最长 --timeout 7200s），
# 用户看到的就是「按了 Ctrl+C 却退不出去」。
_ACTIVE_PROCS: set = set()
_PROCS_LOCK = threading.Lock()
_SHUTDOWN = threading.Event()


class _Heartbeat(threading.Thread):
    """任务执行期间续心跳：平台 60s 收不到心跳就把 Worker 判离线。

    心跳同时承担**任务租约续期**：payload 带 inflight_ids，平台对属于本
    Worker 的 Running 执行顺延 lease_until。没有这层续约，CLI 跑超过
    task_timeout 的任务会被 Supervisor 当失联回收。

    并发正确性（2026-12-09 修）
    --------------------------
    以前每个任务各起一个心跳线程，payload 里**不带 inflight**，而平台侧
    `workers.heartbeat()` 会无条件 `inflight = int(payload.inflight or 0)` ——
    于是并发 4 时，每个心跳都把 inflight 刷回 0，负载指标永远是 0。
    现在所有在飞执行登记到进程级 `_ACTIVE_EXECS`，每条心跳上报**全量**
    inflight 与 inflight_ids，任一任务的心跳都能把同伴的租约一起续上。
    """

    def __init__(self, base: str, worker_id: str, every: float = 20.0,
                 max_concurrency: int = 0, execution_id: str = ""):
        super().__init__(daemon=True)
        self.base = base
        self.worker_id = worker_id
        self.every = max(5.0, float(every))
        # 心跳里带上并发上限，平台据此校准 workers.meta。
        # 不带的话，桥用 --concurrency 3 起了，平台那边上限还停在首次注册的 1 ——
        # 桥愿意并行，平台只放行一个，后面的步骤只能排队到超时。
        self.max_concurrency = int(max_concurrency or 0)
        self.execution_id = str(execution_id or "")
        self._stop = threading.Event()

    def run(self) -> None:
        payload: dict = {}
        if self.max_concurrency:
            payload["max_concurrency"] = self.max_concurrency
        if self.execution_id:
            with _ACTIVE_LOCK:
                _ACTIVE_EXECS[self.execution_id] = self.execution_id
            payload["inflight_ids"] = [self.execution_id]
        try:
            while not self._stop.wait(self.every):
                with _ACTIVE_LOCK:
                    ids = list(_ACTIVE_EXECS.values())
                payload["inflight"] = len(ids)
                payload["inflight_ids"] = ids
                try:
                    api(self.base, f"/api/workers/{self.worker_id}/heartbeat",
                        payload, timeout=10)
                except Exception:  # noqa: BLE001 - 心跳失败不该打断任务
                    pass
        finally:
            if self.execution_id:
                with _ACTIVE_LOCK:
                    _ACTIVE_EXECS.pop(self.execution_id, None)

    def stop(self) -> None:
        self._stop.set()
        if self.execution_id:
            with _ACTIVE_LOCK:
                _ACTIVE_EXECS.pop(self.execution_id, None)


# 这些 provider 的无头模式会持续往 stdout 吐事件行 —— 才有「静默判死」的信号可言。
# codebuddy（--output-format json 一次性输出）与 echo 不在此列，只受总超时约束。
STREAM_PROVIDERS = {"dsh", "claude", "pi", "codex", "gemini"}


_BROKEN_TEXT = re.compile(r"[\ud800-\udfff\ufffd]+")


def _sanitize_text(text: str) -> str:
    """把解码残渣收成可读的省略号。

    来源有二：agent 用 `head -c N` / `cut -c` 按**字节**截取网页内容，正好
    切在多字节字符中间（实测「認證方式」的「式」E5 BC 8F 只剩 E5）；
    以及历史数据里 errors="replace" 留下的 \ufffd。

    字节已经丢了，无法还原，但至少不要给用户看一排方块 —— 统一显示成 …，
    告诉人"此处有截断"。surrogate 必须清掉：带 surrogate 的字符串
    json.dumps/encode 会直接抛错，能把整个上报打挂。
    """
    if not text:
        return text
    return _BROKEN_TEXT.sub("…", text)


def _decode_cli_line(raw: bytes) -> str:
    """子进程输出解码。

    多数 CLI 是 UTF-8，但 Windows 上经 WSL/GBK 跑出来的程序会吐 **UTF-16LE**
    （每个字符后面跟一个 \x00）。以前用 text=True + encoding="utf-8" + replace 硬解，
    WSL 的报错就成了一片 `l\ufffd\u029e g\ufffd...`，连「服务没起来」都读不出来。
    2026-11-16 实测：pi 的 bash 走进 WSL 失败，整段输出不可读、还被判成功。
    """
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw and raw.count(b"\x00") > len(raw) // 3:
        try:
            return raw.decode("utf-16-le", errors="replace")
        except (UnicodeDecodeError, LookupError):
            pass
    # 不用 errors="replace"：那会把「被 head -c 从中间劈开的多字节字符」
    # 变成不可逆的 \ufffd，连"这里截断过"都看不出来。surrogateescape
    # 保留原始字节，交给 _sanitize_text 统一收尾（见下）。
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="surrogateescape")


def _spawn_collect(argv: list[str], input_text: str | None, env: dict, cwd,
                   hard_timeout: float, idle_timeout: float) -> tuple[str, str, int, str]:
    """跑子进程并收集输出，带「静默判死」看门狗。

    为什么不用 subprocess.run(timeout=)：那个只会傻等总超时一刀切。
    事件流 provider 正常干活时 stdout 一直有事件行 —— 真正的挂死是**没输出**：
    卡在权限确认弹窗、等一个永远连不上的网络。所以按「最后一条输出行」计时：
      - idle_timeout：N 秒无任何输出 → kill（静默判死）
      - hard_timeout：总上限兜底（对不产事件流的 provider 只有这一条）

    stdin 处理沿用 run_job 时代踩过的坑：不给输入就必须显式 DEVNULL，
    否则 pi / claude 在非交互模式下还读着 stdin 等 EOF，进程永远不退。

    返回 (stdout, stderr, returncode, timeout_kind)，kind 取 "" / "idle" / "hard"。
    """
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # 不用 text=True：编码要逐行判断（UTF-16 混在 UTF-8 里），
        # 交给 _decode_cli_line 处理，否则 WSL/GBK 的输出全是乱码。
        env=env,
        cwd=str(cwd) if cwd else None,
        # 桥常以无窗口方式运行；不隐藏的话每跑一个 CLI 就在用户屏幕上闪一个黑框。
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=(os.name != "nt"),
    )
    out_lines: list[str] = []
    err_lines: list[str] = []
    lock = threading.Lock()
    last_event = time.monotonic()
    with _PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)
    # 输出总量上限：渗透工具的原始 dump 动辄几十上百 MB，以前全部堆在内存里，
    # 一次大输出就能把整个桥进程 OOM 掉（连带同进程其它并发任务一起死）。
    # 超限后只保留首 2MB 与滚动尾部，但**继续排空管道**（不能让子进程写阻塞）。
    max_bytes = 24 * 1024 * 1024
    kept_bytes = {"n": 0}

    def _pump(pipe, sink: list[str]) -> None:
        nonlocal last_event
        for raw in iter(pipe.readline, b""):
            with lock:
                kept_bytes["n"] += len(raw)
                if kept_bytes["n"] <= max_bytes or len(sink) < 200:
                    sink.append(_decode_cli_line(raw))
                elif sink:
                    # 尾部覆盖：保留最近的内容，前面的大块直接丢
                    sink[-1] = _decode_cli_line(raw)
                last_event = time.monotonic()
        try:
            pipe.close()
        except OSError:
            pass

    # 先启动 stdout/stderr 读线程再写 stdin，避免大提示词写满 OS 管道缓冲时子进程先写 stdout 导致死锁
    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out_lines), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_lines), daemon=True),
    ]
    for t in readers:
        t.start()

    if input_text is not None:
        def _feed_stdin() -> None:
            try:
                proc.stdin.write(input_text.encode("utf-8"))
                proc.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        threading.Thread(target=_feed_stdin, daemon=True).start()

    deadline = time.monotonic() + max(5.0, float(hard_timeout))
    kind = ""
    while proc.poll() is None:
        time.sleep(0.25)
        with lock:
            quiet = time.monotonic() - last_event
        if idle_timeout and quiet >= idle_timeout:
            kind = "idle"
            break
        if time.monotonic() >= deadline:
            kind = "hard"
            break
        if _SHUTDOWN.is_set():
            kind = "hard"
            break
    if kind:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - kill 后仍不退的极端情况
        pass
    for t in readers:
        t.join(timeout=3)
    with _PROCS_LOCK:
        _ACTIVE_PROCS.discard(proc)
    return "".join(out_lines), "".join(err_lines), proc.returncode or 0, kind


def _redact_prompt_for_report(text: str, limit: int = 8000) -> str:
    """把最终 prompt 回报给平台前的脱敏 + 截断。

    为什么必须脱敏：prompt 里带项目凭据、MCP token、Authorization 头，而落库后
    会在「集合会话」气泡里显示 —— 原样回报等于把密钥摊在界面上。
    遮蔽规则保守：宁可多遮几个 benign 字段，也不漏一个真 token。
    """
    s = str(text or "")
    patterns = [
        (re.compile(r"(?i)(authorization\s*[:：]\s*bearer\s+)[\w\-./+=]+"), r"\1[REDACTED]"),
        (re.compile(r"(?i)(api[_-]?key\s*[:=：]\s*)[\"']?[\w\-]{8,}[\"']?"), r"\1[REDACTED]"),
        (re.compile(r"(?i)(token\s*[:=：]\s*)[\"']?[\w\-./+=]{8,}[\"']?"), r"\1[REDACTED]"),
        (re.compile(r"(?i)(password\s*[:=：]\s*)[\"']?[^\s,;}\"']{4,}[\"']?"), r"\1[REDACTED]"),
        (re.compile(r"(sk-[A-Za-z0-9_\-]{12,})"), "[REDACTED]"),
    ]
    for pat, repl in patterns:
        s = pat.sub(repl, s)
    if len(s) > limit:
        s = s[:limit] + "\n…（prompt 过长已截断，完整内容仍在发给 Agent 的原请求里）"
    return s


def run_job(job: dict, provider: str, args: argparse.Namespace,
            base: str = "", worker_id: str = "") -> dict:
    prompt_info = build_prompt(job, base)
    prompt = prompt_info["text"]
    started = time.perf_counter()
    meta: dict = {"provider": provider}
    # 二期：把「Agent 实际收到的 prompt 原文」脱敏后随回报送给平台落库。
    # 只放 meta，不改 output（output 是 agent 的回话正文，两者不能混）。
    meta["prompt_sent"] = _redact_prompt_for_report(prompt)
    # 上下文压缩统计随回报走：过去只有命令行超长时的 prompt_clipped 一个布尔，
    # 平台不落库，事后无法统计。统一口径后由 engine 写进 executions.meta。
    meta.update(prompt_info.get("context_stats") or {})
    if prompt_info.get("lane"):
        meta["lane"] = prompt_info["lane"]
        meta["role"] = prompt_info.get("role") or ""
    extra_env: dict = {}
    stdin_text: str | None = None
    # generic 可以在配置里指定自己的工作目录（有些 CLI 必须在仓库根才认配置）
    workdir = args.cwd or ROOT
    # 平台下发的项目工作目录优先：执行者写脚本/证据都落这里，
    # 不再把 t1.py、evidence_*.html 扔进代码仓库根目录。
    job_ws = str((job.get("project") or {}).get("workspace") or "").strip()
    if job_ws:
        try:
            Path(job_ws).mkdir(parents=True, exist_ok=True)
            workdir = Path(job_ws)
        except OSError:
            workdir = args.cwd or ROOT
    # 会话续传：重试/改派（attempt>1）时接上该任务上次执行留下的 CLI 会话
    # （平台从 executions.meta 里找出来随 claim 带回）。首跑与 --session-mode off
    # 都不从零以外的会话开始 —— 干净上下文执行是刻意保留的默认。
    attempt = int(job.get("attempt") or 1)
    resume_sid = ""
    if str(getattr(args, "session_mode", "retry") or "") == "retry" and attempt > 1:
        resume_sid = str(job.get("prev_session_id") or "")

    try:
        if provider == "dsh":
            inv = dsh_invocation(args)
            # 桌面版走 stdin，老 CLI 只认位置参数：按运行时决定提示词怎么投
            argv = [*inv["argv"], prompt] if inv["prompt_via"] == "argv" else list(inv["argv"])
            extra_env = inv["env"]
            # 桌面 headless 不读 GUI 登录态，只认环境变量 / .env。
            # 环境里没有就得把 .env 的值**真塞进子进程**，否则它拿不到钥匙，
            # 报成 credentials 加载失败（很像运行时坏了，其实是没递 key）。
            if inv["runtime"] == "desktop" and not (clean_env().get("DEEPSEEK_API_KEY") or "").strip():
                # cwd 现在是项目工作目录，.env 仍在仓库根：两处都找一遍
                key_val = (_dotenv_key_value(getattr(args, "cwd", None))
                           or _dotenv_key_value(ROOT))
                if key_val:
                    extra_env = {**extra_env, "DEEPSEEK_API_KEY": key_val}
                    inv["reason"] = inv["reason"] + "（key 已注入子进程环境）"
            meta.update({"runtime": inv["runtime"], "json": inv["json"], "profile": inv["profile"],
                         "prompt_via": inv["prompt_via"]})
            stdin_text = prompt if inv["prompt_via"] == "stdin" else None
        else:
            # 规划任务必须关工具（见 provider_argv 的说明）：期望输出是严格 JSON，
            # 带工具的 Agent 会先去翻代码库，交回来的是一堆文件内容，计划解析必失败。
            argv = provider_argv(provider, prompt, args, no_tools=bool(prompt_info.get("plan")),
                                 resume_sid=resume_sid)
            if provider == "pi":
                # pi 读的是 provider 原生环境变量（OpenAI/Anthropic 等），
                # UI 里的 PI_* 是给单人控制台用的别名，不覆盖显式原生变量。
                if (os.environ.get("PI_API_KEY") or "").strip() \
                        and not (os.environ.get("OPENAI_API_KEY") or "").strip():
                    extra_env["OPENAI_API_KEY"] = os.environ["PI_API_KEY"].strip()
                if (os.environ.get("PI_BASE_URL") or "").strip() \
                        and not (os.environ.get("OPENAI_BASE_URL") or "").strip():
                    extra_env["OPENAI_BASE_URL"] = os.environ["PI_BASE_URL"].strip()
            if provider == "generic":
                # 投递方式、附加环境、工作目录都来自配置：通用通道不猜，只照做。
                cfg = _generic_cfg(args)
                stdin_text = prompt if cfg.get("prompt_via") == "stdin" else None
                extra_env = dict(cfg.get("env") or {})
                workdir = cfg.get("cwd") or workdir
                meta["generic_id"] = cfg.get("id") or ""
                meta["output_mode"] = cfg.get("output") or "text"
            else:
                stdin_text = prompt if provider == "echo" else None
        # Windows 命令行长度守卫：argv 投递超限会让 spawn 直接失败
        # （"The command line is too long."），重试几次也一样长，等于死循环。
        # 压缩时保首尾：开头是项目/目标/ROE，结尾是验收标准与 findings 契约，
        # 只砍中间可再生的上游结论；stdin 投递不受此限。
        argv_chars = sum(len(str(a)) for a in argv) + 2 * len(argv)
        is_cmd_wrapped = (
            any(str(a).lower().endswith((".cmd", ".bat")) for a in argv[:3])
            or (len(argv) >= 2 and os.path.basename(str(argv[0])).lower() in ("cmd", "cmd.exe"))
        )
        argv_limit = ARGV_SAFE_CHARS_CMD if is_cmd_wrapped else ARGV_SAFE_CHARS
        if stdin_text is None and argv_chars > argv_limit:
            orig = prompt
            limit = max(2000, len(orig) - (argv_chars - argv_limit) - 256)
            if 0 < limit < len(orig):
                prompt = _clip_middle(orig, limit)
                argv = [prompt if a == orig else a for a in argv]
                meta["prompt_clipped"] = True
                meta["prompt_chars_original"] = len(orig)
                meta["prompt_chars_final"] = len(prompt)
                print(f"[!] 命令行 {argv_chars} 字超出 {argv_limit} 安全阈值"
                      f"（{'cmd 包装' if argv_limit == ARGV_SAFE_CHARS_CMD else '可执行文件'}），已压缩上下文")
        meta["argv_tail"] = " ".join(str(p) for p in argv[-4:])
        # 跨行提示词 + cmd /c = 只有第一行能到外部 Agent（见 shim_entry_argv）。
        # 走到这里说明 shim 没能拆成 node 直调，属于「起得来但内容是残的」，
        # 比起不来更坑：必须在桥日志与 executions.meta 里留痕，而不是静默发生。
        if str(argv[0]).lower().endswith("cmd") and any("\n" in str(a) for a in argv):
            meta["prompt_truncated_risk"] = True
            print("[!] 提示词含换行却要经 cmd /c 转发：外部 Agent 可能只收到第一行。"
                  "检查该终端 CLI 是否 .cmd shim（拆不开就改用 node 入口或可直调的可执行文件）。")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "output": f"{type(exc).__name__}: {exc}", "data": meta, "latency_ms": 0}

    heart = _Heartbeat(base, worker_id, getattr(args, "heartbeat", 20.0),
                       getattr(args, "concurrency", 0),
                       execution_id=str(job.get("execution_id") or "")) if (base and worker_id) else None
    if heart is not None and getattr(args, "heartbeat", 20.0):
        heart.start()
    try:
        # 静默判死只对事件流 provider 开：codebuddy/echo 没有持续输出的信号，
        # 开了只会把「长时间思考后一次性输出」的正常任务误杀。
        idle_timeout = int(getattr(args, "idle_timeout", 120) or 0)
        if provider not in STREAM_PROVIDERS or idle_timeout <= 0:
            idle_timeout = 0
        stdout = stderr = ""
        returncode = 0
        kind = ""
        # 最多跑两遍：第二遍只服务于一件事 —— 旧版 claude 不认识
        # --permission-prompts 时的自动降级（见 provider_argv claude 分支）。
        for try_i in (1, 2):
            stdout, stderr, returncode, kind = _spawn_collect(
                argv, stdin_text, {**clean_env(), **extra_env}, workdir,
                args.timeout, idle_timeout,
            )
            if kind:
                break
            err_low = (stderr or "").lower()
            # 续传会话已失效：平台重试时会带回上次的 prev_session_id，桥据此
            # --resume。但那个会话可能已经不存在了（CLI 会话记录被清理、任务被改派到
            # 另一台机器、或上次是异常中断没收尾）。此时 CLI 只会回一句
            #   No conversation found with session ID: 01a1aaed-...
            # 而且**每次重试都带同一个 id**，于是一直撞同一堵墙，重试次数耗尽后
            # 任务判死 —— 明明换一个全新会话就能干。
            # 这里把它当成可降级错误：丢掉 resume 重跑一次。
            # 只针对平台带回的 resume_sid；用户手动配的 --*-session 不动
            # （那是显式配置，失败了应该如实报出来，而不是悄悄换会话）。
            _SESSION_GONE = ("no conversation found", "session not found",
                             "unknown session", "unknown thread", "thread not found",
                             "cannot resume", "invalid session")
            _explicit_session = bool(
                (getattr(args, "claude_session", "") or "").strip() if provider == "claude"
                else (getattr(args, "codex_session", "") or "").strip() if provider == "codex"
                else (getattr(args, "gemini_session", "") or "").strip()
            )
            if (provider in ("claude", "codex", "gemini") and try_i == 1 and resume_sid
                    and not _explicit_session and returncode != 0
                    and any(m in err_low + (stdout or "").lower() for m in _SESSION_GONE)):
                meta["resume_dropped"] = True
                meta["resume_dropped_sid"] = resume_sid
                resume_sid = ""
                argv = provider_argv(provider, prompt, args,
                                     no_tools=bool(prompt_info.get("plan")), resume_sid="")
                continue
            if (provider == "claude" and getattr(args, "claude_dont_ask", True) and try_i == 1
                    and returncode != 0 and "--permission-prompts" in (stderr or "")
                    and ("unknown option" in err_low or "unrecognized" in err_low or "invalid" in err_low)):
                # 旧版 CLI：摘掉权限参数重跑一次，并在本进程内记住（不再加回）。
                args.claude_dont_ask = False
                meta["permission_prompts_dropped"] = True
                argv = provider_argv(provider, prompt, args,
                                     no_tools=bool(prompt_info.get("plan")), resume_sid=resume_sid)
                continue
            break
        latency = int((time.perf_counter() - started) * 1000)
        if kind == "idle":
            return {
                "ok": False,
                "output": f"静默判死：{idle_timeout}s 没有任何输出，已终止。"
                          "常见原因是 CLI 卡在权限确认、登录或网络。可调大 --idle-timeout。",
                "data": {**meta, "idle_timeout": idle_timeout, "stderr_tail": (stderr or "")[-600:]},
                "latency_ms": latency,
            }
        if kind == "hard":
            return {
                "ok": False,
                "output": f"超过 {args.timeout}s 未返回，已终止。可调大 --timeout 或看 CLI 是否卡在登录/网络。",
                "data": {**meta, "timeout": args.timeout, "stderr_tail": (stderr or "")[-600:]},
                "latency_ms": latency,
            }
        body, extra = parse_output(provider, stdout, bool(meta.get("json")),
                                   cfg=_generic_cfg(args) if provider == "generic" else None)
        meta.update(extra)
        meta["exit_code"] = returncode
        meta["duration_ms"] = meta.get("duration_ms") or latency
        # ⚠️ 顺序很重要：**先判已知错误特征，再看退出码**。
        # 外部 CLI 在认证/额度出问题时常常退出码非 0、错误打在 stdout。
        # 如果先走退出码分支，就会给出一段与真实原因无关的提示 ——
        # 余额不足时提示「请给桥设置 DEEPSEEK_API_KEY」，可 key 明明是好的。
        #
        # 「退出码 0 且有输出」同样 ≠ 任务成功：
        #     Authentication required. Please use /login command to sign in
        #     dsh: QUOTA: Insufficient Balance (request_id: ...)
        # 早期这里直接当成功上报，平台显示 Completed、产出却是一句错误提示。
        failure = detect_cli_failure_for(
            provider, stdout, stderr, body,
            returncode=int(returncode or 0),
            used_json=bool(meta.get("json")),
            is_error=bool(extra.get("is_error")),
        )
        if failure:
            return {
                "ok": False,
                "output": failure["message"],
                "data": {**meta, "cli_failure": failure["kind"], "raw_tail": body[-400:]},
                "latency_ms": latency,
            }
        if extra.get("is_error") or (extra.get("error") and not body):
            err_msg = str(extra.get("error") or body or "CLI 返回错误标志")[:1500]
            return {
                "ok": False,
                "output": err_msg,
                "data": {**meta, "cli_failure": "cli_error"},
                "latency_ms": latency,
            }
        if returncode != 0:
            err = (stderr or "").strip()[-1500:]
            # 退出码非 0 时，正文里带「命令没跑成」的标记也算失败。
            # 2026-11-16 实测：pi 的 bash 走 WSL 失败，吐了一段
            # "Command exited with code 1"（还是 UTF-16 乱码），body 非空，
            # 旧逻辑只看 `not body` 就判成功，报告里于是混进一条「已完成」的空任务。
            died_marker = any(m in body for m in
                              ("Command exited with code", "exited with status",
                               "HCS_E_SERVICE_NOT_AVAILABLE", "WSL_E_"))
            if died_marker or not body:
                if meta.get("runtime") == "desktop":
                    err += ("\n提示：桌面运行时的 headless 不读 GUI 登录态，"
                            "请给桥设置 DEEPSEEK_API_KEY（或改用 --dsh-mode path）。")
                return {
                    "ok": False,
                    "output": (err or body.strip())[:1500] or f"进程退出码 {returncode}，无输出",
                    "data": {**meta, "stderr_tail": err[-600:], "exit_code": returncode},
                    "latency_ms": latency,
                }
        body = body[: args.max_output]
        if not body:
            body = (stderr or "").strip()[: args.max_output] or "（外部 Agent 没有返回内容）"
        # 交付物读回：把 Agent 写在磁盘上的报告/清单读进正文，避免「只回了落盘路径」
        # 被当成没干活。只读工作目录内、白名单后缀的文件。
        body, artifacts = ingest_artifacts(body, workdir)
        if artifacts:
            meta["artifacts"] = artifacts
            meta["artifact_chars"] = sum(int(a.get("chars") or 0) for a in artifacts)
        # 结构化 findings：从正文末尾的 JSON 契约块里抽出来单独回报。
        # 平台落库、去重、证据链、报告都读这一份 —— 以前什么都不抽，
        # 于是「报告里有什么漏洞」完全靠正则猜正文。
        findings = extract_findings(body)
        if findings:
            meta["findings_count"] = len(findings)
        # 工具级失败不会让 CLI 退出非 0（pi 的 bash 报错时 pi 自己仍 exit 0），
        # 所以上面那条 `returncode != 0` 的判定对它们无效。这里补一层不看退出码的：
        # **短正文 + 明确的环境级错误标记** → 说明命令根本没跑成，没有任何实质结论。
        # 只认环境级标记，不认 "command not found"（那是执行者给出的有效结论，
        # 任务要求「执行并回传」，它做到了就该算完成）。
        if len(body) < 300 and any(m in body for m in
                                   ("Command exited with code", "HCS_E_SERVICE_NOT_AVAILABLE", "WSL_E_")):
            return {
                "ok": False,
                "output": body.strip()[:800],
                "data": {**meta, "cli_failure": "tool_unavailable"},
                "latency_ms": latency,
            }
        return {"ok": True, "output": body, "data": meta,
                "findings": findings, "latency_ms": latency}
    except Exception as exc:  # noqa: BLE001
        latency = int((time.perf_counter() - started) * 1000)
        return {"ok": False, "output": f"{type(exc).__name__}: {exc}", "data": meta, "latency_ms": latency}
    finally:
        if heart is not None:
            heart.stop()


# ---------------- Worker 生命周期 ----------------
def state_file(provider: str) -> Path:
    return STATE_DIR / f"{provider}.json"


def _state_key(args: argparse.Namespace) -> str:
    """state 文件用哪个名字。

    多个 generic 终端共用 `--provider generic`，按 provider 落盘会互相覆盖，
    排查时看到的 worker_id 就不可信了。所以 generic 按配置 id 分开存。
    """
    if getattr(args, "provider", "") == "generic":
        return f"generic-{getattr(args, 'generic_id', '') or 'default'}"
    return str(getattr(args, "provider", "") or "")


def _save_state(provider: str, name: str, worker_id: str) -> None:
    """落一份最近使用的 worker_id，纯为排查方便（真正的认领依据是平台里的名字）。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file(provider).write_text(json.dumps({
        "worker_id": worker_id, "name": name, "provider": provider,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def load_worker(base: str, provider: str, name: str, args: argparse.Namespace) -> str:
    """复用同名 Worker，避免每跑一次桥就往库里塞一条。

    复用时**必须同步并发上限与能力档案**：Worker 的 meta 是首次注册时写下的，
    不更新的话，用户在「Agent 池」把并发调成 3、桥也用 `--concurrency 3` 起了，
    平台那边上限仍停在首次那个值（常见是 1）—— 桥愿意并行，平台只放行一个，
    主 Agent 拆出的并行步骤就排队到「等待可用 Agent 超时」。
    能力档案（accept/strengths）同理：改了 bridges.json / 命令行参数重启后，
    复用的老 Worker 行必须拿到新档案，否则主 Agent 的花名册永远是旧的。
    """
    existing = api(base, "/api/workers").get("workers") or []
    for row in existing:
        if row.get("name") == name:
            wid = row["id"]
            try:
                api(base, f"/api/workers/{wid}/heartbeat",
                    {"max_concurrency": int(getattr(args, "concurrency", 1) or 1),
                     "accept": getattr(args, "accept", "") or "",
                     "strengths": getattr(args, "strengths", "") or ""},
                    timeout=10)
            except Exception:  # noqa: BLE001 - 同步失败不该挡住启动
                pass
            _save_state(_state_key(args), name, wid)
            return wid
    created = api(base, "/api/workers", {
        "name": name,
        "endpoint": f"cli://{provider}",
        "max_concurrency": args.concurrency,
        "accept": getattr(args, "accept", "") or "",
        "strengths": getattr(args, "strengths", "") or "",
    })
    worker = created.get("worker") or {}
    if not worker.get("id"):
        raise RuntimeError(f"注册 Worker 失败：{created.get('error') or created}")
    _save_state(_state_key(args), name, worker["id"])
    return worker["id"]


def check_platform_timeout(base: str, args: argparse.Namespace) -> None:
    """租约时代的超时提示。

    有心跳续约时，平台对拉取任务**只看租约**：心跳在续，跑多久都不判超时。
    所以只有「桥不发心跳」（--heartbeat 0）时，平台 task_timeout 才会先于
    CLI 跑完把任务收走 —— 这种组合才需要提示。
    """
    if getattr(args, "heartbeat", 20.0):
        return
    settings = (api(base, "/api/settings", timeout=10).get("settings") or {})
    try:
        current = int(float(settings.get("orchestrator.task_timeout") or 120))
    except (TypeError, ValueError):
        current = 120
    if current >= args.timeout:
        return
    wanted = int(args.timeout) + 30
    print(f"[!] 桥不发心跳（--heartbeat 0），平台 orchestrator.task_timeout={current}s "
          f"< 桥 --timeout={args.timeout}s：任务会在 CLI 跑完前被按租约到期回收。")
    if args.raise_timeout:
        api(base, "/api/settings", {"orchestrator.task_timeout": str(wanted)}, timeout=10, method="PUT")
        print(f"[i] 已把 orchestrator.task_timeout 调到 {wanted}s")
        return
    print(f"    修：curl -X PUT {base}/api/settings -H \"Content-Type: application/json\" "
          f"-d '{{\"orchestrator.task_timeout\": \"{wanted}\"}}'")
    print("    或给桥加 --raise-timeout 让它自己改，或恢复心跳（推荐，租约会自动续）。")


def _run_mcp_job(job: dict, base: str) -> dict:
    """MCP 任务：请平台代调，桥不碰远端。

    为什么不让 CLI 自己调 —— dsh / claude / pi 是通用编程 CLI，手里没有这台
    MCP Server 的客户端。早先把 `mcp:burp:proxy_history` 写进提示词，它们只能
    回一句「没有这个工具」，或者凭空编一段"已通过 API 获取历史流量"。
    而网关本来就登记在平台侧（137 个工具），桥回调一次 `/api/mcp/call` 就行：
    零 token、不依赖 CLI 听话、风险判定仍走网关那一套（黑名单/限速/审批）。
    """
    task = job.get("task") or {}
    cap = str(task.get("capability") or "")
    payload = task.get("payload") or {}
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        # 与 NativeRuntime 的约定一致：参数也可以平铺在 payload 里
        arguments = {k: v for k, v in payload.items()
                     if k not in ("target", "upstream", "conflicts", "assigned_agent",
                                  "lane", "role", "needs", "plan_prompt")}
    started = time.perf_counter()

    def _fail(msg: str) -> dict:
        return {"ok": False, "output": msg, "data": {"capability": cap},
                "latency_ms": int((time.perf_counter() - started) * 1000)}

    try:
        resp = api(base, "/api/mcp/call",
                   {"capability": cap, "arguments": arguments,
                    # 带任务 id：平台据此把这次 Burp 调用记进 traffic_log，
                    # 否则拉取型终端的全部 MCP 操作都是留痕盲区
                    "task_id": task.get("id") or ""}, timeout=300)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"MCP 调用失败（平台不可达）：{type(exc).__name__}: {exc}")
    if resp.get("error"):
        return _fail(f"平台拒绝执行：{resp['error']}")
    result = dict(resp.get("result") or {})
    result.setdefault("output", "")
    result.setdefault("data", {})
    if "latency_ms" not in result:
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    return result


def _run_and_report(job: dict, provider: str, args: argparse.Namespace,
                    base: str, worker_id: str) -> bool:
    """执行一个任务并向平台回报。返回是否成功。"""
    task = job.get("task") or {}
    _cap = str(task.get("capability") or "")
    if _cap.startswith("mcp:"):
        # 不启 CLI：这类任务没有「让模型想」的部分，直接让平台把工具调了。
        # MCP 调用最长 300s，而 Worker 60s 没心跳就判离线 —— 必须自己续心跳，
        # 否则一次慢工具调用就会让整台桥被回收。
        print(f"[m] MCP 任务，转交平台网关执行：{_cap}")
        heart = None
        if base and worker_id and getattr(args, "heartbeat", 20.0):
            heart = _Heartbeat(base, worker_id, getattr(args, "heartbeat", 20.0),
                               getattr(args, "concurrency", 0),
                               execution_id=str(job.get("execution_id") or ""))
            heart.start()
        try:
            result = _run_mcp_job(job, base)
        finally:
            if heart is not None:
                heart.stop()
    else:
        result = run_job(job, provider, args, base=base, worker_id=worker_id)
    _data = result.get("data") or {}
    _steps = _data.get("steps") or []
    print(f"[<] {'成功' if result.get('ok') else '失败'} · {len(result.get('output') or '')} 字符 · "
          f"{result.get('latency_ms')}ms · 过程步骤 {len(_steps)} 个")
    outcome: dict = {}
    for _try in range(4):
        outcome = api(base, f"/api/workers/{worker_id}/report", {
            "task_id": task.get("id"),
            "execution_id": job.get("execution_id"),
            "result": result,
        }, timeout=90)
        # 5xx 同样要重试：平台重启、SQLite 短暂锁冲突都会回 503/500，
        # 而这一份产出可能是几小时的活 —— 只按「网络错误」重试等于把结果扔了。
        if not outcome.get("_network_error") and int(outcome.get("_status") or 0) < 500:
            break
        time.sleep(2 ** _try)  # 1, 2, 4, 8s
    else:
        print(f"[!] 回报失败（已重试 4 次）：{json.dumps(outcome, ensure_ascii=False)[:300]}"
              " —— 结果可能丢失，请检查平台是否在线")
    print(f"[=] 平台回执：{json.dumps(outcome.get('outcome') or outcome, ensure_ascii=False)[:300]}")
    return bool(result.get("ok"))


def loop(base: str, provider: str, worker_id: str, args: argparse.Namespace) -> int:
    """轮询领活并执行。

    **并发**：`--concurrency` 之前是个死参数（声明了但没实现），桥只能串行跑。
    后果很实际：主 Agent 拆出 3 个并行步骤、只有它一个执行者时，
    第一个任务跑 100 秒，后面两个在 Ready 排队，平台那边
    「等待可用 Agent 超时（>120s）」把它们判失败 —— 明明只有一个执行者，
    却因为它串行而全灭。

    现在按 `--concurrency` 起线程池并行执行。安全性不变：
    claim 是平台侧的条件 UPDATE（原子抢占），多个桥进程也不会领到同一个任务。
    """
    limit = max(1, int(getattr(args, "concurrency", 1) or 1))
    done = 0
    idle = 0
    pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="bridge")
    inflight: dict[str, Any] = {}
    try:
        while True:
            # 先收已完成的任务
            for tid in [t for t, f in inflight.items() if f.done()]:
                fut = inflight.pop(tid)
                done += 1
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"[!] 任务 {tid} 执行异常：{type(exc).__name__}: {exc}")

            if args.max_tasks and done >= args.max_tasks:
                print(f"[=] 已达 --max-tasks {args.max_tasks}，退出")
                return 0
            if args.once and not inflight:
                pass  # 继续走下面的 claim，一次就退出

            if len(inflight) >= limit:
                # 已满载，短暂等一下再收
                time.sleep(min(args.poll, 1.0))
                continue

            claimed = api(base, f"/api/workers/{worker_id}/claim", {}, timeout=60)
            if claimed.get("_network_error"):
                print(f"[!] 拉取任务失败（{claimed.get('error')}），退避重试")
                time.sleep(min(max(args.poll, 2.0), 10.0))
                continue
            _st = int(claimed.get("_status") or 0)
            if _st == 404:
                # Worker 已被平台删除（重建库 / 界面上移除过）：以前这里和
                # 「队列空了」一模一样，桥会永久空转且不给任何提示。
                print(f"[!] 平台不认识这个 Worker（{claimed.get('error')}），重新注册……")
                try:
                    worker_id = load_worker(base, provider, args.name, args)
                    print(f"[i] 已重新注册：{worker_id}")
                except Exception as exc:  # noqa: BLE001
                    print(f"[!] 重新注册失败：{type(exc).__name__}: {exc}，稍后重试")
                    time.sleep(min(max(args.poll, 3.0), 15.0))
                continue
            if _st >= 500:
                print(f"[!] 平台暂时不可用（HTTP {_st}：{claimed.get('error')}），退避重试")
                time.sleep(min(max(args.poll, 3.0), 15.0))
                continue
            job = claimed.get("job")
            if not job:
                idle += 1
                if args.once:
                    print("[·] 队列里没有可领取的 agent_task")
                    return 0
                if idle % 10 == 1:
                    print(f"[·] 空闲 {idle} 轮，继续等（Ctrl+C 退出）")
                time.sleep(args.poll)
                continue
            idle = 0
            task = job.get("task") or {}
            print(f"[>] 领取：{task.get('title')}（{task.get('id')}）"
                  + (f"  [并发 {len(inflight) + 1}/{limit}]" if limit > 1 else ""))
            inflight[str(task.get("id"))] = pool.submit(
                _run_and_report, job, provider, args, base, worker_id
            )
            if args.once:
                # 单轮模式：等这一个跑完就退出
                for tid, fut in list(inflight.items()):
                    fut.result()
                    done += 1
                return 0
    finally:
        if _SHUTDOWN.is_set():
            # 停机：先把所有子进程树收掉，再让线程池放弃排队中的任务。
            # 不这么做，pool.shutdown(wait=True) 会一直等到 CLI 自己结束。
            with _PROCS_LOCK:
                procs = list(_ACTIVE_PROCS)
            for p in procs:
                try:
                    _rt.kill_tree(getattr(p, "pid", 0) or 0)
                except Exception:  # noqa: BLE001
                    pass
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)


def dry_run(provider: str, args: argparse.Namespace) -> int:
    """不联网、不注册：只把「任务 → 命令」这条链路显式打出来，方便先看清再开跑。"""
    fake_job = {
        "execution_id": "ex_dryrun",
        "project": {"id": "pj_demo", "name": "dry-run 演示",
                    "goal": "用一句话说明这个服务的用途", "targets": ["http://127.0.0.1:8000"]},
        "task": {
            "id": "tk_demo", "title": "用一句话说明这个服务的用途",
            "description": "读取首页标题并给出一句结论", "capability": TASK_CAPABILITY_PLACEHOLDER,
            "risk": "passive", "payload": {"hint": "只读"},
        },
    }
    prompt = build_prompt(fake_job)["text"]
    try:
        argv = provider_argv(provider, prompt, args)
        inv = dsh_invocation(args) if provider == "dsh" else None
    except Exception as exc:  # noqa: BLE001
        print(f"[x] 命令构造失败：{exc}")
        return 1
    print("=" * 64)
    print("平台 → Worker 的任务载荷：")
    print(json.dumps(fake_job, ensure_ascii=False, indent=2)[:900])
    print("=" * 64)
    print("拼出的提示词：")
    print(prompt)
    print("=" * 64)
    if inv:
        print(f"dsh 运行时：{inv['runtime']} · 事件流 --json：{'开' if inv['json'] else '关'} "
              f"· profile={inv['profile']}")
        print(f"选择依据：{inv['reason']}")
        how = f"stdin（{len(prompt)} 字符，不进命令行）" if inv["prompt_via"] == "stdin" \
            else f"argv 末尾（{len(prompt)} 字符；0.1.x 的 headless 只接受位置参数）"
        print(f"提示词投递：{how}")
        print(f"子进程环境：{json.dumps(inv['env'], ensure_ascii=False) or '{}'}")
    if provider == "claude":
        print(f"claude 白名单：{args.claude_tools or '（未设）'}"
              + (f" · 模型：{args.claude_model}" if args.claude_model else "")
              + (f" · --resume：{args.claude_session}" if args.claude_session else " · 独立会话")
              + (" · --permission-prompts none" if getattr(args, "claude_dont_ask", True) else ""))
        print("解析方式：_parse_claude_stream（stream-json 事件流，取末尾 result）")
    if provider == "pi":
        print("pi 参数：--mode json" + (" · --no-session" if args.pi_no_session else "")
              + (f" · 模型：{args.pi_model}" if args.pi_model else ""))
        print("解析方式：_parse_pi_stream（逐行 JSON 容错提取，失败退回原文）")
    if provider == "codex":
        print("codex 参数：exec --json --skip-git-repo-check"
              f" · 沙箱：{args.codex_sandbox or '按 accept 推导'}"
              + (f" · --codex-session：{args.codex_session}" if args.codex_session else ""))
        print("解析方式：_parse_codex_stream（JSONL：thread/item/turn 事件）")
    if provider == "gemini":
        print("gemini 参数：-p --output-format stream-json"
              f" · 审批：{args.gemini_approval or '按 accept 推导'}"
              + (f" · 模型：{args.gemini_model}" if args.gemini_model else "")
              + (f" · --gemini-session：{args.gemini_session}" if args.gemini_session else ""))
        print("解析方式：_parse_gemini_stream（init/message/tool_use/tool_result/result）")
    if provider == "generic":
        cfg = _generic_cfg(args)
        how = "stdin" if cfg.get("prompt_via") == "stdin" else "argv 末尾"
        print(f"generic 配置：id={cfg['id']} · 输出 {cfg.get('output')} · 提示词走 {how}"
              + (f" · 正文路径 {cfg['text_path']}" if cfg.get("text_path") else ""))
        print(f"固定参数：{' '.join(cfg.get('args') or []) or '（无）'}")
        print("解析方式：generic_provider.extract_body（text/json/ndjson 容错，认不出退回原文）")
        print("能力边界：无步骤树、无 per-provider 认证提示、不参与静默判死")
    print(f"超时：总上限 {args.timeout}s · 静默判死 "
          f"{args.idle_timeout if provider in STREAM_PROVIDERS else '关（非事件流 provider）'}s"
          f" · 会话续传：--session-mode {getattr(args, 'session_mode', 'retry')}")
    print(f"能力档案：accept={getattr(args, 'accept', '') or '（不限）'}"
          f" · strengths={getattr(args, 'strengths', '') or '（未填，主 Agent 将只看到名字与战绩）'}")
    print("分工方式：主 Agent 整体分析任务 → 研判各 Agent 能力 → 分配下发（平台不按标签匹配）")
    print("将执行的命令（argv）：")
    for i, part in enumerate(argv):
        shown = part if len(part) < 160 else part[:160] + "…"
        print(f"  [{i}] {shown}")
    print("=" * 64)
    print(f"可执行文件是否存在：{Path(argv[0]).exists() if os.path.sep in argv[0] else shutil.which(argv[0])}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="RabbitAgents 外部 Agent 桥")
    p.add_argument("--provider",
                   choices=["dsh", "codebuddy", "claude", "pi", "codex", "gemini",
                            "generic", "echo"],
                   required=True)
    p.add_argument("--generic-id", default="",
                   help="generic provider 的配置 id（见 generic_providers.json）")
    p.add_argument("--base", default=DEFAULT_BASE)
    p.add_argument("--name", default="", help="Worker 名称，默认按 provider 生成")
    p.add_argument("--once", action="store_true", help="只跑一轮（拿不到任务就退出）")
    p.add_argument("--max-tasks", type=int, default=0, help="跑满 N 个任务后退出，0 表示不限")
    p.add_argument("--poll", type=float, default=1.0,
                   help="空闲轮询间隔（秒）。默认 1s：主 Agent 对话的体感延迟"
                        "很大一部分就是这里——6s 轮询平均白等 3s。")
    p.add_argument("--timeout", type=int, default=7200,
                   help="单个任务的总超时（秒）。默认 2 小时 —— 渗透里的全端口扫描、"
                        "密码爆破、逐参数验证本来就慢，卡死靠下面的 idle-timeout（默认关）。")
    p.add_argument("--idle-timeout", type=int, default=0,
                   help="静默判死：连续 N 秒没有任何输出才终止（0=关闭，默认关闭）。"
                        "扫描/爆破期间 CLI 可能长时间不输出事件行，默认不再因此杀进程；"
                        "只有确定要防「卡在权限确认」时才设成 300 之类。")
    p.add_argument("--session-mode", choices=["off", "retry"], default="retry",
                   help="会话续传：retry（默认）时同任务重试/改派自动 --resume 接上次会话；"
                        "off 每次都从干净上下文开始")
    p.add_argument("--max-output", type=int, default=200000, help="结果正文最大字符数")
    p.add_argument("--concurrency", type=int, default=1,
                   help="单 Worker 并发上限。默认 1；主 Agent 拆出多个并行步骤而只有它一个执行者时，"
                        "调成 2-4 能避免后面几个在 Ready 排队到超时")
    p.add_argument("--cwd", default="", help="外部 CLI 的工作目录，默认仓库根")
    p.add_argument("--heartbeat", type=float, default=20.0,
                   help="任务执行期心跳间隔（秒），0 表示不续心跳；平台 60s 无心跳判离线")
    p.add_argument("--dry-run", action="store_true", help="只打印将要执行的命令，不联网")
    p.add_argument("--raise-timeout", action="store_true",
                   help="发现平台 orchestrator.task_timeout 小于 --timeout 时自动调大")
    # 终端能力档案（给主 Agent 的分工依据，随注册/心跳同步进平台）
    p.add_argument("--accept", default="",
                   help="能力边界，逗号分隔 read/write/exec；留空=不限。"
                        "只读终端（工具白名单无命令执行）务必填 read —— 平台会硬过滤执行类任务，"
                        "主 Agent 的指派校验也按它来")
    p.add_argument("--strengths", default="",
                   help="自然语言能力自述（≤500 字）。只作为主 Agent 分析各 Agent 能力时的素材，"
                        "平台不解析、不分类、不按它匹配任务")
    # dsh 通道
    p.add_argument("--dsh-profile", default="headless")
    p.add_argument("--dsh-mode", choices=["auto", "desktop", "path"], default="auto",
                   help="auto=有桌面运行时就用它，否则用 PATH 里的 dsh")
    p.add_argument("--dsh-bin", default="", help="path 模式下的 dsh 可执行（默认取 PATH）")
    p.add_argument("--dsh-exe", default="", help="桌面运行时 exe，如 D:\\dsh\\DeepSeek Harness.exe")
    p.add_argument("--dsh-cli-js", default="", help="桌面运行时 asar 里的 cli.js")
    p.add_argument("--dsh-json", choices=["", "on", "off"], default="",
                   help="headless 事件流；留空=桌面开、PATH 关")
    p.add_argument("--dsh-permission", default="",
                   help="传给 dsh 的 DSH_PERMISSION_MODE（workspace-write / danger-full-access / read-only）")
    # codebuddy 通道
    p.add_argument("--cb-bin", default="", help="codebuddy CLI 路径")
    p.add_argument("--cb-port", type=int, default=29978, help="CLI 本地服务端口，需避开桌面版占用的 29977")
    p.add_argument("--cb-tools", default="", help='给 codebuddy 的工具白名单，默认 "" 表示全部禁用')
    # claude 通道（Claude Code headless）
    p.add_argument("--claude-bin", default="", help="claude CLI 路径（默认取 PATH 里的 claude.cmd）")
    p.add_argument("--claude-model", default="", help="模型（如 sonnet / opus / 模型 id），留空用 CLI 默认")
    p.add_argument("--max-turns", type=int, default=0,
                   help="单次执行的最大轮次（0=不限）。实测中位 77 步、最长 133 步，"
                        "设上限可砍掉尾部超长执行省 token，但可能截断正常任务")
    p.add_argument("--claude-tools", default="Read,Grep,Glob",
                   help="--allowedTools 白名单；默认只读三件套。需要执行/联网的终端显式放开，"
                        "并与 --accept 保持一致（accept 是平台侧硬过滤，这里是 CLI 侧白名单）")
    p.add_argument("--claude-session", default="",
                   help="复用指定 session-id（claude --resume）；留空每次独立会话。"
                        "手动指定优先于自动会话续传（--session-mode retry）")
    p.add_argument("--claude-dont-ask", dest="claude_dont_ask", action="store_true", default=True,
                   help="追加 --permission-prompts none：无人值守时权限请求直接拒绝而不是挂起等"
                        "（默认开；旧版 CLI 不支持时自动摘掉该参数重跑）")
    p.add_argument("--claude-ask", dest="claude_dont_ask", action="store_false",
                   help="不加 --permission-prompts none（旧行为）")
    # codex 通道（OpenAI Codex CLI 无头模式）
    p.add_argument("--codex-bin", default="", help="codex CLI 路径（默认取 PATH）")
    p.add_argument("--codex-sandbox", default="",
                   choices=["", "read-only", "workspace-write", "danger-full-access"],
                   help="沙箱级别；留空按 --accept 推导（read→read-only，含 write/exec→workspace-write）。"
                        "danger-full-access 只该在容器里用")
    p.add_argument("--codex-session", default="",
                   help="复用指定会话 id（codex exec resume）；留空按 --session-mode 自动续传")
    # gemini 通道（Gemini CLI 无头模式）
    p.add_argument("--gemini-bin", default="", help="gemini CLI 路径（默认取 PATH）")
    p.add_argument("--gemini-model", default="", help="模型（gemini --model），留空用 CLI 默认")
    p.add_argument("--gemini-approval", default="",
                   choices=["", "default", "auto_edit", "yolo", "plan"],
                   help="审批模式；留空按 --accept 推导（read→default，write→auto_edit，exec→yolo）。"
                        "headless 下权限弹窗等于卡死，务必与 --accept 一致")
    p.add_argument("--gemini-session", default="",
                   help="复用指定会话 id（gemini --resume）；留空按 --session-mode 自动续传")
    # pi 通道
    p.add_argument("--pi-bin", default="", help="pi CLI 路径（默认取 PATH，兜底 ~/.pi/agent/bin）")
    p.add_argument("--pi-model", default="", help="模型 pattern（pi --model），留空用 pi 默认")
    p.add_argument("--pi-tools", default="read,grep,find,ls",
                   help="pi 工具白名单；默认只读四件套。填 none 等于 --no-tools（纯问答，最快）。"
                        "不显式给的话 pi 会默认带 bash/edit/write，收到长提示词就去翻文件，"
                        "可能多轮探索到超时。放开执行要同时改 --accept")
    p.add_argument("--pi-no-session", action="store_true",
                   help="加 --no-session：一次性任务不留会话文件（取证类任务建议开）")
    args = p.parse_args()
    args.cwd = Path(args.cwd) if args.cwd else None

    # generic 走配置：先把「配置存在 + 可执行文件找得到」验掉再谈连平台。
    # 顺序很重要 —— 否则桥会先注册成功、再在每条任务里报同一个错，
    # 平台上表现为「Agent 在线但一条也干不成」，比启动失败难查得多。
    if args.provider == "generic":
        try:
            cfg = _generic_cfg(args)
        except Exception as exc:  # noqa: BLE001
            print(f"[x] generic 配置有问题：{exc}")
            return 2
        resolved = generic_provider.resolve_bin(cfg)
        if not resolved:
            print(f"[x] 找不到可执行文件「{cfg['bin']}」")
            print(f"    装好它，或把 {generic_provider.PROVIDERS_PATH} 里 {cfg['id']}.bin 改成完整路径")
            return 2
        cfg = {**cfg, "bin": resolved}
        args.generic = cfg
        if not args.name:
            args.name = cfg["name"]

    if args.dry_run:
        return dry_run(args.provider, args)

    name = args.name or {"dsh": "DeepSeek Harness", "codebuddy": "WorkBuddy CLI",
                         "claude": "Claude Code", "pi": "pi Agent",
                         "codex": "Codex CLI", "gemini": "Gemini CLI",
                         "echo": "Echo Worker"}[args.provider]
    try:
        worker_id = load_worker(args.base, args.provider, name, args)
    except Exception as exc:  # noqa: BLE001
        print(f"[x] 连不上平台 {args.base}：{exc}")
        return 2
    print(f"[i] Worker 就绪：{name} / {worker_id} · provider={args.provider} · base={args.base}")
    if args.provider == "dsh":
        try:
            inv = dsh_invocation(args)
            print(f"[i] dsh 运行时：{inv['runtime']} · --json：{'开' if inv['json'] else '关'} "
                  f"· profile={inv['profile']} · 心跳 {args.heartbeat:g}s")
            print(f"[i] {inv['reason']}")
            if inv["runtime"] == "desktop" and not desktop_key_source(args.cwd):
                print("[!] 桌面运行时的 headless 不读 GUI 登录态：请在环境变量或 "
                      "RabbitAgents\\.env 里给 DEEPSEEK_API_KEY，或改用 --dsh-mode path。")
        except Exception as exc:  # noqa: BLE001
            print(f"[x] dsh 运行时就绪检查失败：{exc}")
            return 2
        try:
            check_platform_timeout(args.base, args)
        except Exception as exc:  # noqa: BLE001
            print(f"[!] 读取平台超时配置失败（不影响执行）：{exc}")
    elif args.provider == "claude":
        try:
            bin_ = args.claude_bin or _find_cli("claude")
            print(f"[i] claude CLI：{bin_} · 白名单：{args.claude_tools or '（未设）'}"
                  + (f" · 模型：{args.claude_model}" if args.claude_model else "")
                  + (f" · session：{args.claude_session}" if args.claude_session else " · 独立会话"))
        except Exception as exc:  # noqa: BLE001
            print(f"[x] claude CLI 就绪检查失败：{exc}")
            return 2
    elif args.provider == "pi":
        try:
            bin_ = args.pi_bin or _find_cli("pi")
            print(f"[i] pi CLI：{bin_} · --mode json"
                  + (f" · 模型：{args.pi_model}" if args.pi_model else "")
                  + (" · --no-session" if args.pi_no_session else ""))
        except Exception as exc:  # noqa: BLE001
            print(f"[x] pi CLI 就绪检查失败：{exc}")
            return 2
    elif args.provider in ("codex", "gemini"):
        try:
            bin_ = args.codex_bin or _find_cli("codex") if args.provider == "codex" \
                else args.gemini_bin or _find_cli("gemini")
            extra = (f" · 沙箱：{args.codex_sandbox or '按 accept 推导'}" if args.provider == "codex"
                     else f" · 审批：{args.gemini_approval or '按 accept 推导'}"
                     + (f" · 模型：{args.gemini_model}" if args.gemini_model else ""))
            print(f"[i] {args.provider} CLI：{bin_}{extra}"
                  + (f" · session：{args.codex_session or args.gemini_session}"
                     if (args.codex_session or args.gemini_session) else ""))
        except Exception as exc:  # noqa: BLE001
            print(f"[x] {args.provider} CLI 就绪检查失败：{exc}")
            return 2
    elif args.provider == "generic":
        cfg = args.generic
        how = "stdin" if cfg.get("prompt_via") == "stdin" else "argv 末尾"
        print(f"[i] generic CLI：{cfg['bin']} · id={cfg['id']} · 输出 {cfg.get('output')}"
              f" · 提示词走 {how}")
        print(f"[i] 固定参数：{' '.join(cfg.get('args') or []) or '（无）'}"
              + (f" · 正文路径：{cfg['text_path']}" if cfg.get("text_path") else ""))
        print("[!] generic 通道拿不到事件级步骤树与 per-provider 认证提示；"
              "失败只按通用文案扫描，排查请直接看桥日志里的原始输出")
    try:
        return loop(args.base, args.provider, worker_id, args)
    except KeyboardInterrupt:
        # 先置停机信号，让 loop 的 finally 去收子进程树；这里只负责把话说清楚。
        _SHUTDOWN.set()
        print("\n[·] 收到 Ctrl+C，桥退出（任务若在飞行中，平台会按超时/重启恢复处理）")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
