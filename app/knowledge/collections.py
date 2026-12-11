# app/knowledge/collections.py
"""知识集合（库）的索引参数解析。

## 为什么参数要按集合分开

同一套切片参数切所有语料，总有一类明显更差：

- 标准条文：800 字左右刚好覆盖一条完整条款；
- 工单记录：200 字就有完整语义，切大反而混进别的工单；
- 设备手册：一页操作步骤两千字，切小会断在两步之间。

而调参又会把另一类调坏。所以参数挂在集合上，文档只记归属。

## 没有集合行怎么办

用 `DEFAULT`，也就是当前全局常量（child 512 / parent 2048）。
「未分类」不是错误状态，是默认集合——旧数据、临时上传、离线脚本
都不该因为没建集合行而无法入库。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.ingest import CHUNK_OVERLAP, CHUNK_SIZE, PARENT_CHUNK_SIZE
from app.models.document import KnowledgeCollection
from app.tenancy.context import tenant_scope

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CollectionConfig:
    name: str
    chunk_size: int = CHUNK_SIZE
    parent_chunk_size: int = PARENT_CHUNK_SIZE
    chunk_overlap: int = CHUNK_OVERLAP
    parent_enabled: bool = True

    @property
    def effective_parent_size(self) -> int:
        """0 表示不要父块；`_with_parents` 据此原样返回子块。"""
        return self.parent_chunk_size if self.parent_enabled else 0


DEFAULT = CollectionConfig(name="default")


def from_row(row: KnowledgeCollection) -> CollectionConfig:
    return CollectionConfig(
        name=row.name,
        chunk_size=max(64, int(row.chunk_size or CHUNK_SIZE)),
        parent_chunk_size=max(0, int(row.parent_chunk_size or PARENT_CHUNK_SIZE)),
        chunk_overlap=max(0, int(row.chunk_overlap or 0)),
        parent_enabled=bool(row.parent_enabled),
    )


async def load_configs(
    session: AsyncSession, tenant_id: str
) -> dict[str, CollectionConfig]:
    """读该租户的全部集合参数。失败返回空表——调用方回落到 DEFAULT。"""
    try:
        with tenant_scope(tenant_id):
            rows = (
                await session.scalars(
                    select(KnowledgeCollection).where(
                        KnowledgeCollection.tenant_id == tenant_id
                    )
                )
            ).all()
    except Exception:  # noqa: BLE001 - 参数读不到不该让入库失败
        logger.warning("读取知识集合配置失败，按默认参数入库。", exc_info=True)
        return {}

    return {row.name: from_row(row) for row in rows}


def config_for(
    configs: dict[str, CollectionConfig] | None, name: str | None
) -> CollectionConfig:
    if not name:
        return DEFAULT
    if not configs:
        return CollectionConfig(name=name)
    return configs.get(name, CollectionConfig(name=name))


async def list_collections(
    session: AsyncSession, tenant_id: str
) -> list[dict[str, Any]]:
    """列出集合，并带上「每个库有多少篇文档」。

    文档数是这个页面存在的理由：改了切片参数之后，管理员必须能立刻看出
    「这个库还有几篇是旧切法」，否则改完看不变化，会以为没保存。
    """
    from sqlalchemy import func

    from app.models.document import Document, DocumentStatus

    with tenant_scope(tenant_id):
        rows = (
            await session.scalars(
                select(KnowledgeCollection)
                .where(KnowledgeCollection.tenant_id == tenant_id)
                .order_by(KnowledgeCollection.name)
            )
        ).all()

        counts = (
            await session.execute(
                select(Document.collection, func.count(Document.id))
                .where(
                    Document.tenant_id == tenant_id,
                    Document.status == DocumentStatus.READY,
                    Document.collection.is_not(None),
                )
                .group_by(Document.collection)
            )
        ).all()

    by_name = {str(name): int(count) for name, count in counts}

    return [
        {**to_dict(row), "document_count": by_name.get(row.name, 0)} for row in rows
    ]


async def get_collection(
    session: AsyncSession, tenant_id: str, name: str
) -> KnowledgeCollection | None:
    with tenant_scope(tenant_id):
        return await session.scalar(
            select(KnowledgeCollection).where(
                KnowledgeCollection.tenant_id == tenant_id,
                KnowledgeCollection.name == name,
            )
        )


async def count_documents_unassigned(session: AsyncSession, tenant_id: str) -> int:
    """未归属任何集合的已就绪文档数。

    这些文档用全局默认参数，页面上必须单独显示：否则「总共 40 篇、
    集合里只数出 30 篇」会变成一个没人解释的差额。
    """
    from sqlalchemy import func

    from app.models.document import Document, DocumentStatus

    with tenant_scope(tenant_id):
        return int(
            await session.scalar(
                select(func.count(Document.id)).where(
                    Document.tenant_id == tenant_id,
                    Document.status == DocumentStatus.READY,
                    Document.collection.is_(None),
                )
            )
            or 0
        )


async def count_documents(
    session: AsyncSession, tenant_id: str, collection: str
) -> int:
    """某个集合下已就绪的文档数。删除或改名之前必须先看这个数。"""
    from sqlalchemy import func

    from app.models.document import Document, DocumentStatus

    with tenant_scope(tenant_id):
        return int(
            await session.scalar(
                select(func.count(Document.id)).where(
                    Document.tenant_id == tenant_id,
                    Document.status == DocumentStatus.READY,
                    Document.collection == collection,
                )
            )
            or 0
        )


async def upsert_collection(
    session: AsyncSession,
    *,
    tenant_id: str,
    name: str,
    description: str = "",
    chunk_size: int = CHUNK_SIZE,
    parent_chunk_size: int = PARENT_CHUNK_SIZE,
    chunk_overlap: int = CHUNK_OVERLAP,
    parent_enabled: bool = True,
) -> tuple[KnowledgeCollection, bool]:
    """建或改一个集合，返回 (记录, 是否新建)。name 是标识，不允许改名。

    改名会丢文档归属（`documents.collection` 存的是名字），所以这条 API
    只接受「改参数」。要换名字就新建一个再重新入库，代价可见。
    """
    clean = (name or "").strip()
    if not clean:
        raise ValueError("集合名不能为空。")
    if len(clean) > 64:
        raise ValueError("集合名最长 64 字符。")

    # 上限不是为了防谁，是为了挡住「多打一个 0」。切片尺寸一旦上万，
    # 一次检索要扫的文本会成倍上涨，而症状只是「变慢」，很难追回配置。
    chunk = max(64, min(int(chunk_size), 4000))
    parent = max(0, min(int(parent_chunk_size), 20000))
    overlap = max(0, min(int(chunk_overlap), chunk // 2))

    if parent and parent < chunk:
        # 父块比子块还小，等于「命中一片、返回半片」，比不设父块更差。
        parent = chunk

    with tenant_scope(tenant_id):
        row = await session.scalar(
            select(KnowledgeCollection).where(
                KnowledgeCollection.tenant_id == tenant_id,
                KnowledgeCollection.name == clean,
            )
        )
        created = row is None
        if row is None:
            row = KnowledgeCollection(tenant_id=tenant_id, name=clean)
            session.add(row)

        row.description = description or ""
        row.chunk_size = chunk
        row.parent_chunk_size = parent
        row.chunk_overlap = overlap
        row.parent_enabled = bool(parent_enabled)
        await session.flush()

    return row, created


def to_dict(row: KnowledgeCollection) -> dict[str, Any]:
    return {
        "name": row.name,
        "description": row.description or "",
        "chunk_size": int(row.chunk_size),
        "parent_chunk_size": int(row.parent_chunk_size),
        "chunk_overlap": int(row.chunk_overlap),
        "parent_enabled": bool(row.parent_enabled),
    }
