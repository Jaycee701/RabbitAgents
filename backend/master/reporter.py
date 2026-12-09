"""Reporter：项目级报告生成（纯模板驱动）。

平台不再直调任何 LLM（见「规划归主 Agent」），所以这里没有「可选润色」这一步：
报告正文完全由 templates.py 的模板 + 任务产出拼装。
"""
from __future__ import annotations

import json
import re

from .. import db, findings as findings_mod, metrics as metrics_mod, quota, templates
from ..events import bus

POLISH_PROMPT = """你是技术报告编辑。把给定的 Markdown 报告润色一遍，要求：
1. 保留所有事实、数字、表格结构与章节标题，不得编造新的发现；
2. 只优化措辞与段落衔接；
3. 直接输出 Markdown，不要代码块包裹。"""


def _findings_of(task: dict) -> list[dict]:
    try:
        data = json.loads(task.get("output_data") or "{}")
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, dict):
        return []
    items = findings_mod.normalize(data.get("findings"))
    if items:
        return items
    # 老数据/老桥：output_data 里没有结构化 findings，就从正文兜底抽一次。
    try:
        return findings_mod.from_text(str(task.get("output") or ""))
    except Exception:  # noqa: BLE001
        return []


def _with_evidence(task: dict, item: dict) -> dict:
    """给每条 finding 挂平台证据引用（任务/能力），供报告溯源。

    ：回传必须能指回"哪个分支、哪次执行"。
    这里至少保证"哪条任务、什么能力、什么标题"三项，Agent 自己给的 evidence 保留。
    """
    ref = {
        "task_id": task["id"],
        "title": task.get("title") or "",
        "capability": task.get("capability") or "",
    }
    existing = item.get("evidence")
    refs: list = []
    evidence_detail = item.get("evidence_detail")
    if isinstance(existing, list):
        for entry in existing:
            if isinstance(entry, str):
                refs.append(entry)
                evidence_detail = evidence_detail or {"raw": entry}
            elif isinstance(entry, dict):
                refs.append(entry)
                # 带 task_id 的是平台引用；带 request/response 的是原始证据，单独留一份
                if not entry.get("task_id"):
                    evidence_detail = evidence_detail or entry
    elif isinstance(existing, dict):
        refs.append(existing)
        if not existing.get("task_id"):
            evidence_detail = evidence_detail or existing
    elif isinstance(existing, str) and existing.strip():
        refs.append(existing)
        evidence_detail = evidence_detail or {"raw": existing}
    if not any(isinstance(e, dict) and e.get("task_id") == ref["task_id"] for e in refs):
        refs.insert(0, ref)
    out = {**item, "evidence": refs}
    if evidence_detail:
        out["evidence_detail"] = evidence_detail
    # 高危/严重但 Agent 完全没给证据 → 标"待核实"。平台引用只能证明"这条结论出自哪个任务"，
    # 不能替代原始请求/响应；渗透报告里这必须显式区分，否则会被当成已验证结论。
    severity = templates.normalize_severity(item.get("severity"))
    if severity in ("critical", "high") and not findings_mod.has_evidence(out):
        out["unverified"] = True
    # 证据链引用：把该任务的流量留痕挂进 evidence_refs，报告/审计可直接取用。
    # 只放索引信息、不塞进 evidence —— findings.has_evidence 会把含
    # request/response/raw/poc/command 的条目当成原始证据，塞进去会让
    # 高危 finding 的「待核实」标记失效：平台引用不能冒充原始请求响应。
    traffic_refs = metrics_mod.evidence_refs_for_task(task.get("id") or "")
    if traffic_refs:
        existing_refs = item.get("evidence_refs")
        out["evidence_refs"] = (list(existing_refs) if isinstance(existing_refs, list) else []) \
            + traffic_refs
    return out


