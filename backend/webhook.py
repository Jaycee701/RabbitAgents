"""外部事件触发（优化建议 #5）：带 secret 认证的 webhook → 启动项目。

安全边界（这不是玩具接口，必须守住）：
- secret 从设置项读（``webhook.secret``），**默认空 = 功能关闭**，不给攻击者
  留一个"没配也能用"的入口。
- 用 hmac.compare_digest 常量时间比较，避免时序侧信道。
- secret 至少 16 字符才生效，短 secret 直接拒绝（防止设个 "a" 就上线）。
- 不回显 secret；失败统一 401，不告诉对方是"token 错"还是"没配置"。
- 只触发**已存在**项目的 launch，不接受外部传 goal/targets（防止借平台跑任意任务）。
"""
from __future__ import annotations

import hmac
from typing import Any

from . import db

MIN_SECRET_LEN = 16


def secret() -> str:
    return str(db.get_setting("webhook.secret", "") or "").strip()


def enabled() -> bool:
    s = secret()
    return len(s) >= MIN_SECRET_LEN


def verify(token: str) -> bool:
    """常量时间比较。未启用或 token 缺失一律 False。"""
    s = secret()
    if not s or len(s) < MIN_SECRET_LEN:
        return False
    if not token:
        return False
    return hmac.compare_digest(s, str(token))


def parse_github_pr(payload: dict[str, Any]) -> dict[str, Any]:
    """从 GitHub pull_request webhook 提取结构化信息。

    不执行任何动作，只把负载压成简短的触发上下文 —— 真正的任务由项目自己的
    goal 决定，外部只能提供"哪个仓库、哪个 PR、标题是什么"这类事实。
    """
    pr = (payload or {}).get("pull_request") or {}
    repo = (payload or {}).get("repository") or {}
    action = str((payload or {}).get("action") or "")
    return {
        "event": "github.pull_request",
        "action": action,
        "repo": str(repo.get("full_name") or ""),
        "pr_number": pr.get("number"),
        "title": str(pr.get("title") or "")[:200],
        "url": str(pr.get("html_url") or "")[:500],
        "base_ref": str((pr.get("base") or {}).get("ref") or ""),
        "head_ref": str((pr.get("head") or {}).get("ref") or ""),
    }


def trigger_context(payload: dict[str, Any]) -> dict[str, Any]:
    """识别负载类型，产出可写进事件的简短上下文。"""
    if isinstance(payload, dict) and isinstance(payload.get("pull_request"), dict):
        return parse_github_pr(payload)
    # 通用 webhook：只保留白名单字段，不把外部任意 JSON 塞进事件/上下文
    return {
        "event": str((payload or {}).get("event") or "webhook"),
        "message": str((payload or {}).get("message") or "")[:500],
        "source": str((payload or {}).get("source") or "external")[:200],
    }
