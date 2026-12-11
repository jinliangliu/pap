# alembic migration: 记忆变更日志
"""新增 memory_revisions（只追加）。

补的是 `memories.superseded_by_id` 看不到的东西：那条列只指向**最终**的替代者，
所以「A 被 B 取代、B 又被 C 取代」在库里读出来是 A→C，中间那一步凭空消失；
原地改写更是完全不留痕，用户改完就只剩最后一版。

表是 append-only，不在 `memories` 上加列：一条记忆可以改很多次，
列存不下；而且热路径只读 `memories`，历史放一起会让每次注入都多扫一批数据。

存量记忆不回溯补日志——没有「当时的前一版」，补出来的只能是假历史。

SQLite 测试走 Base.metadata.create_all，不读这条迁移；DDL 只走 PostgreSQL。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7c2f4a81d95"
down_revision: str | Sequence[str] | None = "d4b8e15f7c26"
branch_labels: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "memory_revisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("memory_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.String(32),
            nullable=False,
        ),
        sa.Column("before_title", sa.String(256), nullable=False),
        sa.Column("before_content", sa.Text(), nullable=False),
        sa.Column("before_type", sa.String(32), nullable=False),
        sa.Column("before_confidence", sa.Float(), nullable=False),
        sa.Column("before_status", sa.String(32), nullable=False),
        sa.Column("after_title", sa.String(256), nullable=True),
        sa.Column("after_content", sa.Text(), nullable=True),
        sa.Column("after_type", sa.String(32), nullable=True),
        sa.Column("after_confidence", sa.Float(), nullable=True),
        sa.Column("after_status", sa.String(32), nullable=True),
        sa.Column("successor_id", sa.Uuid(), nullable=True),
        sa.Column("actor", sa.String(64), nullable=False, server_default="user"),
        sa.Column("reason", sa.String(256), nullable=False, server_default=""),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_memory_revisions_memory_id", "memory_revisions", ["memory_id"]
    )
    op.create_index(
        "ix_memory_revisions_tenant_memory_created",
        "memory_revisions",
        ["tenant_id", "memory_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_memory_revisions_tenant_memory_created", table_name="memory_revisions"
    )
    op.drop_index("ix_memory_revisions_memory_id", table_name="memory_revisions")
    op.drop_table("memory_revisions")
