"""registry_snapshots：注册表只读快照（D4/4A）

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-17

注册表以 JSON 为**唯一可写权威**（``<ws>/sandbox/repo/factors/registry.json``）；
PG 侧本表只存只读镜像，供审计与 Web 查询，不参与写回路：

- ``commit`` 唯一：与版本面 HEAD commit 一一对应（无版本面时为 ``worktree`` 占位），
  保证"同一 commit 只落一行"，同步重跑幂等；
- ``content``：注册表全文（JSONB，便于按引擎/指标查询）；
- ``sha256``：盘上文件字节哈希，用于"盘上 vs 快照"一致性校验；
- ``source``：sync / reconcile / manual；
- ``created_at`` 建索引（审计按时间倒序分页）。

不回填历史数据（此前无表、无权威副本可依），首个快照在下次同步时写入。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "registry_snapshots",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("commit", sa.Text(), nullable=False, unique=True),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default=sa.text("'sync'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("idx_registry_snapshot_created", "registry_snapshots", ["created_at"])


def downgrade() -> None:
    op.drop_index("idx_registry_snapshot_created", table_name="registry_snapshots")
    op.drop_table("registry_snapshots")