def collect_findings(project_id: str) -> list[dict]:
    """汇总项目里已发现的问题（报告与看板共用这一份口径）。

    按**标题归一化**合并（去掉空白/标点/括号差异后比较）：同一发现被不同
    Agent 用不同措辞、不同位置写法复述时（如「POST /user_login.php（id/password
    表单）」vs「POST /user_login.php（id/password）」），按 (标题, 位置) 去重
    会漏过去，关键发现表同一问题出现两三次。合并时保留较高严重度、更长详情、
    证据并集，来源任务合并记录。

    抽出来单独一个函数，是因为「资产与推进」卡片点开也要看这份清单。
    两处各写一套的话，看板说 5 个、报告说 3 个，用户没法判断信谁。
    """
    # 台账优先：任务结算时已把归一化发现写入 findings 表，那里有稳定 ID 和状态。
    # 表为空时（老数据、或台账写入前的项目）走下面的扫任务路径，保证兼容。
    from .. import ledger as ledger_mod

    ledger_items = ledger_mod.collect(project_id)
    if ledger_items:
        out: list[dict] = []
        for fd in ledger_items:
            item = {
                "id": fd.get("id"),
                "title": fd.get("title") or "",
                "severity": fd.get("severity") or "info",
                "confidence": fd.get("confidence") or "suspected",
                "detail": fd.get("detail") or "",
                "target": fd.get("target") or "",
                "endpoint": fd.get("endpoint") or "",
                "location": fd.get("endpoint") or fd.get("target") or "",
                "status": fd.get("status") or "open",
                "evidence": fd.get("evidence") or {},
                # 台账里只存 task_id，界面上要显示人能读懂的任务标题
                "task": _task_title(fd.get("task_id") or "") or fd.get("task") or "",
                "task_id": fd.get("task_id") or "",
            }
            # 报告模板要的 evidence_detail：从证据字典里取原始报文
            ev = item["evidence"]
            if isinstance(ev, dict):
                detail_holder = {"evidence_detail": ev.get("evidence_detail") or ev}
                item["evidence_detail"] = detail_holder["evidence_detail"]
                if ev.get("request") or ev.get("response"):
                    item["evidence_detail"] = {
                        "request": ev.get("request"), "response": ev.get("response"),
                    }
                elif isinstance(ev.get("raw"), list) and ev["raw"]:
                    first_raw = next((x for x in ev["raw"] if isinstance(x, dict)), None)
                    if first_raw:
                        item["evidence_detail"] = first_raw
                    item["evidence"] = ev["raw"]
            if fd.get("unverified") or (
                item["severity"] in ("critical", "high")
                and item["status"] in ("open", "verifying")
                and not (isinstance(ev, dict) and (ev.get("request") or ev.get("response") or ev.get("raw")))
            ):
                item["unverified"] = True
            out.append(item)
        return out

    tasks = db.q("SELECT * FROM tasks WHERE project_id=? ORDER BY created_at", (project_id,))
    findings: list[dict] = []
    merged: dict[str, dict] = {}
    order: list[str] = []
    for task in tasks:
        for item in _findings_of(task):
            item = _with_evidence(task, item)
            key = _title_merge_key(item.get("title"))
            if not key:
                continue
            if key not in merged:
                merged[key] = {**item, "task": task["title"]}
                order.append(key)
                continue
            old = merged[key]
            _merge_finding(old, item, task["title"])
    findings = [merged[key] for key in order]
    if findings:
        return findings_mod.dedupe(findings)
    # 回填：抽不到任何结构化 findings 时，从主 Agent 的汇总叙述报告
    # §3「风险分级总表」把结论抽回来。否则顶层「关键发现」会空着、与正文矛盾
    # （见 pj_33735ac13b：正文说中危 + 10 条，顶层却是「本轮未发现确定性问题」）。
    # 只抽正文已写的内容，不编。计划节点能力可能是 report_writing 或 report，
    # 两个都要认——渗透计划常用「report」，漏认会让回填整条失效。
    rw = next((t for t in tasks if t.get("capability") in ("report_writing", "report")), None)
    if rw:
        # 先试结构化契约块（正文末尾的 ```json findings），再试 §3 表格。
        for item in findings_mod.from_text(rw.get("output") or ""):
            findings.append({**_with_evidence(rw, item), "task": rw["title"]})
        if findings:
            return findings_mod.dedupe(findings)
        for item in _extract_findings_from_report(rw.get("output") or ""):
            findings.append({**_with_evidence(rw, item), "task": rw["title"]})
    return findings


