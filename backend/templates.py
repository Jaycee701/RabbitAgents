"""报告模板系统。

- 内置三套：security（详细评估）/ executive（一页高管摘要）/ evidence（原始证据）
- 自定义：`templates/<id>.md`，用 `{{project.name}}` 这类占位符，无需模板引擎
"""
from __future__ import annotations

import re

from . import config, db

CUSTOM_DIR = config.ROOT / "templates"
TOKENS = (
    "project.name", "project.goal", "project.targets", "project.mode",
    "summary", "findings_table", "task_table", "evidence", "stats",
    "risk_level", "risk_score", "generated_at", "agent_list",
)


# 严重度归一化：外部 Agent（尤其国内模型/自建 Agent）常给中文「高危 / 中危 / 低危」，
# 而配置里的分级、排序、高管摘要只认英文。不归一化就会把「高危」排到 LOW 后面、
# 高管摘要还宣称「0 个高危」—— 报告自己打自己的脸。
SEVERITY_ALIASES = {
    "critical": "critical", "严重": "critical", "致命": "critical", "危急": "critical",
    "high": "high", "高危": "high", "高": "high",
    "medium": "medium", "中危": "medium", "中": "medium", "中等": "medium",
    "low": "low", "低危": "low", "低": "low",
    # 主 Agent 报告里常见的混合/带限定词等级，统一归到 low（偏低危一侧），
    # 否则「低/信息」「低（有条件）」会被打成 unknown，排序与统计全乱。
    "低/信息": "low", "低-信息": "low", "低（有条件）": "low", "低（潜在）": "low", "低/资讯": "low",
    "info": "info", "informational": "info", "提示": "info", "轻微": "info", "资讯": "info",
    "信息": "info",
    "none": "info", "无": "info",
}


def _clean_severity_token(value) -> str:
    """把「低（有条件）」「High (Conditional)」这类带括号说明的等级还原成纯等级词。

    主 Agent 的 §3 风险表常写「低（有条件）」「低（潜在）」—— 不剥括号就匹配不到别名，
    会被归一成 unknown，导致高危/中危统计失真、排序错位。
    markdown 强调符（**总体风险：中（Medium）**）的星号也在这里剥掉，否则
    结论句回填永远匹配不到等级，顶层综合风险恒为 -（0/100）。
    """
    raw = str(value or "").strip()
    # markdown 强调：**xxx** / __xxx__
    raw = raw.replace("*", "").replace("_", " ")
    # 半角/全角括号里的限定说明整体删掉
    raw = re.sub(r"[\(（][^)）]*[\)）]", " ", raw)
    return raw.strip().lower()
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 9}
SEVERITY_LABEL = {"critical": "CRITICAL", "high": "HIGH", "medium": "MEDIUM",
                  "low": "LOW", "info": "INFO", "unknown": "未评级"}


def normalize_severity(value) -> str:
    raw = _clean_severity_token(value)
    return SEVERITY_ALIASES.get(raw, "unknown")


def normalize_findings(raw) -> list[dict]:
    """把 findings 归一化成 list[dict]。

    外部 Agent 可能返回 dict / 字符串 / 混入非 dict 的列表；
    不统一就会在报告渲染时 AttributeError，项目收尾变「没有报告」。
    """
    if isinstance(raw, dict):
        out: list[dict] = []
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("title", str(key))
            else:
                item = {"title": str(key), "detail": str(value)}
            out.append(item)
        return out
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _targets(project: dict) -> str:
    items = project.get("targets") or []
    if isinstance(items, str):
        items = db.jloads(items, [])
    return ", ".join(str(i) for i in items) or "未声明"


