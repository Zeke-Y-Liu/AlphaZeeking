"""securities.tier 分层股票池（P3：研究→观察→核心 + 仓位上限）

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29

新增 ``securities.tier``（research / watch / core，缺省 research）。回填口径：
当前被任一未归档组合持有的标的初始化为 ``core``（存量组合在新校验下仍合法），
其余（仅注册未持有）保持 ``research``，由用户按研究进度升层。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "securities",
        sa.Column("tier", sa.Text(), nullable=False, server_default=sa.text("'research'")),
    )
    op.execute(
        """
        UPDATE securities SET tier = 'core'
        WHERE secid IN (
            SELECT p.secid FROM positions p
            JOIN portfolios pf ON pf.id = p.portfolio_id
            WHERE pf.status <> 'archived'
        )
        """
    )


def downgrade() -> None:
    op.drop_column("securities", "tier")