def _task_title(task_id: str) -> str:
    """task_id → 人能读懂的任务标题。台账里只存 ID，界面不能显示 tk_xxx。"""
    if not task_id:
        return ""
    row = db.q1("SELECT title FROM tasks WHERE id=?", (task_id,))
    return str((row or {}).get("title") or "")


def _title_merge_key(title) -> str:
    """标题归一化：去掉空白、标点、括号（含「（复核新增）」这类来源标注的差异），
    只留中英数字并转小写。同一个问题不同 Agent 的措辞差异大多在这些符号上。"""
    return re.sub(r"[\W_]+", "", str(title or ""), flags=re.UNICODE).lower()


def _merge_finding(old: dict, new: dict, task_title: str) -> None:
    """把重复发现 new 并入 old：严重度取更高、详情取更长的、证据并集、来源合并。"""
    if findings_mod.sort_key(new) < findings_mod.sort_key(old):
        old["severity"] = new.get("severity") or old.get("severity")
    if old.get("confidence") == "suspected" and new.get("confidence") == "confirmed":
        old["confidence"] = "confirmed"
    if len(str(new.get("detail") or "")) > len(str(old.get("detail") or "")):
        old["detail"] = new.get("detail")
    if new.get("unverified"):
        old["unverified"] = True
    old_refs = old.get("evidence") if isinstance(old.get("evidence"), list) else []
    new_refs = new.get("evidence") if isinstance(new.get("evidence"), list) else []
    seen_ids = {r.get("task_id") for r in old_refs if isinstance(r, dict) and r.get("task_id")}
    for ref in new_refs:
        if isinstance(ref, dict) and ref.get("task_id") and ref["task_id"] in seen_ids:
            continue
        old_refs.append(ref)
    if task_title and task_title not in str(old.get("task") or ""):
        old["task"] = f"{old.get('task', '')}、{task_title}"


# ---------------------------------------
# 回填抽取：Agent 没把发现/风险结构化落到 output_data 时，从 report_writing
# 叙述报告里把结论「抽」回来。纪律：只抽正文 §3 表 / 总体结论句**已写出**的内容，
# 不编。评分无 Agent 直供时按「等级基分 + 发现数微调」派生（模板 X/100 设计本就
# 需要一个数，0 才是错的）。
# ---------------------------------------

_SEV_EN = {"critical": "Critical", "high": "High", "medium": "Medium",
           "low": "Low", "info": "Info", "unknown": "Unknown"}
# 等级基分：派生 risk_score 时把"总体结论"等级锚到 0-100 区间中心，再用发现条数
# 做小幅抬升（最多 +10），避免单条发现把整项目风险顶到天花板。
_RISK_BAND_CENTER = {"critical": 92, "high": 78, "medium": 58, "low": 32,
                     "info": 12, "unknown": 0}


def _extract_findings_from_report(out: str) -> list[dict]:
    """从 §3 风险分级总表抽 findings（ID/发现/位置/等级/CVSS/优先级）。

    返回与 normalize_findings 兼容的 list[dict]；抽不到或格式不符返回 []。
    表格列序：排序 | ID | 发现 | 位置 | 等级 | CVSS 3.1 | 复核状态 | 优先级。
    """
    if not out:
        return []
    m = re.search(r"##\s*3[.\s][^\n]*风险分级总表", out)
    if not m:
        return []
    region = out[m.start():]
    end = re.search(r"\n##\s|\n-{3,}\n", region)
    region = region[: end.start()] if end else region

    findings: list[dict] = []
    for line in region.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 8:
            continue
        if cells[0] in ("排序",) or set(cells[0]) <= set("-: "):
            continue
        if not re.match(r"^\d+$", cells[0]):
            continue  # 非数据行（表头/分隔行已在上一步滤掉，这里是双保险）
        order, fid, finding, location, sev_raw, cvss_raw, _status, priority = cells[:8]
        severity = templates.normalize_severity(sev_raw)
        finding = finding.replace("**", "").strip()
        location = location.replace("**", "").strip()
        cm = re.search(r"(\d+(?:\.\d+)?)", cvss_raw)
        cvss = cm.group(1) if cm else ""
        findings.append({
            "id": fid,
            "title": (f"{fid} {finding}".strip()) if fid else finding,
            "detail": ("位置：" + location + ("；CVSS " + cvss if cvss else "")).strip("；"),
            "severity": severity,
            "severity_raw": sev_raw.replace("**", "").strip(),
            "location": location,
            "cvss": cvss,
            "priority": priority.replace("**", "").strip(),
        })
    return findings


