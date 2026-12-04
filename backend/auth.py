"""本地访问身份。

单机控制台，**不设令牌门禁**：任何本机请求都以 admin 身份执行，打开即用，
不生成 token、不需要贴 token、SSE 也不用带查询串令牌。

真正拦事的是另外三层，与令牌无关：
`policy`（工具/网段/端口/时间窗硬拒绝）→ `security`（授权范围 + 风险分级 + 审批时效）
→ `audit`（每次动作留痕）。
"""
from __future__ import annotations

ROLE_LEVEL = {"viewer": 1, "operator": 2, "admin": 3}

LOCAL_IDENTITY = {"id": "local", "name": "local", "role": "admin"}


def identity() -> dict:
    """当前访问者身份。单机模式下恒为本地 admin。"""
    return dict(LOCAL_IDENTITY)
