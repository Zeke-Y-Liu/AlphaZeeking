"""research_notes 表（结构化研究笔记，P0）

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-29

- 新增 ``research_notes``：aid(唯一) / secid / rating / content(JSONB) / 时间戳；
- 一个分析档案一份笔记（``PUT /analysis/{aid}/note`` upsert）；
- 不建外键（aid 语义引用 analysis_profiles，与其对 securities 的口径一致）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_notes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("aid", sa.Text(), nullable=False, unique=True),
        sa.Column("secid", sa.Text(), nullable=False),
        sa.Column("rating", sa.Text(), nullable=True),
        sa.Column("content", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("research_notes")