def _extract_risk_from_report(out: str) -> dict:
    """从总体结论句抽总体风险等级，并派生 0-100 评分。

    markdown 强调符必须先剥掉：主 Agent 常写「**总体风险：中（Medium）**」，
    星号混进捕获组就归一成 unknown，顶层综合风险永远显示 -（0/100）。
    """
    if not out:
        return {}
    text = out.replace("**", "").replace("__", "")
    level = None
    en = None
    # 1) 总体结论：中危（Medium）
    m = re.search(r"总体结论[：:]\s*([^\n（(]+?)\s*[（(]\s*([^)）]+?)\s*[)）]", text)
    if m:
        level, en = m.group(1).strip(), m.group(2).strip()
    # 2) 整体风险：中危（Medium）
    if not level:
        m = re.search(r"整体风险[：:]\s*([^\n（(]+?)\s*[（(]\s*([^)）]+?)\s*[)）]", text)
        if m:
            level, en = m.group(1).strip(), m.group(2).strip()
    # 3) 总体风险：中等。/ 总体风险：中（Medium）。
    if not level:
        m = re.search(r"总体风险[：:]\s*([^\n。.]+)", text)
        if m:
            level = m.group(1).strip()
    if not level:
        return {}
    # 「中（Medium）」这种连写：拆出等级词和括号里的英文名
    pm = re.match(r"^([^（(]+?)\s*[（(]([^)）]+)[)）]?$", level)
    if pm:
        level, paren = pm.group(1).strip(), pm.group(2).strip()
        if not en and templates.normalize_severity(paren) != "unknown":
            en = paren
    if not en:
        en = _SEV_EN.get(templates.normalize_severity(level), level)
    sev = templates.normalize_severity(level)
    if sev == "unknown":
        return {}
    score = _derive_risk_score(text, sev)
    return {"risk_level": f"{level}（{en}）", "risk_score": score, "risk_source": "report_fallback"}


def _derive_risk_score(out: str, sev: str) -> int:
    """派生 0-100 综合风险分：等级基分 + 发现条数微调（最多 +10）。"""
    n = len(_extract_findings_from_report(out))
    score = _RISK_BAND_CENTER.get(sev, 0) + min(n, 10)
    return max(1, min(100, score))


_SEV_CN = {"critical": "严重", "high": "高", "medium": "中", "low": "低", "info": "信息"}


def _derive_risk_from_findings(findings: list[dict]) -> dict:
    """从 findings 严重度分布推总体风险：取最高等级作为项目风险。

    只在「正文没写结论句 + 没有 risk_assess 任务」时兜底用。口径是
    「最严重的那条决定项目等级」——这是安全报告通行做法：不能因为高危
    只有一条就把整体评为中危。条数只用来在等级基分上微调（最多 +10）。
    """
    if not findings:
        return {}
    counts: dict[str, int] = {}
    for f in findings:
        sev = templates.normalize_severity(f.get("severity"))
        if sev == "unknown":
            continue
        counts[sev] = counts.get(sev, 0) + 1
    for sev in ("critical", "high", "medium", "low", "info"):
        if counts.get(sev):
            break
    else:
        return {}
    score = max(1, min(100, _RISK_BAND_CENTER[sev] + min(len(findings), 10)))
    return {
        "risk_level": f"{_SEV_CN[sev]}（{_SEV_EN[sev]}）",
        "risk_score": score,
        "risk_source": "findings_derived",
        "risk_counts": counts,
    }


def _verify_stats(project_id: str) -> dict:
    """验证覆盖度。取不到就返回空统计，不让报告生成因它失败。"""
    try:
        from .. import verify as verify_mod
        return verify_mod.stats(project_id)
    except Exception:  # noqa: BLE001
        return {"total": 0, "open": 0, "verifying": 0, "verified": 0,
                "rejected": 0, "unsettled": 0, "coverage": 1.0}


