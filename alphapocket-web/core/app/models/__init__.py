"""SQLAlchemy ORM 模型层（§5.1 PG Schema）。

统一 re-export 十一张表的模型类，供 Alembic env 与后续任务（T1.2/T5.2 等）
以稳定名称 ``from app.models import User, Security, ...`` 引用。

D4/4A：新增 ``RegistrySnapshot``——注册表以 JSON 为唯一可写权威，PG 只存只读快照
（审计/查询，不参与写回路）。
"""
from __future__ import annotations

from app.models.audit import AuditLog
from app.models.base import Base
from app.models.job import Job
from app.models.plan import ExecOrder, RebalancePlan
from app.models.portfolio import Portfolio, Position
from app.models.registry import RegistrySnapshot
from app.models.run import Run, VerifyResult
from app.models.security import Security
from app.models.user import User

__all__ = [
    "Base",
    "User",
    "Security",
    "Portfolio",
    "Position",
    "Job",
    "Run",
    "VerifyResult",
    "RebalancePlan",
    "ExecOrder",
    "AuditLog",
    "RegistrySnapshot",
]
