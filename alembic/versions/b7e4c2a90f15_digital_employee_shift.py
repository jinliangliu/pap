# alembic migration: 数字员工班次
"""schedules 加 agent_name/purpose，agents 加 shift_json。

P0 要解决的问题是「没有人提问也能跑完一轮」。触发侧只需要两列：
`purpose` 说明这一轮是跑沙箱还是唤醒岗位，`agent_name` 说明唤醒谁。
两者都可空/有默认值，存量行语义不变：

- `purpose` 默认 `task`，即原来的「跑文档/代码」；
- `agent_name` 为 NULL，表示这不是一个岗位班次。

`agents.shift_json` 存 `{"cron", "timezone_offset_hours", "opening"}`，
是「这个岗位的班次是什么」的唯一事实来源；落成 `schedules` 行由服务层负责，
两者不一致时以 `shift_json` 为准（它是人编辑的那一份）。

`TaskStatus.NEEDS_HUMAN` **不需要**这条迁移：线上 `tasks.status` 是
`varchar(30)` 且没有 CHECK 约束（`sa.Enum(..., native_enum=False)` 默认
不建约束），新增枚举值只改 Python 侧。同理 `schedules.kind` 不动。

SQLite 测试走 Base.metadata.create_all，不读这条迁移；DDL 只走 PostgreSQL。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b7e4c2a90f15"
down_revision: str | Sequence[str] | None = "f3c8a6b15d90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "schedules",
        sa.Column("agent_name", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "schedules",
        sa.Column(
            "purpose",
            sa.Enum("task", "agent_turn", name="schedulepurpose", native_enum=False),
            server_default="task",
            nullable=False,
        ),
    )
    # 按岗位查班次：控制台的智能体详情页要回答「它有哪几个班次」。
    # 不建反向外键（agent_name 可为 NULL，且改名会让外键指向空），
    # 只建查询索引；悬空由服务层触发时校验并落 FAILED。
    op.create_index(
        "ix_schedules_agent_name",
        "schedules",
        ["agent_name"],
        unique=False,
    )

    op.add_column(
        "agents",
        sa.Column("shift_json", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agents", "shift_json")
    op.drop_index("ix_schedules_agent_name", table_name="schedules")
    op.drop_column("schedules", "purpose")
    op.drop_column("schedules", "agent_name")
