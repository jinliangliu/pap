# app/knowledge/service.py
"""知识问答：检索 + 可追溯引用。

回答必须区分“资料明确说明”与“资料不足”，
禁止用模型常识填补成资料结论。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.agents.prompts import (
    KNOWLEDGE_EMPTY_ANSWER,
    KNOWLEDGE_EXCERPT_TEMPLATE,
    KNOWLEDGE_FOOTER,
    KNOWLEDGE_HEADER,
    KNOWLEDGE_REJECTED_ANSWER,
)
from app.core.config import settings
from app.db.session import async_session_factory
from app.knowledge.index import get_knowledge_index
from app.knowledge.rerank import RerankMeta, rerank
from app.knowledge.retriever import (
    Citation,
    KnowledgeRetriever,
    allowed_scopes_for,
)

MAX_EXCERPT_CHARS = 400


async def _retriever_for(tenant_id: str | None) -> KnowledgeRetriever | None:
    """
    取当前租户的检索器。

    索引内容来自数据库，按指纹热加载：重新入库后无需重启进程，
    多实例也会在下一次检索时自动收敛到同一版本。
    """
    target = tenant_id or settings.default_tenant_id

    async with async_session_factory() as session:
        return await get_knowledge_index().get(session, target)


@dataclass
class KnowledgeAnswer:
    answer: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    # 语义重筛诊断，供检索验证页显示「生效 / 回落 / 剔除了几条」。
    rerank: dict[str, Any] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return bool(self.documents)


@dataclass
class Retrieval:
    documents: list[dict[str, Any]] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    rerank: RerankMeta = field(default_factory=RerankMeta)


async def _retrieve(
    *,
    query: str,
    scopes: Iterable[str],
    tenant_id: str | None,
    roles: Iterable[str],
    user_id: str,
    top_k: int,
) -> Retrieval:
    """问答链路、验证接口、工具层共用的检索入口。

    召回池比重筛后的返回条数宽：BM25 低分但语义相关的片段必须先有资格
    被模型看到。两处阈值在召回阶段都关掉，最终条数由 ``top_k`` 决定。
    权限过滤仍在 ``retriever.search`` 内部、打分之前完成——扩大召回池
    不等于放宽权限。
    """
    retriever = await _retriever_for(tenant_id)

    if retriever is None:
        return Retrieval()

    enabled = settings.knowledge_rerank_enabled
    recall_k = max(top_k, settings.knowledge_rerank_candidates) if enabled else top_k
    documents, citations = retriever.search(
        query=query,
        allowed_scopes=allowed_scopes_for(scopes),
        roles=roles,
        user_id=user_id,
        top_k=recall_k,
        min_score=0 if enabled else None,
        min_relative_score=0 if enabled else None,
    )

    result = await rerank(query=query, documents=documents, top_k=top_k)

    return Retrieval(
        documents=result.documents,
        citations=[citations[index] for index in result.indices if index < len(citations)],
        rerank=result.meta,
    )


async def answer_from_knowledge(
    *,
    query: str,
    scopes: Iterable[str],
    tenant_id: str | None = None,
    roles: Iterable[str] = (),
    user_id: str = "",
    top_k: int | None = None,
) -> KnowledgeAnswer:
    retrieval = await _retrieve(
        query=query,
        scopes=scopes,
        tenant_id=tenant_id,
        roles=roles,
        user_id=user_id,
        # /knowledge/search 的 limit 以前被接口吞掉了，评测无法测 Recall@k。
        # 这里透传，默认仍是配置里的 knowledge_top_k。
        top_k=settings.knowledge_top_k if top_k is None else top_k,
    )
    documents = retrieval.documents

    if not documents:
        if retrieval.rerank.applied and retrieval.rerank.dropped:
            # 重筛把候选全剔了：说清「查过、但都不足以回答」，
            # 不要和「一条都没召回」混成同一句「资料不足」。
            answer = KNOWLEDGE_REJECTED_ANSWER.format(count=retrieval.rerank.dropped)
        else:
            answer = KNOWLEDGE_EMPTY_ANSWER

        return KnowledgeAnswer(answer=answer, rerank=retrieval.rerank.to_dict())

    excerpts = "\n\n".join(
        KNOWLEDGE_EXCERPT_TEMPLATE.format(
            index=index + 1,
            title=document.get("title", ""),
            section=f"·{document.get('section', '')}",
            updated_at=document.get("updated_at", "")[:10],
            text=str(document.get("text", ""))[:MAX_EXCERPT_CHARS],
        )
        for index, document in enumerate(documents)
    )

    answer = "\n".join(
        [
            KNOWLEDGE_HEADER.format(count=len(documents)),
            excerpts,
            KNOWLEDGE_FOOTER,
        ]
    )

    return KnowledgeAnswer(
        answer=answer,
        citations=[item.to_dict() for item in retrieval.citations],
        documents=documents,
        rerank=retrieval.rerank.to_dict(),
    )


async def read_document_for_tool(
    *,
    document_id: str,
    scopes: Iterable[str],
    tenant_id: str,
    roles: Iterable[str] = (),
    user_id: str = "",
    max_chars: int = 12000,
) -> dict[str, Any] | None:
    """按 id 读一篇文档的正文，供 MCP 只读工具使用。

    权限判定与检索**同一套**（`allowed_scopes_for` + 可见性），否则会出现
    「检索看不到、直接给 id 却能读到」的旁路——那是最难发现的一类越权。

    正文优先用父块：一篇操作手册按子块 512 字拼接会在每 512 字处断开，
    读起来像被人裁过。父块没有时才回落到子块。
    """
    import uuid as uuid_module

    from sqlalchemy import select

    from app.models.document import Document, DocumentChunk, DocumentStatus
    from app.tenancy.context import tenant_scope

    try:
        target = uuid_module.UUID(document_id)
    except ValueError:
        return None

    allowed = allowed_scopes_for(scopes)
    if not allowed:
        return None

    with tenant_scope(tenant_id):
        async with async_session_factory() as session:
            row = await session.get(Document, target)
            if row is None or row.tenant_id != tenant_id:
                return None
            if row.status != DocumentStatus.READY:
                return None

            chunks = (
                await session.scalars(
                    select(DocumentChunk)
                    .where(
                        DocumentChunk.document_id == target,
                        DocumentChunk.is_active.is_(True),
                    )
                    .order_by(DocumentChunk.chunk_index)
                )
            ).all()

    if not chunks:
        return None

    meta = chunks[0].metadata_json or {}
    if meta.get("access_scope", "internal") not in allowed:
        return None

    # 可见性判定必须与检索同一套。只查 access_scope 会留下一条旁路：
    # 检索里看不到的私有文档，拿到 id 直接读却能读到。
    from app.knowledge.retriever import _is_visible_for

    if not _is_visible_for(meta, roles={r for r in roles if r}, user_id=user_id):
        return None

    # 按父块去重拼接；没有父块时逐子块拼。
    parts: list[str] = []
    seen_parents: set[int] = set()
    for chunk in chunks:
        if chunk.parent_content and isinstance(chunk.parent_index, int):
            if chunk.parent_index in seen_parents:
                continue
            seen_parents.add(chunk.parent_index)
            parts.append(chunk.parent_content)
        else:
            parts.append(chunk.content)

    text = "\n\n".join(part for part in parts if part).strip()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]

    return {
        "document_id": str(target),
        "title": row.title,
        "source_path": row.source_uri,
        "updated_at": (row.metadata_json or {}).get("updated_at", ""),
        "text": text,
        "truncated": truncated,
        "chunk_count": len(chunks),
    }


async def search_as_tool(
    *,
    query: str,
    scopes: Iterable[str],
    limit: int = 4,
    tenant_id: str | None = None,
    roles: Iterable[str] = (),
    user_id: str = "",
) -> tuple[list[dict[str, Any]], list[Citation]]:
    """供工具层复用的纯检索入口。"""
    retrieval = await _retrieve(
        query=query,
        scopes=scopes,
        tenant_id=tenant_id,
        roles=roles,
        user_id=user_id,
        top_k=limit,
    )

    return retrieval.documents, retrieval.citations