def _findings_table(ctx: dict) -> str:
    findings = normalize_findings(ctx.get("findings") or [])
    if not findings:
        completed = int((ctx.get("stats") or {}).get("completed") or 0)
        total = int((ctx.get("stats") or {}).get("total") or 0)
        if total and not completed:
            return f"没有任何任务完成（0/{total}），本报告没有可评估的数据。"
        return "本轮未发现确定性问题。"
    rows = ["| 编号 | 严重度 | 发现 | 说明 | 来源 | 证据 |", "|---|---|---|---|---|---|"]
    for idx, item in enumerate(
        sorted(findings, key=lambda f: SEVERITY_ORDER.get(normalize_severity(f.get("severity")), 9))[:200], 1
    ):
        sev = normalize_severity(item.get("severity"))
        title = str(item.get("title", ""))
        # 高危但 Agent 没给原始证据：显式标「待核实」，不冒充已验证结论
        if item.get("unverified") and sev in ("critical", "high"):
            title = f"〔待核实〕{title}"
        refs = item.get("evidence") or []
        ref_count = len([r for r in refs if isinstance(r, (dict, str))]) if isinstance(refs, list) else 0
        detail = str(item.get("detail", ""))
        loc = str(item.get("location") or "").strip()
        if loc and loc not in detail:
            detail = (detail + f"（位置：{loc}）").strip()
        rows.append(
            f"| F-{idx:02d} | {SEVERITY_LABEL.get(sev, '未评级')} | {title} | "
            f"{detail} | {item.get('task', '')} | "
            f"{('引用 ' + str(ref_count) + ' 条') if ref_count else '无'} |"
        )
    if any(item.get("unverified") for item in findings):
        rows += ["", "> 〔待核实〕表示该高危结论没有附带原始请求/响应证据，"
                     "只有平台侧来源引用；复核后才能作为确定结论。"]
    return "\n".join(rows)


def _task_table(ctx: dict) -> str:
    agents = {a["id"]: a["name"] for a in db.q("SELECT id, name FROM agents")}
    rows = ["| 任务 | 能力 | 状态 | 执行 Agent | 尝试 | 结论 |", "|---|---|---|---|---|---|"]
    for task in ctx.get("tasks") or []:
        rows.append(
            f"| {task['title']} | {task.get('capability', '')} | {task['status']} | "
            f"{agents.get(task.get('agent_id') or '', '-')} | {task.get('attempts', 0)} | "
            f"{_conclusion_line(task)} |"
        )
    return "\n".join(rows)


# 工具回显不算结论：把 "Successfully wrote to ..." 这类中间过程输出当结论，
# 读者会把「文件写入成功」当成任务结论，报告自己打自己的脸。
_TOOL_ECHO_PREFIXES = (
    "successfully wrote", "successfully created", "successfully executed",
    "ok", "done", "task completed", "任务完成", "已完成",
)


def _conclusion_line(task: dict) -> str:
    """取任务输出里第一条有意义的话当结论，跳过工具回显行，最多 120 字。"""
    text = (task.get("output") or task.get("error") or "").strip()
    for line in text.splitlines():
        stripped = line.strip().lstrip("#*- ").strip()
        if not stripped or stripped.startswith(("<", "```", "|", "![")):
            continue
        if stripped.lower().startswith(_TOOL_ECHO_PREFIXES) and len(stripped) < 90:
            continue
        return stripped[:120].replace("|", "/")
    return ""


def _evidence(ctx: dict) -> str:
    blocks: list[str] = []
    for task in ctx.get("tasks") or []:
        if task["status"] != "Completed":
            continue
        output = (task.get("output") or "").strip()
        if not output:
            continue
        # 截断必须显式标注，否则读者以为拿到了完整证据；完整输出始终在任务详情可查。
        if len(output) > 2400:
            output = output[:2400] + f"\n…〔已截断，完整输出见任务「{task['title']}」详情 / 协作视图〕"
        blocks.append(f"### {task['title']}\n\n```\n{output}\n```")
    return "\n\n".join(blocks) or "无可用证据。"


def _stats(ctx: dict) -> str:
    s = ctx.get("stats") or {}
    return (
        f"- 任务总数 **{s.get('total', 0)}**，完成 **{s.get('completed', 0)}**，失败 **{s.get('failed', 0)}**\n"
        f"- 执行实例 **{s.get('executions', 0)}** 次，平均耗时 **{s.get('avg_latency', 0)} ms**\n"
        f"- 参与 Agent：{s.get('agents') or '-'}\n"
        f"- 计划模式：**{s.get('mode', 'heuristic')}**，LLM token 消耗 **{s.get('tokens', 0)}**"
    )


