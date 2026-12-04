"""Reviewer：审查执行结果质量。

设计原则（2026-11-09 调整）
==========================
**审查只负责「这活到底干了没有」，不负责「必须按我想的格式交」。**

以前这里把不少「形态不合我意」当成不通过：外部 Agent 只交了落盘路径、
没给 `addresses/open/found` 这些原生工具的字段、主动验证没写 findings 清单……
结果是任务被判失败、自动重发、再失败，用户看到的是「Agent 明明干了活，
平台一直说它没干」。实测一轮渗透里 3 个任务就是这样被反复打回。

现在的分界：
- **阻断（passed=False）**：执行器返回失败、完全空产出、只有内置执行器的占位句。
  这几种是「真的什么都没交付」，放过就等于伪造完成。
- **提示（warnings）**：缺原生字段、只交了文件路径、主动验证没写 findings、
  高危没附原始请求响应、交付物形态不符…… 全部记录 + 进事件流，
  但**不阻断、不重试**。质量信号留给报告与人工复核，不替 Agent 判死刑。

原生字段（`REQUIRED_DATA`）只在**原生执行器**的产出上校验 —— 外部 CLI
Agent 不返回 `data.addresses` 这种结构化字段，拿它去要求对方是拿错尺子量人。
"""
from __future__ import annotations

import re

from .. import findings as findings_mod

REQUIRED_DATA = {
    "http_probe": ("status", "url"),
    "header_audit": ("score", "missing"),
    "port_scan": ("open", "scanned"),
    "path_discover": ("found",),
    "recon": ("addresses",),
    "risk_assess": ("risk_score", "risk_level"),
}

# 「只回了落盘路径」：平台现在会把文件读回（见 backend/artifacts.py），
# 读不到才提示 —— 仅提示，不阻断。
_ARTIFACT_ONLY = re.compile(
    r"^\s*(?:successfully\s+wrote|wrote|saved|written|已写入|已保存|已生成|文件已写入|写入成功)",
    re.IGNORECASE,
)
_NEGATIVE_MARKERS = ("未发现", "不存在", "未确认", "阴性", "无漏洞", "not vulnerable",
                     "no finding", "nothing found", "未命中")


def _too_short(output: str, task: dict) -> bool:
    """产出是否短到「明显没干活」。

    踩过的坑：早期写死 `len(output) < 8`，于是「只回复三个字：已就绪」这种
    任务必然被判「输出过短」—— 任务要求的就是三个字，产出三个字却不算完成，
    汇总节点因此永远过不了审查、项目卡死。
    现在两头都看：
    - 任务自己在 acceptance/deliverable 里声明了「几个字」→ 按它声明的要求判，
      达到字数就算合格（这种任务本来就不该有实质内容）；
    - 否则要求至少 8 个字符（沿用原阈值），并且中文字符按 1.5 计权 ——
      中文一个字的信息量约等于英文一个词，用字节长度比会误伤简短结论。
    """
    text = (output or "").strip()
    if not text:
        return True
    # 任务明说了「N 个字/字符」→ 按声明判，只要达标就不算短
    declared = " ".join(str(task.get(k) or "") for k in ("acceptance", "deliverable", "objective"))
    need = 0
    m = re.search(r"(\d+)\s*个?\s*(?:汉字|字|字符)", declared)
    if m:
        try:
            need = max(1, int(m.group(1)))
        except ValueError:
            need = 0
    if not need:
        # 中文数字也要认：「三个汉字」「两个字」在任务描述里很常见，
        # 只认阿拉伯数字的话这条规则等于没写（实测被这个坑掉过一次）。
        cn = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        m2 = re.search(r"([一两二三四五六七八九十]+)\s*个?\s*(?:汉字|字|字符)", declared)
        if m2:
            need = cn.get(m2.group(1), 0)
    if need and len(text) >= need:
        return False
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    weighted = len(text) + cjk * 0.5
    return weighted < 8


def _is_native(result: dict, capability: str) -> bool:
    """这次产出是不是平台内置工具跑的。

    `NativeRuntime` 会在 `data.tool` 里写明能力名；外部 CLI Agent 不返回这个字段。
    不能按「capability 在 REQUIRED_DATA 里」判断 —— 同一个 capability 既可能由
    原生工具跑，也可能由外部 Agent 跑，那样会把外部 Agent 也套上原生字段要求。
    """
    data = result.get("data") or {}
    if not isinstance(data, dict):
        return False
    return str(data.get("tool") or "") == str(capability or "")


def _unrestricted() -> bool:
    """零限制模式：形态问题不阻断（执行器客观失败除外）。"""
    from .. import db
    try:
        return str(db.get_setting("agent.freedom", "true")).strip().lower() not in ("0", "false", "no", "off")
    except Exception:  # noqa: BLE001
        return True


def _looks_like_tool_residue(output: str, task: dict) -> bool:
    """输出是不是「工具回显」而不是结论。

    2026-11-17 实测坑：侦察任务输出 `"41\\nsaved"`（9 个字符）被判 Completed，
    findings 0 条。那不是结论，是某条命令的残留回显 —— `_too_short` 判不出来
    是因为 9 > 8 个字符阈值，而它确实「够长」。

    同时满足以下条件才判（宁可漏、不可误伤）：
      · 短：< 100 字符（真结论再短也会带一句说明）
      · 无中文：纯英文/数字（中文报告才有信息量）
      · 无结构：没有 Markdown 标记、JSON 括号、冒号、编号列表
      · 任务没明说「只回复几个字」——那种短回复是合法交付
    """
    text = (output or "").strip()
    if not text or len(text) >= 100:
        return False
    declared = " ".join(str(task.get(k) or "") for k in
                        ("acceptance", "deliverable", "objective", "description"))
    # 任务明确要「只回复/仅输出」→ 短是要求，不是缺陷
    if re.search(r"(只|仅)\s*(需)?\s*(回复|输出|回答|给出)", declared):
        return False
    if re.search(r"(\d+)\s*个?\s*(?:汉字|字|字符)", declared):
        return False
    if re.search(r"[\u4e00-\u9fff]", text):
        return False
    # 有结构化痕迹说明是整理过的结果（列表/表格/JSON/编号）
    if re.search(r"[#*\-|:{}\[\]]|\n\s*[-*]|\n\s*\d+[.)]", text):
        return False
    return True


