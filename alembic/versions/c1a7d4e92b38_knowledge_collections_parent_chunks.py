# alembic migration: 知识库集合与父子分块
"""新增 knowledge_collections；documents 加 collection；document_chunks 加 parent_*。

三列都可空，存量行语义不变：

- `documents.collection` 为空 = 默认集合，继续用全局分块参数；
- `document_chunks.parent_index/parent_content` 为空 = 没有父块，
  检索退化为原来的「直接返回子块」。

为什么不建独立父块表：父块只在「命中子块后回填上下文」时读，检索层是
内存 BM25，回库取父块会把一次问答从几十毫秒推到几百毫秒。冗余存储换来
的是检索路径零额外往返；真要省空间再拆表，那是另一条迁移。

SQLite 测试走 Base.metadata.create_all，不读这条迁移；DDL 只走 PostgreSQL。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c1a7d4e92b38"
down_revision: str | Sequence[str] | None = "b7e4c2a90f15"
branch_labels: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "knowledge_collections",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("chunk_size", sa.Integer(), nullable=False, server_default="512"),
        sa.Column(
            "parent_chunk_size", sa.Integer(), nullable=False, server_default="2048"
        ),
        sa.Column("chunk_overlap", sa.Integer(), nullable=False, server_default="80"),
        sa.Column(
            "parent_enabled", sa.Boolean(), nullable=False, server_default="true"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_knowledge_collections_tenant_name",
        "knowledge_collections",
        ["tenant_id", "name"],
        unique=True,
    )

    op.add_column("documents", sa.Column("collection", sa.String(64), nullable=True))
    op.create_index("ix_documents_collection", "documents", ["collection"])

    op.add_column(
        "document_chunks", sa.Column("parent_index", sa.Integer(), nullable=True)
    )
    op.add_column(
        "document_chunks", sa.Column("parent_content", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("document_chunks", "parent_content")
    op.drop_column("document_chunks", "parent_index")
    op.drop_index("ix_documents_collection", table_name="documents")
    op.drop_column("documents", "collection")
    op.drop_index(
        "ix_knowledge_collections_tenant_name",
        table_name="knowledge_collections",
    )
    op.drop_table("knowledge_collections")
