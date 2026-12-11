# alembic migration: 记忆证据
"""memories 加 evidence_json。

存的是「这条记忆从哪句话来」。默认空数组而不是 NULL：读取侧不需要为
老行写两条分支，JSON 列表也本来就没有「未知」这个状态——老行就是没有证据。

不建索引：证据只按记忆行取，从不跨行检索。

SQLite 测试走 Base.metadata.create_all，不读这条迁移；DDL 只走 PostgreSQL。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4b8e15f7c26"
down_revision: str | Sequence[str] | None = "c1a7d4e92b38"
branch_labels: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "memories",
        sa.Column(
            "evidence_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'::json"),
        ),
    )


def downgrade() -> None:
    op.drop_column("memories", "evidence_json")
