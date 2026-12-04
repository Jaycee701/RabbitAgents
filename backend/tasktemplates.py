"""任务模板市场（优化建议 #3 + 用户自定义）。

catalog.py 是「Agent 目录」——扫本机装了哪些 CLI、写 bridges.json；
这里补的是「任务模板」——一份可直接拿来建项目的目标/ROE/配置组合。

内置模板（_PRESETS）只读，写死在代码里；用户自定义模板存 settings 的 JSON
数组，可增删改。内置模板点「改」会 clone 成自定义副本再编辑，不动代码里的原件。
apply 走现有 POST /api/projects 的字段，不绕开任何校验（授权目标仍必填）。
"""
from __future__ import annotations

from typing import Any

from . import db

# 每条模板：id / 名称 / 分类 / 目标描述 / 默认 goal 模板 / ROE 补充 / 建议设置 / 标签
# goal 里的 {targets} 由前端用用户填的目标替换；不在这里硬编码任何目标。
_PRESETS: list[dict[str, Any]] = [
    {
        "id": "web-pentest",
        "name": "Web 应用渗透测试",
        "category": "安全评估",
        "description": "按 OWASP 思路覆盖信息收集、认证、越权、注入、文件上传与会话安全",
        "goal": "对 {targets} 开展授权范围内的 Web 应用安全评估：\n"
                "1) 信息收集与技术栈识别；2) 认证与会话机制；3) 越权与访问控制；\n"
                "4) 注入类（SQL/XSS/模板）；5) 文件上传与路径穿越；6) 安全配置核查。\n"
                "每个结论给出可复现的最小步骤与原始请求/响应证据，不做破坏性操作。",
        "roe": "仅对授权目标做非破坏性验证；不使用拒绝服务、不批量爆破账号、"
               "不修改生产数据；发现高危立即记录并继续验证最小复现。",
        "settings": {"security.auto_verify_findings": "true"},
        "tags": ["Web", "OWASP", "授权测试"],
    },
    {
        "id": "api-security",
        "name": "API 接口安全审计",
        "category": "安全评估",
        "description": "聚焦 JWT/鉴权、对象级越权、参数污染与速率限制",
        "goal": "审计 {targets} 的 API 接口安全：梳理端点与鉴权方式，"
                "验证 BOLA/IDOR、JWT 缺陷、参数污染、批量赋值与速率限制；"
                "每个问题给出具体端点、请求样本与影响面。",
        "roe": "使用自己注册的测试账号；不触碰他人数据；不对写接口做批量污染。",
        "settings": {},
        "tags": ["API", "鉴权", "越权"],
    },
    {
        "id": "code-review",
        "name": "代码安全审查",
        "category": "工程",
        "description": "静态审查常见漏洞模式、密钥泄露与依赖风险",
        "goal": "对 {targets} 做安全代码审查：注入点、反序列化、命令执行、"
                "硬编码凭据、危险依赖版本与配置缺陷；按文件:行号给出问题与修复建议，"
                "只报告实际存在于代码中的风险。",
        "roe": "只读审查；不执行仓库内的未知脚本；不把凭据原文写进报告。",
        "settings": {"agent.freedom": "true"},
        "tags": ["代码", "SAST", "凭据"],
    },
    {
        "id": "data-analysis",
        "name": "数据分析与可视化",
        "category": "工程",
        "description": "结构化数据探索、清洗、统计与结论提炼",
        "goal": "对 {targets} 做数据分析：先理解字段语义与数据质量，"
                "再做统计汇总与异常识别，最后给出可执行的结论；"
                "所有数字标注来源与计算口径，不臆测缺失数据。",
        "roe": "只读分析；不修改源数据；不把敏感字段原文写入输出。",
        "settings": {},
        "tags": ["数据", "统计", "可视化"],
    },
    {
        "id": "recon-passive",
        "name": "被动信息收集",
        "category": "安全评估",
        "description": "仅用公开来源梳理资产、子域、指纹与暴露面",
        "goal": "对 {targets} 做被动信息收集：公开 DNS、证书透明日志、"
                "搜索引擎结果与公开指纹；只记录可公开验证的事实，不主动探测目标。",
        "roe": "严格被动：不向目标发送任何请求；只使用公开数据源。",
        "settings": {"agent.freedom": "true"},
        "tags": ["OSINT", "被动", "资产"],
    },
    {
        "id": "report-writing",
        "name": "报告撰写与复核",
        "category": "交付",
        "description": "把已有发现整理成结构化报告并交叉验证结论",
        "goal": "基于 {targets} 已有发现撰写结构化报告：执行摘要、风险分级总表、"
                "逐条复现步骤与证据、修复建议；复核每条结论是否有证据支撑，"
                "无证据的推断明确标注为待验证。",
        "roe": "不新增未经证实的发现；证据原文照录不修饰。",
        "settings": {},
        "tags": ["报告", "复核", "交付"],
    },
    {
        "id": "compliance-check",
        "name": "合规基线核查",
        "category": "交付",
        "description": "对照基线检查配置与文档缺口",
        "goal": "对 {targets} 做合规基线核查：按通用安全基线逐项核对配置与文档，"
                "输出符合/不符合/不适用三态清单与整改建议；每项标注依据条款。",
        "roe": "只读核查；结论必须引用具体配置项或文档位置。",
        "settings": {},
        "tags": ["合规", "基线", "核查"],
    },
    {
        "id": "threat-model",
        "name": "威胁建模",
        "category": "安全评估",
        "description": "梳理信任边界、攻击面与潜在威胁路径",
        "goal": "对 {targets} 做威胁建模：识别信任边界、关键资产、入口点与数据流，"
                "按 STRIDE 分类列出威胁与现有缓解措施；给出风险优先级建议。",
        "roe": "基于可见信息建模；不把推测当事实，标注每条假设。",
        "settings": {},
        "tags": ["威胁建模", "STRIDE", "设计"],
    },
]


