"""Rabbit Master 逻辑子模块包。

注意：文档明确「这些是主 Agent 的逻辑子模块，不是另外创建八个独立 Agent」，
因此这里全部是 RabbitMaster 内部组件，共享同一个决策上下文。
"""
from .core import RabbitMaster, master  # noqa: F401