def _agent_list(ctx: dict) -> str:
    return "、".join(sorted({a["name"] for a in db.q("SELECT name FROM agents")})) or "-"


BUILTIN_META = {
    "security": ("安全评估报告", "完整版：摘要 / 发现 / 明细 / 证据 / 建议"),
    "vuln": ("漏洞报告（精要）", "只讲漏洞：等级 / 危害 / 复现过程 / 证据，不含任务流水账"),
    "executive": ("高管摘要", "一页纸：结论、风险、待决策事项"),
    "evidence": ("证据附录", "只保留原始执行输出，供复核与归档"),
}


# 严重度展示顺序与中文名：报告读者关心的是「高危几个、中危几个」，
# 一个 88/100 的分数说不出这个信息。
_SEV_DISPLAY = (("critical", "严重"), ("high", "高危"), ("medium", "中危"),
                ("low", "低危"), ("info", "信息"))


def _risk_line(ctx: dict) -> str:
    """执行摘要里的综合风险行：等级 + 各严重度条数。

    2026-11-17 用户要求：只写「高（High）（88/100）」看不出分布，
    要能一眼看到高危/中危/低危各多少个。分数保留但降为次要信息。
    """
    level = ctx.get("risk_level", "-")
    st = ctx.get("finding_stats") or {}
    bits = []
    for key, label in _SEV_DISPLAY:
        n = int(st.get(key) or 0)
        if n:
            bits.append(f"**{label} {n}**")
    dist = " · ".join(bits) if bits else "未发现问题"
    total = int(st.get("total") or 0)
    score = ctx.get("risk_score", 0)
    line = f"- 综合风险：**{level}** ｜ {dist}"
    if total:
        line += f"（共 {total} 条 · 风险分 {score}/100）"
    risk = ctx.get("risk") or {}
    if risk.get("risk_source") in ("report_fallback", "findings_derived"):
        line += "〔推导分：等级锚定基分 + 发现条数微调，非逐项 CVSS 加总〕"
    return line


def _render_security(ctx: dict) -> str:
    project = ctx["project"]
    lines = [
        f"# {project.get('name', 'RabbitAgents 项目')} · 评估报告",
        "",
        "## 执行摘要",
        "",
        f"- 目标：{project.get('goal', '')}",
        f"- 授权范围：{_targets(project)}",
        f"- 计划模式：**{project.get('mode', 'heuristic')}**，任务 {ctx['stats']['total']} 个，完成 {ctx['stats']['completed']} 个，失败 {ctx['stats']['failed']} 个",
        _risk_line(ctx),
        f"- 生成时间：{ctx.get('generated_at', '')}",
        "",
        "## 关键发现",
        "",
        _findings_table(ctx),
        "",
        "## 任务执行明细",
        "",
        _task_table(ctx),
        "",
        "## 证据摘要",
        "",
        _evidence(ctx),
        "",
        "## 执行统计",
        "",
        _stats(ctx),
        "",
        "---",
        "",
        "*本报告由 RabbitAgents 自动生成，所有结论可在「协作视图」追溯到原始执行事件。*",
    ]
    return "\n".join(lines)


def _clip_text(text, limit: int) -> str:
    t = str(text or "").strip().replace("\r", "")
    return t if len(t) <= limit else t[:limit] + " …"


