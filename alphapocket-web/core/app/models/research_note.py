"""research_notes 表模型（结构化研究笔记，P0）。

设计：一个分析档案对应一份笔记（``aid`` 唯一，upsert 语义），正文为 JSONB
``content``——模板固定七段：结论 / 论点 / 证据 / 估值 / 催化 / 风险 / 跟踪项。
``rating`` 为「结论评级」冗余列，供列表徽章与筛选，免解 JSON；``secid`` 冗余自档案，
便于按标的检索。不建外键（与 analysis_profiles 同口径：aid 语义引用）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ResearchNote(Base):
    """结构化研究笔记；``content`` 结构见 ``app.services.notes.NoteContent``。"""

    __tablename__ = "research_notes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    aid: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    secid: Mapped[str] = mapped_column(Text, nullable=False)
    rating: Mapped[str | None] = mapped_column(Text)
    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
