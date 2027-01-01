"""registry_snapshots 表模型（D4/4A：注册表只读镜像）。

JSON 是注册表**唯一可写权威**（``<ws>/sandbox/repo/factors/registry.json``，
离线 CLI/MCP 直接写、``ap push`` 做因子门禁）；PG 侧只存**只读快照**，用于审计
（谁在哪个 commit 改了什么）与 Web 查询，不参与任何写入回路。

写入时机：同步链（``data_sync.sync_workspace``）结束后按 HEAD commit 幂等对齐；
没有 push 事件总线，故不是严格"push 瞬间"，而是"下一次同步/对账时补齐"。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RegistrySnapshot(Base):
    """``factors/registry.json`` 的只读镜像（按 commit 唯一，幂等 upsert）。"""

    __tablename__ = "registry_snapshots"
    __table_args__ = (Index("idx_registry_snapshot_created", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    #: 写入时的版本面 commit id（``<ws>/remote/refs.json`` 的 main）；无版本面时为 "worktree"
    commit: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    #: 注册表全文（与盘上 JSON 语义等价的解析结果；逐字节比对请用 sha256 字段）
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: 盘上文件字节的 sha256（一致性校验用：与 registry.json 现算哈希对比）
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    #: 来源：sync / reconcile / manual
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'sync'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