def _render_vuln(ctx: dict) -> str:
    """漏洞精要版：一条漏洞一段，只讲「是什么 / 危害 / 怎么复现 / 证据」。

    和完整版（security）的区别：不铺任务执行明细、不贴各任务的原始长文。
    实测完整版 77K 字符，其中八成是任务流水账；而读者真正要的是漏洞本身。

    每条漏洞的「危害」取自 finding.detail，「复现过程」取自 finding.repro
    （执行者填的是可直接粘的命令），证据取 evidence 里的请求/响应。
    """
    project = ctx["project"]
    findings = ctx.get("findings") or []
    st = ctx.get("finding_stats") or {}
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 9}
    ranked = sorted(
        findings,
        key=lambda f: (order.get(normalize_severity(f.get("severity")), 9),
                       str(f.get("title") or "")),
    )

    lines = [
        f"# {project.get('name', '项目')} · 漏洞报告",
        "",
        "## 摘要",
        "",
        f"- 目标：{project.get('goal', '')}",
        f"- 授权范围：{_targets(project)}",
        f"- 扫描任务 {ctx['stats']['total']} 个，完成 {ctx['stats']['completed']} 个，失败 {ctx['stats']['failed']} 个",
        _risk_line(ctx),
        "",
    ]
    if not ranked:
        lines += ["## 漏洞详情", "", "本次评估未发现问题。", ""]
        return "\n".join(lines)

    # 按严重度分组给个速览
    groups = [("critical", "严重"), ("high", "高危"), ("medium", "中危"),
              ("low", "低危"), ("info", "信息")]
    lines += ["**按等级**：" + " ｜ ".join(
        f"{name} {int(st.get(key) or 0)}" for key, name in groups
        if int(st.get(key) or 0)
    ) if any(int(st.get(k) or 0) for k, _ in groups) else "**按等级**：无", ""]

    # ---- 去重：同一漏洞常被多个任务各报一次，而且措辞各异 ——
    # 「公告附件目录匿名索引，167 份文档可下载 / 可枚举下载 / 可匿名索引并批量枚举」
    # 是同一个问题。单看标题字符串匹配不掉，所以用 title+location 的
    # token 集合做 Jaccard 相似度，命中即合并（保留首条，记下同源数量）。
    # 中文按**单字**进集合，不按 n-gram 切块。
    # 按块切时「公告附件目录匿名索引」与「公告附件目录可匿名索引并批量枚举」
    # 只在首块重合（Jaccard 仅 0.17），明明是同一个问题却合不掉；
    # 按字算能到 0.62 以上。虚词直接丢弃，它们只贡献噪声。
    _STOP = set("的了与和及或在为是以可已未不有对将把被从到并且等个条处项")

    def _tokens(f: dict) -> set[str]:
        # 只比较标题：location 的措辞差异极大（「GET id；回显于 a href 双引号属性」
        # vs 「GET 参数 id」），混进来会把同一条漏洞的相似度从 1.0 拉到 0.3。
        # 先剥掉括号里的限定语（「（未认证）」「（IDOR）」），它们不影响是不是同一个问题。
        title = re.sub(r"[（(][^)）]*[)）]", "", str(f.get("title") or ""))
        text = title.lower()
        toks = set(re.findall(r"[a-z0-9_./]{3,}", text))
        toks |= {c for c in re.findall(r"[\u4e00-\u9fff]", text) if c not in _STOP}
        return toks

    def _similar(a: set[str], b: set[str]) -> float:
        if not a or not b:
            return 0.0
        return len(a & b) / max(1, len(a | b))

    uniq: list[dict] = []
    for f in ranked:
        t = _tokens(f)
        hit = None
        for item in uniq:
            if _similar(t, item["_tokens"]) >= 0.5:
                hit = item
                break
        if hit is not None:
            hit["_dup"] = hit.get("_dup", 0) + 1
            hit["_tokens"] = hit["_tokens"] | t
            continue
        item = dict(f)
        item["_dup"] = 0
        item["_tokens"] = t
        uniq.append(item)

    raw_n, uniq_n = len(ranked), len(uniq)
    # 分级：高危/中危逐条展开，低危与信息压成清单（它们量大、单条价值低，
    # 展开只会把高危淹掉）。
    headline = [f for f in uniq
                if normalize_severity(f.get("severity")) in ("critical", "high", "medium")]
    minor = [f for f in uniq
             if normalize_severity(f.get("severity")) in ("low", "info", "unknown")]

    lines += ["## 漏洞详情", ""]
    if raw_n != uniq_n:
        lines += [f"> 原始发现 {raw_n} 条，按同源合并后为 **{uniq_n}** 个问题"
                  f"（其中高危/中危 {len(headline)} 个、低危与信息 {len(minor)} 个）。", ""]

    for idx, f in enumerate(headline, 1):
        sev = normalize_severity(f.get("severity"))
        label = SEVERITY_LABEL.get(sev, "未评级")
        conf = "已确认" if str(f.get("confidence") or "").lower() == "confirmed" else "待核实"
        loc = str(f.get("location") or f.get("target") or "-").strip()
        dup = int(f.get("_dup") or 0)
        dup_tag = f"　｜　另有 {dup} 处同源报告" if dup else ""
        title = str(f.get("title") or "未命名发现").strip()
        lines += [
            f"### {idx}. [{label}] {title}",
            "",
            f"**位置**：`{_clip_text(loc, 120)}`　｜　**置信度**：{conf}{dup_tag}",
            "",
            "**危害**",
            "",
            str(f.get("detail") or "（未填写影响说明）").strip(),
            "",
            "**复现过程**",
            "",
        ]
        repro = str(f.get("repro") or "").strip()
        if repro:
            lines += ["```bash", _clip_text(repro, 1200), "```"]
        else:
            lines += ["（未提供复现命令，按下述证据自行复核）"]

        ev = f.get("evidence")
        ev_list = ev if isinstance(ev, list) else ([ev] if isinstance(ev, dict) else [])
        pairs = [e for e in ev_list if isinstance(e, dict) and (e.get("request") or e.get("response"))]
        if pairs:
            lines += ["", "**证据**", ""]
            # 中危只留一条证据，高危留三条：篇幅省给高危
            for e in pairs[:3 if sev in ("critical", "high") else 1]:
                if e.get("request"):
                    lines += [f"- 请求：`{_clip_text(e['request'], 220)}`"]
                if e.get("response"):
                    lines += [f"- 响应：{_clip_text(e['response'], 420)}"]
        lines += ["", "---", ""]

    if minor:
        lines += ["## 低危与信息", ""]
        for f in minor:
            sev = normalize_severity(f.get("severity"))
            label = SEVERITY_LABEL.get(sev, "未评级")
            loc = str(f.get("location") or f.get("target") or "-").strip()
            dup = int(f.get("_dup") or 0)
            extra = f"（同源 {dup} 处）" if dup else ""
            lines += [f"- **[{label}] {str(f.get('title') or '').strip()}**{extra}"
                      f"　`{_clip_text(loc, 60)}`　{_clip_text(str(f.get('detail') or ''), 90)}"]
        lines += [""]

    # 未测项：报告的完整性靠这一段，不然读者以为「没写 = 没风险」
    untested = ctx.get("untested") or []
    if untested:
        lines += ["## 未测项与原因", ""]
        for u in untested[:40]:
            if isinstance(u, dict):
                lines.append(f"- **{u.get('surface') or '未命名'}**：{u.get('reason') or '（未说明）'}")
            else:
                lines.append(f"- {u}")
        lines += [""]

    return "\n".join(lines)