def build_context(project_id: str) -> dict:
    """把项目的事实整理成模板可用的上下文（不含任何渲染逻辑）。"""
    project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
    if not project:
        raise ValueError("项目不存在")
    project["targets"] = db.jloads(project.get("targets"), [])
    tasks = db.q(
        "SELECT * FROM tasks WHERE project_id=? ORDER BY COALESCE(json_extract(meta,'$.order'),0) ASC", (project_id,)
    )
    executions = db.q("SELECT * FROM executions WHERE project_id=? ORDER BY started_at", (project_id,))

    findings = collect_findings(project_id)

    risk_task = next((t for t in tasks if t.get("capability") == "risk_assess"), None)
    risk: dict = {}
    if risk_task:
        try:
            loaded = json.loads(risk_task.get("output_data") or "{}")
            risk = loaded if isinstance(loaded, dict) else {}
        except Exception:  # noqa: BLE001
            risk = {}

    # 回填：没有风险专任任务，或抽不到等级时，从主 Agent 汇总报告正文抽总体风险，
    # 否则顶层「综合风险：-（0/100）」与正文「总体风险：中（Medium）」矛盾。
    # 能力可能是 report_writing 或 report，两个都认（渗透计划常用后者）。
    if not risk or risk.get("risk_level") in (None, "-", ""):
        rw = next((t for t in tasks if t.get("capability") in ("report_writing", "report")), None)
        if rw:
            extracted = _extract_risk_from_report(rw.get("output") or "")
            if extracted:
                risk = extracted
    # 最后兜底：正文既没写「总体风险：X」、也没有 risk_assess 任务时，
    # 从已收集的 findings 严重度推等级。2026-11-17 实测：某项目 25 条 HIGH、
    # 报告正文没写结论句，顶层就显示「综合风险：-（0/100）」——
    # 明明有高危却报「无风险」，比不显示更误导。
    if not risk or risk.get("risk_level") in (None, "-", ""):
        derived = _derive_risk_from_findings(findings)
        if derived:
            risk = derived

    ok_exec = [e for e in executions if e["status"] == "Succeeded"]
    avg = int(sum(e.get("latency_ms") or 0 for e in ok_exec) / len(ok_exec)) if ok_exec else 0
    agents = {a["id"]: a["name"] for a in db.q("SELECT id, name FROM agents")}
    involved = sorted({agents.get(e["agent_id"], e["agent_id"]) for e in executions})

    return {
        "project": project,
        "tasks": tasks,
        "executions": executions,
        "findings": findings,
        "finding_stats": findings_mod.summarize(findings),
        # 验证覆盖度：报告首页要能一眼看出「多少条还没人复现过」，
        # 否则 92 条全 open 的报告看起来和全部核实过的没区别。
        "verify_stats": _verify_stats(project_id),
        "risk": risk,
        "risk_level": risk.get("risk_level", "-"),
        "risk_score": risk.get("risk_score", 0),
        "generated_at": db.now(),
        "stats": {
            "total": len(tasks),
            "completed": sum(1 for t in tasks if t["status"] == "Completed"),
            "failed": sum(1 for t in tasks if t["status"] == "Failed"),
            "executions": len(executions),
            "avg_latency": avg,
            "agents": ", ".join(involved) or "-",
            "mode": project.get("mode") or "heuristic",
            "tokens": quota.project_tokens(project_id),
        },
    }


