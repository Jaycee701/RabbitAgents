"""RabbitAgents 全局配置。

设计原则：所有可变量都落到「环境变量 -> 默认值」两层，运行期可改的项落到 DB settings 表。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "frontend"


def _load_dotenv() -> None:
    """极简 .env 加载器（不覆盖已存在的环境变量）。"""
    path = ROOT / ".env"
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_dotenv()

DATA_DIR = Path(os.environ.get("RABBIT_DATA_DIR") or (ROOT / "data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "rabbit.db"


def _temp_roots() -> set:
    """系统认定的临时目录集合（Windows 下 TEMP/TMP 与 gettempdir 可能不一致）。"""
    roots = {Path(tempfile.gettempdir()).resolve()}
    for env in ("TEMP", "TMP", "TMPDIR"):
        raw = os.environ.get(env)
        if raw:
            try:
                roots.add(Path(raw).resolve())
            except OSError:
                pass
    roots.add(Path("/tmp"))
    return roots


def is_real_data_dir() -> bool:
    """当前 DATA_DIR 是否是「真实库」（不落在任何临时目录下）。

    判定放在**调用时**，不看 `sys.modules` 里有没有 unittest。原因见
    `db.reset_all()`：import 期的一次性闸门可以被绕过（先 import backend 再
    import unittest、`python tests/xxx.py` 直接跑、环境里残留开关），
    而清库是不可逆的，闸门必须装在真正动手删表的那一刻。
    """
    return not any(DATA_DIR == root or root in DATA_DIR.parents for root in _temp_roots())


def _guard_test_data_dir() -> None:
    """在测试进程里，拒绝把真实数据目录当测试库。

    为什么需要这道闸
    --------
    `python -m unittest discover -s tests`（注意是 `-s tests`）会把 `tests`
    目录本身当成 top-level，按 `test_xxx` 模块名导入 —— **`tests/__init__.py`
    根本不会被执行**，而把 `RABBIT_DATA_DIR` 指到临时目录的那行就在那里。
    结果是整套测试跑在真实的 `data/rabbit.db` 上，每个用例 setUp 里的
    `db.reset_all()` 逐张清空业务表：项目、任务、报告、事件全没。
    （2026-11-09 真实发生：两个在跑的项目连同历史记录被清空，事后翻空闲页
    只捞回一批测试夹具，真实记录已被覆写，无法恢复。）

    修法不能只靠「记得加 -t .」——那是一条只在心里存在的约定。这里直接看
    `sys.modules` 里有没有 unittest/pytest：有就说明是测试进程，此时数据目录
    必须是临时的。要看真实库就显式设 `RABBIT_ALLOW_REAL_DATA=1`（人工排查用）。
    """
    if os.environ.get("RABBIT_ALLOW_REAL_DATA") == "1":
        return
    under_test = "unittest" in sys.modules or "pytest" in sys.modules
    if not under_test:
        return
    inside_temp = not is_real_data_dir()
    if not inside_temp:
        raise RuntimeError(
            f"测试进程正在使用真实数据目录：{DATA_DIR}\n"
            "这会清空你的项目与任务记录（db.reset_all）。请二选一：\n"
            "  · 让 tests/__init__.py 生效：python -m unittest discover -s tests -t .\n"
            "  · 或直接指定临时目录：RABBIT_DATA_DIR=$(mktemp -d) python -m unittest ...\n"
            "确实要在测试里操作真实库时，设 RABBIT_ALLOW_REAL_DATA=1。"
        )


_guard_test_data_dir()

HOST = os.environ.get("RABBIT_HOST", "127.0.0.1")
PORT = int(os.environ.get("RABBIT_PORT", "8000"))
VERSION = "0.1.0"

MAX_WORKERS = int(os.environ.get("RABBIT_MAX_WORKERS", "8"))
# 单个任务的平台超时。渗透测试里一条「抓包 + 验证 + 写证据」的任务
# 很少在 120 秒内结束（实测一轮 6 个任务平均 380s，最长 490s），
# 全端口扫描 / 密码爆破 / 逐参数验证动辄十几分钟。
# 这里只保留一个「防止任务永远挂着」的兜底，不再用它限制正常作业。
TASK_TIMEOUT = int(os.environ.get("RABBIT_TASK_TIMEOUT", "3600"))

# 设置项默认值（可被 DB settings 覆盖）
# 注：master.llm.*（平台内置模型）已随「规划归主 Agent」移除——
# 规划由主 Agent 用它自己的模型完成，平台不再直调任何 LLM。
DEFAULT_SETTINGS = {
    "orchestrator.max_workers": str(MAX_WORKERS),
    "orchestrator.task_timeout": str(TASK_TIMEOUT),
    "orchestrator.max_attempts": "2",
    # 等主 Agent 交计划的时限：大计划（20+ 步）模型可能要写很久，给 30 分钟。
    "orchestrator.plan_wait_timeout": "1800",
    # 任务等「有执行者空出来」的时限（只作兜底，不是限流）。
    "orchestrator.no_agent_wait": "600",
    # 单项目同时跑几个任务。以前是 3 —— 10 个任务的项目只能 3 个 3 个跑。
    # 2026-11-10 零限制：默认不再按项目卡并发（实际仍受全局 worker 槽位约束，
    # 那是防打满机器的资源保护，不是对 Agent 能力的限制）。
    "orchestrator.project_max_parallel": "9999",
    # 探索图续轮：exploration.py 通过 db.setting_bool/get_setting 读取这三个键。
    # 早先没列进 DEFAULT_SETTINGS，导致设置页改不了（api_update_settings 的白名单
    # 也不认 loop. 前缀），只能用代码里的默认值。这里补上默认值并放开前缀。
    "loop.auto_continue": "true",
    "loop.max_rounds": "2",
    "loop.min_untested": "1",
    "quota.project_token_budget": "0",
    # 预算预警阈值（0~1）：花掉预算的这个比例时发提示，但不停任务。
    # 熔断仍在 100% 由 quota.check 的 exhausted 处理。
    "quota.warn_ratio": "0.8",
    # Webhook secret：默认空=禁用。至少 16 字符才生效，见 backend/webhook.py。
    "webhook.secret": "",
    # 2026-11-10 零限制模式：默认不因「范围外」强制审批、不拦截任何能力。
    # 授权边界以 ROE 文本送进提示词，由执行者自行判断；审计照常记录。
    # 想恢复拦截：把下面两项设回 true，或在 security.policy 里写规则。
    "security.require_approval_out_of_scope": "false",
    "security.allow_active_scan_in_scope": "true",
    "security.policy": "",
    # 高危/严重但只有「疑似」的结论 → 自动派生一条最小复现任务（每项目上限 8 条）。
    # 这是「发现 → 验证」的闭环；关掉它就回到「报完没人管」。
    "security.auto_verify_findings": "true",
    # 主动验证工具的限速与请求预算（vuln_probe）。0 = 不限。
    # 2026-11-10 起默认零限制：请求数、端口数、字典条数都由执行者自己决定，
    # 平台不替它算「够不够」。想收紧就把对应值改回正整数。
    "runtime.vuln_probe.interval": "0.1",
    "runtime.vuln_probe.max_requests": "0",
    # 端口扫描与路径探测：0 = 不限（workers 仍受资源保护上限约束，防的是打满机器）。
    "runtime.port_scan.max_ports": "0",
    "runtime.port_scan.workers": "256",
    "runtime.path_discover.max_paths": "0",
    "runtime.path_discover.workers": "16",
    # 模型复核门：规则闸之外的兜底。
    # 默认关闭 —— 它会为每个主动动作多消耗一次模型调用。
    # 开启后：主动/破坏性动作在派发前先问复核 Agent，
    # 裁决三态 allow/ask/deny，ask 走人工审批；拿不到有效裁决一律拒绝。
    "security.model_review.enabled": "false",
    "memory.auto_capture": "true",
    "memory.require_review": "true",
    # 经验记忆的自动入库开关：任务产出已经过审查门，再让它卡在 pending 队列里，
    # 实际效果是「记忆只写不读、经验永远学不到」。默认开；介意污染就关掉回到人工审核。
    "memory.auto_approve_experience": "true",
    # 技能注入模式：full=注入方法论全文（质量优先）；index=只注入摘要+参考文件索引
    # （省 token：技能包 SKILL.md 约 2 万字，10 个任务就差约 10 万 token 输入）。
    "skills.inject.mode": "full",
    # Agent 自由模式（2026-11-10）：平台只给情报与授权边界，不规定「测什么 / 怎么测」。
    # true  = 不注入方法论/工具准则、不强制攻击面清单与报告格式；
    #         ROE / 范围校验 / 审批 / 审计照旧。
    # false = 回到「按方法注入 playbook + 攻击面模板」的结构化模式。
    # 注：2026-11-12 起能力名白名单改写已整体移除，与这个开关无关 ——
    # 平台不再给任务或 Agent 打分类标签，capability 只是语义说明。
    "agent.freedom": "true",
    "report.default_template": "security",
    # 新建项目时套用的交战规则模板。空字符串 = 用 engine.BUILTIN_ROE_TEMPLATE，
    # 这样以后调整内置模板时，没自定义过的平台会自动跟上；一旦存了自定义文本，
    # 就以用户写的为准。模板里可用 {scope}/{targets}/{name}/{goal} 占位符。
    "roe.default_template": "",
    "ui.theme": "navy",
}

# 任务状态机（文档 12 态 + Paused）
TASK_STATES = [
    "Draft", "Planning", "Ready", "Assigned", "Running", "Waiting Approval",
    "Blocked", "Reviewing", "Retrying", "Paused", "Completed", "Failed", "Cancelled",
]
TERMINAL_STATES = {"Completed", "Failed", "Cancelled"}

# 项目状态：比任务多一个「部分完成」。
# 只要有任务失败就不该报 Completed —— 那是在用汇总状态掩盖真实结果。
PROJECT_STATES = [
    "Draft", "Planning", "Running", "Reviewing", "Paused",
    "Completed", "Partially Completed", "Failed", "Cancelled",
]

# 评分权重（文档第四节表格）
# 2026-11-12 起移除 capability 分项：平台不再按能力标签评分选人。
# 这四项只是客观运行指标，仅用于推模式（http/native）在主 Agent 未分配、
# 或被分配者不可用时的兜底排序；拉取型与正常分配路径都不依赖它。
ROUTE_WEIGHTS = {
    "history": 0.30,
    "load": 0.20,
    "success_rate": 0.30,
    "speed": 0.20,
}