def _render_executive(ctx: dict) -> str:
    project = ctx["project"]
    findings = normalize_findings(ctx.get("findings") or [])
    critical = [f for f in findings if normalize_severity(f.get("severity")) in ("critical", "high")]
    lines = [
        f"# {project.get('name', '项目')} · 高管摘要",
        "",
        f"**目标**：{project.get('goal', '')}",
        "",
        f"**结论**：本轮共执行 {ctx['stats']['completed']} 个任务，综合风险等级 **{ctx.get('risk_level', '-')}**"
        f"（{ctx.get('risk_score', 0)}/100），其中高危及以上发现 **{len(critical)}** 项。",
        "",
        "## 需要决策的事项",
        "",
    ]
    if critical:
        for item in critical[:6]:
            tag = "〔待核实〕" if item.get("unverified") else ""
            lines.append(f"- **{str(item.get('severity')).upper()}** {tag}{item.get('title', '')}：{item.get('detail', '')}")
        unverified = [f for f in critical if f.get("unverified")]
        if unverified:
            lines.append(f"- 其中 {len(unverified)} 项缺原始证据，标为「待核实」，请复核后再对外发布。")
    else:
        lines.append("- 无高危项；是否投入资源修复中低危项，请决策。")
    lines += [
        "",
        "## 成本与效率",
        "",
        _stats(ctx),
        "",
        f"生成时间：{ctx.get('generated_at', '')}",
    ]
    return "\n".join(lines)


