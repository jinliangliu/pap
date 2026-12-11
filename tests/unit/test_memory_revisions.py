# tests/unit/test_memory_revisions.py
"""记忆变更日志：改口必须留痕。

盯的是三件事：

1. 内容真的变了才记——只点「确认」不该在时间线上留一条空变更；
2. 替代要指向后继，retire 要没有后继，两者不能混；
3. `before_status` 必须是改之前的值，否则历史里看不出「它原来是在用的」。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from app.db.session import async_session_factory
from app.models.memory import Memory, MemoryRevision, MemoryRevisionKind, MemoryType
from app.services import memory_service
from app.tenancy.context import tenant_scope

TENANT = "default"
USER = "rev-user"


@pytest.fixture(autouse=True)
async def _clean(session):
    await session.execute(delete(MemoryRevision))
    await session.execute(delete(Memory))
    await session.commit()
    yield
    await session.execute(delete(MemoryRevision))
    await session.execute(delete(Memory))
    await session.commit()


async def _create(**over) -> Memory:
    params = dict(
        user_id=USER,
        memory_type=MemoryType.PREFERENCE,
        title="称呼",
        content="叫我 alex",
        source="user",
    )
    params.update(over)

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                row, _ = await memory_service.create_memory(session, **params)
                row_id = row.id

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            return await session.get(Memory, row_id)


async def _revisions(memory_id) -> list[MemoryRevision]:
    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            rows = (
                await session.scalars(
                    select(MemoryRevision)
                    .where(MemoryRevision.memory_id == memory_id)
                    .order_by(MemoryRevision.created_at)
                )
            ).all()
    return list(rows)


async def test_user_edit_records_before_and_after():
    row = await _create()

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                fresh = await session.get(Memory, row.id)
                await memory_service.update_memory(
                    session,
                    fresh,
                    content="叫我老张，别用 alex",
                    actor="u-1",
                    reason="user_edit",
                )

    revisions = await _revisions(row.id)
    assert len(revisions) == 1
    item = revisions[0]
    assert item.kind is MemoryRevisionKind.EDITED
    assert item.before_content == "叫我 alex"
    assert item.after_content == "叫我老张，别用 alex"
    assert item.actor == "u-1"
    assert item.reason == "user_edit"


async def test_confirm_without_change_writes_nothing():
    """只点确认不是改口。记一条空变更会把真正改过的记录埋掉。"""
    row = await _create()

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                fresh = await session.get(Memory, row.id)
                # 传同样的内容，只是顺手确认
                await memory_service.update_memory(
                    session, fresh, content="叫我 alex", is_user_confirmed=True
                )

    assert await _revisions(row.id) == []


async def test_refresh_with_new_content_is_recorded_as_auto():
    """自动抽取刷新了内容也算改口，actor 要能看出来不是人改的。"""
    row = await _create(source="auto_extract", is_user_confirmed=False)

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                await memory_service.create_memory(
                    session,
                    user_id=USER,
                    memory_type=MemoryType.PREFERENCE,
                    title="称呼",
                    content="叫我 alex 就行",
                    source="auto_extract",
                    is_user_confirmed=False,
                )

    revisions = await _revisions(row.id)
    assert len(revisions) == 1
    assert revisions[0].actor == "auto_extract"
    assert revisions[0].reason == "refresh"


async def test_supersede_points_to_successor():
    old = await _create()
    new = await _create(title="称呼（新）", content="叫我 alex，别用「您」")

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                old_row = await session.get(Memory, old.id)
                new_row = await session.get(Memory, new.id)
                await memory_service.supersede(
                    session, old_row, new_row, actor="u-1", reason="dream_merge"
                )

    revisions = await _revisions(old.id)
    assert len(revisions) == 1
    item = revisions[0]
    assert item.kind is MemoryRevisionKind.SUPERSEDED
    assert item.successor_id == new.id
    # 改之前是在用的，历史必须记住这一点
    assert item.before_status == "active"
    assert item.after_status == "active"
    assert item.after_content == "叫我 alex，别用「您」"


async def test_retire_has_no_successor_and_no_after_state():
    old = await _create()

    async with async_session_factory() as session:
        with tenant_scope(TENANT):
            async with session.begin():
                old_row = await session.get(Memory, old.id)
                await memory_service.supersede(
                    session, old_row, None, actor="dream", reason="dream_retire"
                )

    revisions = await _revisions(old.id)
    assert len(revisions) == 1
    item = revisions[0]
    assert item.kind is MemoryRevisionKind.RETIRED
    assert item.successor_id is None
    assert item.after_title is None
    assert item.before_status == "active"