def fallback(project_id: str, reason: str) -> dict:
    """报告渲染失败时的降级报告。

    以前 render/generate 抛异常只会发一条 report.failed，项目照样收尾 ——
    用户看到「项目结束」却发现报告中心是空的，等于把失败藏起来了。
    这里至少把项目状态、任务明细和失败原因落成一份可读的 Markdown。
    """
    project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,)) or {"name": "项目", "goal": ""}
    tasks = db.q("SELECT * FROM tasks WHERE project_id=? ORDER BY created_at", (project_id,))
    rows = ["| 任务 | 能力 | 状态 | 结论 |", "|---|---|---|---|"]
    for task in tasks:
        rows.append(
            f"| {task.get('title', '')} | {task.get('capability', '')} | {task.get('status', '')} "
            f"| {templates._conclusion_line(task)} |"
        )
    body = "\n".join([
        f"# {project.get('name', '项目')} · 降级报告",
        "",
        f"- 目标：{project.get('goal', '')}",
        f"- 生成时间：{db.now()}",
        f"- **报告渲染失败**：{reason}",
        "",
        "## 任务明细",
        "",
        *rows,
        "",
        "*模板渲染失败，以上为平台按原始任务表生成的降级内容。*",
    ])
    version = int(
        (db.q1("SELECT MAX(version) AS v FROM reports WHERE project_id=?", (project_id,)) or {}).get("v") or 0
    ) + 1
    report_id = db.new_id("rp")
    db.insert(
        "INSERT INTO reports(id, project_id, title, body, version, created_at, template)"
        " VALUES(?,?,?,?,?,?,?)",
        (report_id, project_id, f"{project.get('name', '项目')} · 降级报告 v{version}", body,
         version, db.now(), ""),
    )
    bus.publish(
        "report.fallback",
        "报告模板渲染失败，已生成降级报告",
        project_id=project_id,
        actor="Rabbit Master",
        level="warn",
        payload={"report_id": report_id, "reason": reason[:200]},
    )
    return db.q1("SELECT * FROM reports WHERE id=?", (report_id,)) or {}


def _verify_banner(vs: dict) -> str:
    """报告开头的验证覆盖度声明。

    写在正文最前面而不是某个模板区块里：模板有好几套，逐套改容易漏；
    而「这份报告里有多少条没人复现过」是交付时最该先看到的信息。
    """
    if not vs or not vs.get("total"):
        return ""
    total = int(vs.get("total") or 0)
    unsettled = int(vs.get("unsettled") or 0)
    verified = int(vs.get("verified") or 0)
    rejected = int(vs.get("rejected") or 0)
    if unsettled <= 0:
        return (f"> 验证覆盖度：{verified}/{total} 已复现通过"
                + (f"，{rejected} 条判为不成立" if rejected else "")
                + "。本报告中的发现均已独立复现。\n\n---\n\n")
    pct = round((total - unsettled) / total * 100)
    return (
        f"> **验证覆盖度 {pct}%**：{total} 条发现中已裁决 {verified + rejected} 条"
        f"（复现通过 {verified}、判不成立 {rejected}），**仍有 {unsettled} 条未复现**。\n"
        f"> 未复现的条目请勿直接作为交付结论使用；标记方式见「验证状态」列。\n\n---\n\n"
    )


def generate(project_id: str, polish: bool = False, template: str | None = None) -> dict:
    ctx = build_context(project_id)
    project = ctx["project"]
    template_id = template or db.get_setting("report.default_template", "security")
    body, used = templates.render(template_id, ctx)
    # 验证声明置顶：所有模板统一加，避免逐套模板改漏
    _banner = _verify_banner(ctx.get("verify_stats") or {})
    if _banner:
        body = _banner + body

    # polish 参数保留以兼容调用方签名；平台内置模型已随「规划归主 Agent」移除，
    # 报告一律走纯模板渲染。
    mode_note = "template"

    version = int(
        (db.q1("SELECT MAX(version) AS v FROM reports WHERE project_id=?", (project_id,)) or {}).get("v") or 0
    ) + 1
    label = templates.BUILTIN_META.get(used, (used, ""))[0]
    report_id = db.new_id("rp")
    db.insert(
        "INSERT INTO reports(id, project_id, title, body, version, created_at, template)"
        " VALUES(?,?,?,?,?,?,?)",
        (report_id, project_id, f"{project['name']} · {label} v{version}", body, version,
         db.now(), used),
    )
    bus.publish(
        "report.generated",
        f"报告 v{version} 已生成（{used} / {mode_note}）",
        project_id=project_id,
        actor="Rabbit Master",
        payload={"report_id": report_id, "version": version, "template": used, "mode": mode_note, "length": len(body)},
    )
    db.audit("Rabbit Master", "report.generated", project_id,
             {"report_id": report_id, "version": version, "template": used})
    return db.q1("SELECT * FROM reports WHERE id=?", (report_id,)) or {}
