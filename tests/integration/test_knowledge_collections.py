# tests/integration/test_knowledge_collections.py
"""集合配置入口：建、改、报数、权限。

这一层存在的理由不是「多一个 CRUD」，而是让第 4 项能力真正可用：
表与解析在上一轮就做好了，但没有入口，管理员只能改库。

盯四件事：

1. 读不需要 `knowledge:write`，写需要——配置本身不含文档内容；
2. 只改传了的字段。把 `None` 当「归零」是配置事故的常见来源；
3. 参数越界被钳制，而不是报错。前端滑条抖一下不该让保存失败；
4. 改参数后如实报 `affected_documents`，不假装已经重切。
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.db.session import async_session_factory
from app.main import app
from app.models.document import Document, DocumentStatus, KnowledgeCollection
from app.tenancy.context import tenant_scope

TENANT = "default"
BASE = "/api/v1/knowledge"
WRITER_SUBJECT = "kb-writer"


def _client(subject: str = WRITER_SUBJECT) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={
            "X-Authenticated-Subject": subject,
            "X-Authenticated-Tenant": TENANT,
        },
    )


async def _ensure_writer(session) -> None:
    from app.models.rbac import Role, RolePermission, User, UserRole

    role = await session.scalar(select(Role).where(Role.name == "kb_writer"))
    if role is None:
        role = Role(name="kb_writer", description="知识库维护者")
        session.add(role)
        await session.flush()
        for permission in (
            "knowledge.read",
            "knowledge.public",
            "knowledge.internal",
            "knowledge:write",
            "tools:read",
        ):
            session.add(RolePermission(role_id=role.id, permission=permission))
        await session.flush()

    user = await session.scalar(
        select(User).where(User.external_subject == WRITER_SUBJECT)
    )
    if user is None:
        user = User(
            external_subject=WRITER_SUBJECT, display_name=WRITER_SUBJECT, enabled=True
        )
        session.add(user)
        await session.flush()

    exists = await session.scalar(
        select(UserRole).where(
            UserRole.tenant_id == TENANT, UserRole.user_id == user.id
        )
    )
    if exists is None:
        session.add(UserRole(tenant_id=TENANT, user_id=user.id, role_id=role.id))

    await session.flush()


async def _make_doc(collection: str | None, title: str = "调压箱维护规程") -> None:
    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            session.add(
                Document(
                    tenant_id=TENANT,
                    title=title,
                    source_uri=f"kb/{uuid.uuid4().hex}.md",
                    content_hash=uuid.uuid4().hex,
                    status=DocumentStatus.READY,
                    collection=collection,
                    metadata_json={},
                )
            )
            await session.commit()


@pytest.fixture
async def kb(session, seeded_identity):
    with tenant_scope(TENANT):
        await session.execute(delete(Document))
        await session.execute(delete(KnowledgeCollection))

    await _ensure_writer(session)
    await session.commit()

    yield

    with tenant_scope(TENANT):
        await session.execute(delete(Document))
        await session.execute(delete(KnowledgeCollection))

    await session.commit()


async def test_create_collection_reports_created(kb):
    async with _client() as http:
        res = await http.put(
            f"{BASE}/collections/标准",
            json={"description": "国标与行标", "chunk_size": 800},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["created"] is True
    assert body["collection"]["name"] == "标准"
    assert body["collection"]["chunk_size"] == 800
    # 新建的库没有文档，不该提示「需要重建」
    assert body["affected_documents"] == 0


async def test_partial_update_does_not_reset_other_fields(kb):
    """只改 overlap，父块尺寸必须保持原值。"""
    async with _client() as http:
        await http.put(
            f"{BASE}/collections/工单",
            json={"chunk_size": 200, "parent_chunk_size": 800},
        )
        res = await http.put(f"{BASE}/collections/工单", json={"chunk_overlap": 40})

    assert res.status_code == 200
    collection = res.json()["collection"]
    assert collection["chunk_size"] == 200
    assert collection["parent_chunk_size"] == 800
    assert collection["chunk_overlap"] == 40


async def test_out_of_range_values_are_rejected(kb):
    """越界直接 422，而不是悄悄钳制。

    钳制看似宽容，代价是「我提交了 10，界面显示 64」——人不会去看返回值，
    只会记住自己填过 10。校验边界放在 schema 层，服务层的钳制是纵深防御。
    """
    async with _client() as http:
        res = await http.put(
            f"{BASE}/collections/手册",
            json={"chunk_size": 10},
        )

    assert res.status_code == 422


async def test_parent_smaller_than_child_is_raised(kb):
    """父块比子块小等于「命中一片返回半片」，比不设父块更差。"""
    async with _client() as http:
        res = await http.put(
            f"{BASE}/collections/短父块",
            json={"chunk_size": 1000, "parent_chunk_size": 300},
        )

    assert res.status_code == 200
    assert res.json()["collection"]["parent_chunk_size"] == 1000


async def test_list_counts_documents_and_unassigned(kb):
    await _make_doc("标准")
    await _make_doc("标准", title="另一份标准")
    await _make_doc(None, title="未分类文档")

    async with _client() as http:
        await http.put(f"{BASE}/collections/标准", json={"chunk_size": 600})
        res = await http.get(f"{BASE}/collections")

    assert res.status_code == 200
    body = res.json()
    item = next(item for item in body["items"] if item["name"] == "标准")
    assert item["document_count"] == 2
    # 未归属的必须单独报出来，否则「总共 3 篇只数出 2 篇」没人解释
    assert body["unassigned_documents"] == 1


async def test_update_reports_affected_documents(kb):
    await _make_doc("标准")

    async with _client() as http:
        res = await http.put(f"{BASE}/collections/标准", json={"chunk_overlap": 60})

    body = res.json()
    assert body["affected_documents"] == 1
    # 不假装已经重切：必须明确说「还需要一次重建」
    assert "重建" in body["message"]


async def test_write_requires_permission(kb):
    """默认测试身份只有读权限，改配置必须被拒。"""
    async with _client(subject="test-user") as http:
        res = await http.put(
            f"{BASE}/collections/标准", json={"chunk_size": 600}
        )

    assert res.status_code == 403
    assert "knowledge:write" in res.json()["detail"]


async def test_list_is_readable_without_write_permission(kb):
    async with _client(subject="test-user") as http:
        res = await http.get(f"{BASE}/collections")

    assert res.status_code == 200
    assert res.json()["items"] == []