def _render_evidence(ctx: dict) -> str:
    project = ctx["project"]
    return "\n".join([
        f"# {project.get('name', '项目')} · 证据附录",
        "",
        f"- 授权范围：{_targets(project)}",
        f"- 生成时间：{ctx.get('generated_at', '')}",
        "",
        "## 原始输出",
        "",
        _evidence(ctx),
        "",
        "## 执行明细",
        "",
        _task_table(ctx),
    ])


BUILTIN = {
    "security": _render_security,
    "vuln": _render_vuln,
    "executive": _render_executive,
    "evidence": _render_evidence,
}


def custom_templates() -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not CUSTOM_DIR.is_dir():
        return out
    for path in sorted(CUSTOM_DIR.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        desc = ""
        for line in text.splitlines()[:3]:
            if line.strip().lower().startswith("<!-- desc:"):
                desc = line.split(":", 1)[1].replace("-->", "").strip()
                break
        out[path.stem] = {"name": path.stem, "description": desc or "自定义模板", "body": text}
    return out


def save_template(tid: str, description: str, body: str) -> dict:
    """新建/覆盖一个自定义模板（写 templates/<id>.md）。

    id 只允许小写字母数字下划线连字符 —— 它直接拼进文件名，不校验就是路径穿越。
    内置模板不允许覆盖：那三套是代码里的渲染函数，不是文件。
    """
    tid = re.sub(r"[^a-z0-9_-]+", "-", str(tid or "").strip().lower()).strip("-")[:40]
    if not tid:
        raise ValueError("模板 id 不能为空（字母/数字/下划线/连字符）")
    if tid in BUILTIN:
        raise ValueError(f"「{tid}」是内置模板，换一个 id")
    text = str(body or "").strip()
    if not text:
        raise ValueError("模板正文不能为空")
    desc = re.sub(r"\s+", " ", str(description or "")).strip()[:120]
    lines = [ln for ln in text.splitlines() if not ln.strip().lower().startswith("<!-- desc:")]
    payload = (f"<!-- desc: {desc} -->\n" if desc else "") + "\n".join(lines) + "\n"
    CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
    (CUSTOM_DIR / f"{tid}.md").write_text(payload, encoding="utf-8")
    return {"id": tid, "description": desc or "自定义模板"}


def delete_template(tid: str) -> bool:
    """删自定义模板；内置的拒绝（它们在代码里，不存在文件）。"""
    tid = str(tid or "").strip().lower()
    if tid in BUILTIN:
        raise ValueError("内置模板不能删除")
    path = CUSTOM_DIR / f"{tid}.md"
    if not path.exists():
        return False
    path.unlink()
    return True


def list_templates() -> list[dict]:
    items = [
        {"id": key, "name": BUILTIN_META[key][0], "description": BUILTIN_META[key][1], "custom": False}
        for key in BUILTIN
    ]
    for key, meta in custom_templates().items():
        items.append({"id": key, "name": meta["name"], "description": meta["description"], "custom": True})
    return items


def render(template_id: str, ctx: dict) -> tuple[str, str]:
    """返回 (markdown, 实际使用的模板 id)。未知模板回落到 security。"""
    template_id = (template_id or "security").strip()
    if template_id in BUILTIN:
        return BUILTIN[template_id](ctx), template_id
    custom = custom_templates()
    if template_id in custom:
        body = custom[template_id]["body"]
        values = {
            "project.name": ctx["project"].get("name", ""),
            "project.goal": ctx["project"].get("goal", ""),
            "project.targets": _targets(ctx["project"]),
            "project.mode": ctx["project"].get("mode", ""),
            "summary": f"任务 {ctx['stats']['total']} 个，完成 {ctx['stats']['completed']} 个，失败 {ctx['stats']['failed']} 个",
            "findings_table": _findings_table(ctx),
            "task_table": _task_table(ctx),
            "evidence": _evidence(ctx),
            "stats": _stats(ctx),
            "risk_level": str(ctx.get("risk_level", "-")),
            "risk_score": str(ctx.get("risk_score", 0)),
            "generated_at": ctx.get("generated_at", ""),
            "agent_list": _agent_list(ctx),
        }
        for key, value in values.items():
            body = body.replace("{{" + key + "}}", value)
        return body, template_id
    return BUILTIN["security"](ctx), "security"
