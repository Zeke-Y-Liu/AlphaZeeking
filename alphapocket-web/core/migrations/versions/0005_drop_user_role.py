"""users.role 下线（P1 单用户收敛）

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29

系统定位为单用户：``role`` 自引入起从未被任何鉴权路径校验（装饰性字段），
连同模型/令牌 claim 一并删除。已签发的 access/refresh 令牌含多余 ``role`` claim
不受影响（解码只读 ``sub``/``uid``/``typ``/``exp``），到期自然换新。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("users", "role")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("role", sa.Text(), nullable=False, server_default=sa.text("'owner'")),
    )