# 用户自定义模板存 settings 里的一个 JSON 数组（零新表、零迁移）。
# 模板数量不会上千，每次全量读写没有性能问题。
_CUSTOM_KEY = "task_templates.custom"
_FIELDS = ("name", "category", "description", "goal", "roe", "settings", "tags")


def _custom() -> list[dict[str, Any]]:
    raw = db.get_setting(_CUSTOM_KEY, "") or ""
    try:
        data = db.jloads(raw, [])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    # 归一每个字段：脏数据（老版本、手工改过 settings）缺字段时
    # 不能让 brief()/apply_template() 直接 KeyError 崩掉整个模板页。
    out: list[dict[str, Any]] = []
    for x in data:
        if not isinstance(x, dict) or not x.get("id"):
            continue
        item = dict(x)
        item["id"] = str(x["id"])
        item["name"] = str(x.get("name") or "未命名模板")
        item["goal"] = str(x.get("goal") or "")
        item["roe"] = str(x.get("roe") or "")
        item["description"] = str(x.get("description") or "")
        item["category"] = str(x.get("category") or "自定义")
        item["settings"] = x.get("settings") if isinstance(x.get("settings"), dict) else {}
        item["tags"] = [str(t) for t in (x.get("tags") or [])] if isinstance(x.get("tags"), list) else []
        item["custom"] = True
        out.append(item)
    return out


def _save_custom(items: list[dict[str, Any]]) -> None:
    db.set_setting(_CUSTOM_KEY, db.jdumps(items))


def _is_builtin(tid: str) -> bool:
    return any(t["id"] == tid for t in _PRESETS)


def list_templates() -> list[dict[str, Any]]:
    """返回模板清单（不含完整 goal 正文，列表页用）。内置在前，自定义在后。"""
    def brief(t: dict) -> dict:
        return {
            "id": t["id"], "name": t["name"], "category": t["category"],
            "description": t["description"], "tags": list(t.get("tags") or []),
            "custom": bool(t.get("custom")),
        }
    return [brief(t) for t in _PRESETS] + [brief(t) for t in _custom()]


