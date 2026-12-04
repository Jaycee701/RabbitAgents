"""测试包：把数据目录指到临时目录，避免污染真实 data/。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 强制覆盖，不用 setdefault：外部残留的 RABBIT_DATA_DIR 曾经让测试碰到真实库。
# 测试进程永远用自己的临时目录，这条不商量。
os.environ["RABBIT_DATA_DIR"] = tempfile.mkdtemp(prefix="rabbit_test_")
os.environ.pop("RABBIT_ALLOW_REAL_DATA", None)
# 桥子进程会写 worker_id 状态文件；同样指到临时目录，别再弄脏 tools/.bridge/。
os.environ["RABBIT_BRIDGE_STATE_DIR"] = str(
    Path(os.environ["RABBIT_DATA_DIR"]) / "bridge-state"
)

# 测试进程跑「可回退的结构化模式」：700+ 既有用例验证的都是带拦截的旧行为
# （工具黑名单 / 禁用网段 / 范围外审批 / 审查门阻断 / playbook 注入）。
# 产品默认 agent.freedom=true（零限制，见 config.py / policy.py 的新默认值），
# 新行为由 test_agent_freedom.py 与 test_zero_limits.py 显式设 true 覆盖。
# 集中在这里改 DEFAULT_*，比给几十个用例逐个打补丁清楚，也不会漏。
from backend import config as _cfg, policy as _pol  # noqa: E402

_cfg.DEFAULT_SETTINGS.update({
    "agent.freedom": "false",
    "security.require_approval_out_of_scope": "true",
    "runtime.vuln_probe.max_requests": "2000",
})
_pol.DEFAULT_POLICY["tools"]["deny"] = ["shell", "reverse_shell", "ddos"]
_pol.DEFAULT_POLICY["targets"]["deny_cidr"] = ["169.254.0.0/16", "0.0.0.0/8"]
_pol.DEFAULT_POLICY["targets"]["deny_ports"] = [22, 23, 3389]


def structured(fn):
    """把单个用例固定到「结构化模式」（agent.freedom=false），退出时恢复。

    2026-11-10 起平台默认自由模式：不注入方法论、不改写能力名、不设步数模板。
    少数用例验证的恰恰是旧的结构化行为（能力白名单 / playbook 注入 / 攻击面模板 /
    64 步上限），需要显式回退。用装饰器而不是改类 setUp，是为了精确到方法，
    且 finally 里恢复，不会把 false 泄漏给后面跑的用例。
    """
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from backend import db
        db.init_db()
        db.set_setting("agent.freedom", "false")
        try:
            return fn(*args, **kwargs)
        finally:
            db.set_setting("agent.freedom", _cfg.DEFAULT_SETTINGS["agent.freedom"])
    return wrapper

# 测试里不联网打模型：平台本身已不再直调任何 LLM（规划归主 Agent），
# 这两行是历史残留，留着只为让老的环境变量不起作用，无害但已无必要。


def frontend_js() -> str:
    """前端全部脚本拼接（app.js 按域拆成 app-*.js 后的测试数据源）。

    测试原本直接读 app.js 源码做结构断言；拆成 8 片后改成读拼接全文，
    断言逻辑不用动 —— 它们关心的是「代码里有没有这段」，不是「在哪个文件」。
    """
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent.parent / "frontend"
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(root.glob("app-*.js")))