def review(task: dict, result: dict) -> dict:
    blocking: list[str] = []
    warnings: list[str] = []
    output = str(result.get("output") or "").strip()
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    capability = task.get("capability") or ""

    if not result.get("ok", True):
        blocking.append("执行器返回失败状态")
    if not output:
        blocking.append("输出为空")
    elif _too_short(output, task):
        blocking.append("输出过短，缺乏实质内容")
    elif _looks_like_tool_residue(output, task):
        # 这类输出会被自由模式降级放行成 Completed，下游却拿不到任何结论
        # （复核节点只能对着 "41\nsaved" 猜）。所以给一个独立文案，
        # 下面自由模式的降级白名单里会显式放过它。
        blocking.append("输出疑似工具残留，未形成结论")
    elif _ARTIFACT_ONLY.match(output) and len(output) < 400:
        # 文件内容会被 backend/artifacts.py 读回；读不回来才提示（不阻断）
        warnings.append("只返回了落盘路径，未给出结论正文（文件若在仓库内会被自动读回）")

    # ---- 原生工具的结构化字段：只对原生执行器校验 ----
    if _is_native(result, capability):
        for key in REQUIRED_DATA.get(capability, ()):
            # 只校验字段是否存在：空列表（例如没扫到开放端口）是合法结果
            if key not in data or data.get(key) is None:
                warnings.append(f"缺少原生工具字段：{key}")

    # ---- 主动验证类：没有 findings / 阴性结论 → 提示（不阻断）----
    if capability in ("vuln_probe", "exploit"):
        found = findings_mod.from_result(result)
        negative = any(marker in output for marker in _NEGATIVE_MARKERS)
        if not found and not negative:
            warnings.append("主动验证类任务没给 findings 清单，也没写「已测什么、为何未发现」")
        for item in found:
            if item.get("severity") in ("critical", "high") and not findings_mod.has_evidence(item):
                warnings.append(
                    f"高危结论「{item.get('title')}」没有原始请求/响应证据（报告里会标待核实）"
                )
                break

    # ---- findings 形状 ----
    if isinstance(data.get("findings"), (str, int, float)):
        warnings.append("findings 必须是数组（不是字符串/数字）")

    # ---- 交付物形态 ----
    deliverable = (task.get("deliverable") or "").strip()
    if deliverable and output:
        needs_table = "表格" in deliverable or "对照表" in deliverable
        if needs_table and "|" not in output:
            warnings.append(f"交付物要求「{deliverable}」，但产出里没有表格结构")
        needs_sections = "报告" in deliverable and "章节" in deliverable
        if needs_sections and output.count("##") < 1:
            warnings.append(f"交付物要求「{deliverable}」，但产出缺少章节结构")

    # ---- 占位输出：这是唯一「内容造假」的形态，必须阻断 ----
    stripped = output.strip()
    if capability == "analysis" and (
        stripped.startswith("汇总 0 个上游结论") or "无专用工具，执行通用流程" in stripped
    ):
        blocking.append("只有占位输出（无上游数据 / 无对应工具），不能算完成")
    elif capability in ("report_writing", "report") and stripped.startswith("汇总 0 个上游结论"):
        blocking.append("汇总节点没有任何上游产出，不能算完成")
    if re.match(r"^\[[^\]]*\]\s*由 Native Agent 完成（无专用工具，执行通用流程）\s*$", stripped):
        blocking.append("只有占位输出（无对应工具），不能算完成")

    # ---- 零限制模式 ----
    # 除「执行器客观返回失败」外，平台不再以空产出/过短/占位句判 Agent 没交付，
    # 这些形态问题全部降为提示：不阻断、不重试。
    # 失败状态必须保留 —— 否则执行通道挂了（如 HCS_E_SERVICE_NOT_AVAILABLE）
    # 的任务会被标成 Completed，那不是自由，是把故障藏起来。
    if _unrestricted() and blocking:
        # 「工具残留」不在降级白名单里：它和「输出短」性质不同 ——
        # 短结论还能用，残留回显是压根没有交付，放行等于让下游对着一串
        # 无意义字符做复核。这一条要保留为阻断，让它重试/改派。
        keep_always = ("执行器返回失败状态", "输出疑似工具残留，未形成结论")
        keep = [b for b in blocking if b in keep_always]
        demoted = [b for b in blocking if b not in keep_always]
        if demoted:
            warnings = demoted + warnings
            blocking = keep

    passed = not blocking
    score = 100 - len(blocking) * 22 - len(warnings) * 4
    if not passed:
        score = min(score, 60)
    issues = (blocking + warnings)[:8]
    verdict = "通过" if passed else "；".join(blocking[:3]) or "未通过"
    if passed and warnings:
        verdict = f"通过（{len(warnings)} 条提示）"
    return {
        "passed": passed,
        "score": max(0, min(100, score)),
        "issues": issues,
        "warnings": warnings[:8],
        "blocking": blocking[:8],
        "verdict": verdict,
    }