def get_template(tid: str, include_custom: bool = True) -> dict[str, Any] | None:
    t = next((x for x in _PRESETS if x["id"] == tid), None)
    if t:
        return {**t, "custom": False}
    if include_custom:
        t = next((x for x in _custom() if x["id"] == tid), None)
        if t:
            return {**t, "custom": True}
    return None


def save_template(data: dict[str, Any], tid: str = "") -> tuple[str, str]:
    """新增或更新自定义模板，返回 (id, 状态)。内置模板不可直接改。

    tid 非空 = 更新该自定义模板；tid 空 = 新建（自动生成 id）。
    内置模板想改必须走 clone：前端复制成自定义再编辑。
    """
    if tid and _is_builtin(tid):
        return "", "builtin_readonly"
    items = _custom()
    if tid:
        idx = next((i for i, x in enumerate(items) if x["id"] == tid), -1)
        if idx < 0:
            return "", "not_found"
        cur = items[idx]
    else:
        cur = {"id": db.new_id("tpl"), "custom": True}
    for f in _FIELDS:
        if f in data:
            cur[f] = data[f]
    # 必填校验：name/goal 不能空，否则建项目时没内容可用
    if not str(cur.get("name") or "").strip() or not str(cur.get("goal") or "").strip():
        return "", "name_and_goal_required"
    cur["name"] = str(cur["name"]).strip()[:120]
    cur["goal"] = str(cur["goal"]).strip()[:8000]
    cur["roe"] = str(cur.get("roe") or "").strip()[:8000]
    cur["description"] = str(cur.get("description") or "").strip()[:500]
    cur["category"] = str(cur.get("category") or "自定义").strip()[:40]
    cur["settings"] = cur.get("settings") if isinstance(cur.get("settings"), dict) else {}
    cur["tags"] = [str(x) for x in (cur.get("tags") or [])][:8]
    cur["custom"] = True
    if tid:
        items[idx] = cur
    else:
        items.append(cur)
    _save_custom(items)
    return str(cur["id"]), "ok"


def clone_template(tid: str) -> tuple[str, str]:
    """把内置模板复制一份成可编辑的自定义模板，返回 (新 id, 状态)。"""
    src = get_template(tid)
    if not src:
        return "", "not_found"
    new_id = db.new_id("tpl")
    clone = {f: src.get(f) for f in _FIELDS}
    clone["id"] = new_id
    clone["custom"] = True
    clone["name"] = str(clone.get("name") or "") + "（副本）"
    items = _custom()
    items.append(clone)
    _save_custom(items)
    return new_id, "ok"


def delete_template(tid: str) -> str:
    """删除自定义模板。内置模板不可删。"""
    if _is_builtin(tid):
        return "builtin_readonly"
    items = _custom()
    left = [x for x in items if x["id"] != tid]
    if len(left) == len(items):
        return "not_found"
    _save_custom(left)
    return "ok"


def apply_template(tid: str, targets: list[str] | str) -> dict[str, Any] | None:
    """把模板套到目标上，产出可直接喂给 POST /api/projects 的字段。

    targets 支持字符串（逗号/换行/分号分隔）或列表，与项目创建接口一致。
    """
    t = get_template(tid)
    if not t:
        return None
    if isinstance(targets, str):
        import re
        tgts = [x.strip() for x in re.split(r"[,\n;]", targets) if x.strip()]
    else:
        tgts = [str(x).strip() for x in (targets or []) if str(x).strip()]
    joined = ", ".join(tgts) or "{targets}"
    return {
        "name": f"{t['name']} · " + (tgts[0][:24] if tgts else "新项目"),
        "goal": t["goal"].replace("{targets}", joined),
        "targets": tgts,
        "roe": t["roe"],
        "settings": dict(t["settings"]),
        "template_id": t["id"],
    }
