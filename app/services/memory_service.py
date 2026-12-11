# app/services/memory_service.py
"""长期记忆。

三条边界，先写在这里，免得后面越做越像聊天记录：

1. 只存**稳定事实**：称呼、身份、长期偏好、明确决策、项目背景。
   不存本轮参数、不存一次性的查询结果、不存模型的猜测。
2. 来源分两种：`user`（用户自己写的/确认的）与 `auto_extract`（对话结束后抽出来的候选）。
   候选默认 `is_user_confirmed=False`，页面上能一键确认或删除——
   模型自己觉得「这人大概喜欢简洁」，不该悄悄变成人格设定。
3. 用户主动删除 = **物理删除**。记忆是隐私的一部分，软删留档等于没删。
   `SUPERSEDED` 只用在「改口」场景：新版本替代旧版本时，旧版本留档可追溯。

与聊天记录的关系：`messages` 是原始流水，`memories` 是提炼后的结论。
两者不互相替代，也不做同步——删会话不该删记忆，删记忆也不该动会话。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.memory import (
    Memory,
    MemoryRevision,
    MemoryRevisionKind,
    MemoryStatus,
    MemoryType,
)

logger = logging.getLogger(__name__)

# 单用户记忆上限。超过就按「最不重要 + 最久没更新」淘汰，
# 不设上限的话抽取任务跑半年就能把一个人的 prompt 撑爆。
MAX_PER_USER = 200

# 自动抽取的 working_note 默认 30 天后过期。
# 「正在做 M4」这种话三个月后还在 prompt 里，只会误导模型。
WORKING_NOTE_TTL_DAYS = 30

# 未确认的自动候选要进 prompt，置信度必须到这条线。
# 抽取时被要求「用户明确说的给 0.9、可合理推断的给 0.7」，
# 所以 0.8 正好把「明确说过」和「模型猜的」分开：
# 后者留在记忆页等人判断，不能未经确认就变成人格设定。
UNCONFIRMED_PROMPT_MIN_CONFIDENCE = 0.8

# 注入 prompt 的预算（字符）。中文一个字约 1 token，
# 加上标题和符号，1600 字符大致 800-1000 token——相对 15k 的规划 prompt 是小头。
PROMPT_BLOCK_BUDGET = 1600

# 注入顺序：越靠前越影响模型判断。
# 身份/偏好比具体事实更稳定，working_note 最易过期，放最后。
_TYPE_PRIORITY = {
    MemoryType.PROFILE: 0,
    MemoryType.PREFERENCE: 1,
    MemoryType.DECISION: 2,
    MemoryType.FACT: 3,
    MemoryType.WORKING_NOTE: 4,
}

_TYPE_LABEL = {
    MemoryType.PROFILE: "身份",
    MemoryType.PREFERENCE: "偏好",
    MemoryType.DECISION: "决策",
    MemoryType.FACT: "事实",
    MemoryType.WORKING_NOTE: "进展",
}


def _now() -> datetime:
    return datetime.now(UTC)


def _visible_to(user_id: str | None) -> Any:
    """个人记忆 + 租户共享记忆。

    `user_id IS NULL` 是租户级共享记忆（比如团队约定），
    这类记录对所有成员可见，但只有带管理权限的人能改。
    """
    if user_id is None:
        return Memory.user_id.is_(None)
    return or_(Memory.user_id == user_id, Memory.user_id.is_(None))


async def list_memories(
    session: AsyncSession,
    *,
    user_id: str | None,
    status: MemoryStatus | None = MemoryStatus.ACTIVE,
    memory_type: MemoryType | None = None,
    query: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[Memory], int]:
    """列记忆，附总数（分页用）。"""
    conditions = [_visible_to(user_id)]
    if status is not None:
        conditions.append(Memory.status == status)
    if memory_type is not None:
        conditions.append(Memory.memory_type == memory_type)
    if query:
        pattern = f"%{query.strip()}%"
        conditions.append(
            or_(Memory.title.ilike(pattern), Memory.content.ilike(pattern))
        )

    where = and_(*conditions)
    total = int(await session.scalar(select(func.count()).where(where)) or 0)
    rows = (
        await session.scalars(
            select(Memory)
            .where(where)
            .order_by(Memory.updated_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(rows), total


async def get_memory(session: AsyncSession, memory_id: uuid.UUID) -> Memory | None:
    return await session.get(Memory, memory_id)


async def find_duplicate(
    session: AsyncSession,
    *,
    user_id: str | None,
    memory_type: MemoryType,
    title: str,
) -> Memory | None:
    """同一个人、同一类、同标题视为同一条记忆。

    标题归一化（去空格、忽略大小写）后再比：用户手打的和抽取出来的
    「称呼」「称呼 」不该变成两条。
    """
    normalized = title.strip().lower()
    rows = (
        await session.scalars(
            select(Memory).where(
                Memory.status == MemoryStatus.ACTIVE,
                Memory.memory_type == memory_type,
                Memory.user_id == user_id
                if user_id is not None
                else Memory.user_id.is_(None),
            )
        )
    ).all()
    for row in rows:
        if (row.title or "").strip().lower() == normalized:
            return row
    return None


# 一条记忆最多留几条证据。同一件事换几种说法都算证据，但攒多了
# 就变成聊天记录，而记忆页只需要「最近是怎么说的」。
MAX_EVIDENCE = 3
_MAX_EVIDENCE_USER = 400
_MAX_EVIDENCE_ASSISTANT = 200


def merge_evidence(
    current: list | None, incoming: list | None
) -> list[dict[str, Any]]:
    """合并证据：去重、截断、只留最近几条。

    去重按 (thread_id, user)：同一条消息重复抽取时不该多出一条证据。
    没有 thread_id 的（理论不会有）按用户原话去重。
    """
    merged: list[dict[str, Any]] = []

    for item in list(current or []) + list(incoming or []):
        if not isinstance(item, dict):
            continue

        user = str(item.get("user") or "").strip()[:_MAX_EVIDENCE_USER]
        assistant = str(item.get("assistant") or "").strip()[:_MAX_EVIDENCE_ASSISTANT]
        thread_id = str(item.get("thread_id") or "").strip()[:256]

        if not user and not assistant:
            continue

        entry = {
            "kind": str(item.get("kind") or "turn")[:32],
            "thread_id": thread_id,
            "user": user,
            "assistant": assistant,
            "at": str(item.get("at") or "").strip()[:64],
        }

        key = (entry["thread_id"], entry["user"])
        if any(
            (existing.get("thread_id"), existing.get("user")) == key
            for existing in merged
        ):
            continue

        merged.append(entry)

    return merged[-MAX_EVIDENCE:]


def snapshot(row: Memory) -> dict[str, Any]:
    """取一份可变快照。日志存的是当时的值，不能引用行对象。"""
    return {
        "title": row.title,
        "content": row.content,
        "type": row.memory_type.value
        if isinstance(row.memory_type, MemoryType)
        else str(row.memory_type),
        "confidence": float(row.confidence),
        "status": row.status.value
        if isinstance(row.status, MemoryStatus)
        else str(row.status),
    }


def record_revision(
    session: AsyncSession,
    *,
    memory: Memory,
    kind: MemoryRevisionKind,
    before: dict[str, Any],
    after: dict[str, Any] | None,
    actor: str = "user",
    reason: str = "",
    successor_id: uuid.UUID | None = None,
) -> MemoryRevision:
    """追加一条变更日志。调用方负责 flush。

    不在这里判断「值有没有变」：判断属于写入方的语义（改名算不算改、
    只调置信度算不算改），日志只负责记下它决定记的东西。
    """
    row = MemoryRevision(
        tenant_id=memory.tenant_id,
        memory_id=memory.id,
        kind=kind,
        before_title=str(before.get("title") or "")[:256],
        before_content=str(before.get("content") or ""),
        before_type=str(before.get("type") or "")[:32],
        before_confidence=float(before.get("confidence") or 0.0),
        before_status=str(before.get("status") or "")[:32],
        after_title=None if after is None else str(after.get("title") or "")[:256],
        after_content=None if after is None else str(after.get("content") or ""),
        after_type=None if after is None else str(after.get("type") or "")[:32],
        after_confidence=(
            None if after is None else float(after.get("confidence") or 0.0)
        ),
        after_status=None if after is None else str(after.get("status") or "")[:32],
        successor_id=successor_id,
        actor=(actor or "user")[:64],
        reason=(reason or "")[:256],
    )
    session.add(row)
    return row


async def list_revisions(
    session: AsyncSession,
    *,
    memory_id: uuid.UUID,
    limit: int = 50,
) -> list[MemoryRevision]:
    """按记忆取变更历史，新的在前。"""
    # 租户隔离靠 `tenant_scope` 的行级策略，不在这里再拼一次
    # `tenant_id == tenant_id` 这种恒真条件——那只会让人误以为已经隔离了。
    statement = (
        select(MemoryRevision)
        .where(MemoryRevision.memory_id == memory_id)
        .order_by(MemoryRevision.created_at.desc())
        .limit(limit)
    )

    return list((await session.scalars(statement)).all())


async def create_memory(
    session: AsyncSession,
    *,
    user_id: str | None,
    memory_type: MemoryType,
    title: str,
    content: str,
    source: str = "user",
    confidence: float = 1.0,
    is_user_confirmed: bool = True,
    source_thread_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    expires_at: datetime | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> tuple[Memory, bool]:
    """新建或更新同标题记忆。返回 (记录, 是否新建)。

    同标题直接更新而不是新建：否则「用户的称呼」会被记成十条，
    注入时十条一起进 prompt，互相打架。
    """
    existing = await find_duplicate(
        session, user_id=user_id, memory_type=memory_type, title=title
    )
    if existing is not None:
        before = snapshot(existing)
        existing.content = content
        existing.confidence = max(existing.confidence, confidence)
        existing.updated_at = _now()
        if is_user_confirmed:
            existing.is_user_confirmed = True
            existing.source = source
        if metadata:
            existing.metadata_json = {**(existing.metadata_json or {}), **metadata}
        if expires_at is not None:
            existing.expires_at = expires_at
        if evidence:
            existing.evidence_json = merge_evidence(existing.evidence_json, evidence)
        await session.flush()

        # 只有真的改了内容才留痕。同一句话被反复抽到（刷新置信度）不该
        # 在历史里堆出一条时间线——那不是改口，是重复确认。
        after = snapshot(existing)
        if before["content"] != after["content"] or before["title"] != after["title"]:
            record_revision(
                session,
                memory=existing,
                kind=MemoryRevisionKind.EDITED,
                before=before,
                after=after,
                actor="auto_extract" if source == "auto_extract" else source,
                reason="refresh",
            )
            await session.flush()

        return existing, False

    row = Memory(
        user_id=user_id,
        memory_type=memory_type,
        status=MemoryStatus.ACTIVE,
        title=title.strip()[:256],
        content=content.strip(),
        source=source,
        source_thread_id=source_thread_id,
        confidence=max(0.0, min(1.0, confidence)),
        is_user_confirmed=is_user_confirmed,
        metadata_json=metadata or {},
        expires_at=expires_at,
        evidence_json=merge_evidence([], evidence or []),
    )
    session.add(row)
    await session.flush()
    return row, True


@dataclass(frozen=True)
class AutoMemory:
    """自动抽取出来的一条候选。

    不复用 `create_memory` 的参数列表，是因为抽取多一条规则：
    不能覆盖用户自己写过或确认过的记忆。这条规则写在 `upsert_extracted` 里，
    用独立类型提醒调用方「这不是用户输入」。
    """

    memory_type: MemoryType
    title: str
    content: str
    confidence: float = 0.6


async def upsert_extracted(
    session: AsyncSession,
    *,
    user_id: str,
    items: Sequence[AutoMemory],
    source_thread_id: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> tuple[int, int, int]:
    """写入抽取结果，返回 (新增, 刷新, 跳过)。

    三条规则：

    1. 已存在的记忆如果用户确认过、或本来就是他自己写的，**只跳过、不改内容**。
       模型推断出来的话不能悄悄替换用户的原话；要改由人在页面上改。
    2. 已存在的自动候选则刷新内容与置信度，避免同一条事实攒出多个版本。
    3. working_note 默认 30 天后过期——它最容易过期，留着只会误导模型。
    """
    created = refreshed = skipped = 0

    for item in items:
        existing = await find_duplicate(
            session,
            user_id=user_id,
            memory_type=item.memory_type,
            title=item.title,
        )
        if existing is not None and (
            existing.is_user_confirmed or existing.source == "user"
        ):
            skipped += 1
            continue

        expires_at = (
            _now() + timedelta(days=WORKING_NOTE_TTL_DAYS)
            if item.memory_type is MemoryType.WORKING_NOTE
            else None
        )
        _, is_new = await create_memory(
            session,
            user_id=user_id,
            memory_type=item.memory_type,
            title=item.title,
            content=item.content,
            source="auto_extract",
            confidence=item.confidence,
            is_user_confirmed=False,
            source_thread_id=source_thread_id,
            metadata={"extracted": True},
            expires_at=expires_at,
            evidence=evidence,
        )
        if is_new:
            created += 1
        else:
            refreshed += 1

    return created, refreshed, skipped


async def update_memory(
    session: AsyncSession,
    row: Memory,
    *,
    title: str | None = None,
    content: str | None = None,
    memory_type: MemoryType | None = None,
    is_user_confirmed: bool | None = None,
    actor: str = "user",
    reason: str = "",
) -> Memory:
    """编辑。用户手动改过就等于确认过，顺手把标记置上。

    内容真变了才写历史：只点「确认」不该在时间线上留一条无差别的记录，
    否则真正改过什么会被埋在一堆空变更里。
    """
    before = snapshot(row)

    if title is not None:
        row.title = title.strip()[:256]
    if content is not None:
        row.content = content.strip()
    if memory_type is not None:
        row.memory_type = memory_type
    if is_user_confirmed is not None:
        row.is_user_confirmed = is_user_confirmed
    row.updated_at = _now()
    await session.flush()

    after = snapshot(row)
    if before["title"] != after["title"] or before["content"] != after["content"]:
        record_revision(
            session,
            memory=row,
            kind=MemoryRevisionKind.EDITED,
            before=before,
            after=after,
            actor=actor,
            reason=reason,
        )
        await session.flush()

    return row


async def confirm_memory(session: AsyncSession, row: Memory) -> Memory:
    row.is_user_confirmed = True
    row.confidence = 1.0
    row.updated_at = _now()
    await session.flush()
    return row


async def delete_memory(session: AsyncSession, row: Memory) -> None:
    """物理删除。"""
    await session.delete(row)
    await session.flush()


async def supersede(
    session: AsyncSession,
    old: Memory,
    new: Memory | None,
    *,
    actor: str = "dream",
    reason: str = "",
) -> None:
    """把旧记忆置为失效。

    `new` 为空 = 退役（没有后继）。两种情况都写日志：
    `superseded_by_id` 只记得住终点，中间每一步只有这张表知道。

    快照必须在改状态**之前**取——`before_status` 要的是失效前的 `active`，
    改完再取就永远记成 `superseded`，历史里看不出「它原来是在用的」。
    """
    before = snapshot(old)
    old.status = MemoryStatus.SUPERSEDED
    old.superseded_by_id = new.id if new is not None else old.superseded_by_id
    old.updated_at = _now()
    await session.flush()

    record_revision(
        session,
        memory=old,
        kind=(
            MemoryRevisionKind.SUPERSEDED
            if new is not None
            else MemoryRevisionKind.RETIRED
        ),
        before=before,
        after=None if new is None else snapshot(new),
        actor=actor,
        reason=reason,
        successor_id=None if new is None else new.id,
    )
    await session.flush()


async def expire_overdue(session: AsyncSession, *, user_id: str | None = None) -> int:
    """把过期的记忆置为 SUPERSEDED。

    不物理删：过期不等于用户撤销，留档能解释「为什么以前那样答」。
    """
    conditions = [Memory.status == MemoryStatus.ACTIVE, Memory.expires_at.is_not(None), Memory.expires_at < _now()]
    if user_id is not None:
        conditions.append(Memory.user_id == user_id)
    rows = (await session.scalars(select(Memory).where(and_(*conditions)))).all()
    for row in rows:
        row.status = MemoryStatus.SUPERSEDED
        row.updated_at = _now()
    if rows:
        await session.flush()
    return len(rows)


async def enforce_cap(session: AsyncSession, *, user_id: str) -> int:
    """超过上限时淘汰最不重要的。

    淘汰顺序：working_note 先走，其次最久没更新的。
    用户确认过的记忆不参与淘汰——那是他自己留的。
    """
    total = int(
        await session.scalar(
            select(func.count()).where(
                Memory.user_id == user_id, Memory.status == MemoryStatus.ACTIVE
            )
        )
        or 0
    )
    if total <= MAX_PER_USER:
        return 0

    rows = (
        await session.scalars(
            select(Memory)
            .where(Memory.user_id == user_id, Memory.status == MemoryStatus.ACTIVE)
            .order_by(Memory.is_user_confirmed.asc(), Memory.updated_at.asc())
        )
    ).all()
    drop = total - MAX_PER_USER
    removed = 0
    for row in rows:
        if removed >= drop:
            break
        if row.is_user_confirmed:
            continue
        await session.delete(row)
        removed += 1
    if removed:
        await session.flush()
        logger.info(
            "记忆超出上限，淘汰 %s 条。", removed, extra={"event": "memory_cap_enforced"}
        )
    return removed


async def load_for_prompt(
    session: AsyncSession, *, user_id: str | None, limit: int = 40
) -> list[Memory]:
    """取本轮要注入的记忆。

    只取 ACTIVE、未过期、置信度够高的。条数上限比 MAX_PER_USER 小得多：
    注入是为了让模型少问几句，不是为了把档案全塞给它。
    """
    conditions = [
        _visible_to(user_id),
        Memory.status == MemoryStatus.ACTIVE,
        Memory.confidence >= 0.5,
        # 自动抽取的候选默认不进 prompt：模型推断出来的东西先留在记忆页等确认。
        # 唯一例外是置信度到 0.8 的——那是「用户明确说过」这一档，
        # 模型只是把它记下来，没有发挥。
        or_(
            Memory.is_user_confirmed.is_(True),
            Memory.confidence >= UNCONFIRMED_PROMPT_MIN_CONFIDENCE,
        ),
        or_(Memory.expires_at.is_(None), Memory.expires_at > _now()),
    ]
    rows = list(
        (
            await session.scalars(
                select(Memory)
                .where(and_(*conditions))
                .order_by(Memory.updated_at.desc())
                .limit(limit * 3)
            )
        ).all()
    )
    # 类型优先级优先于时间：身份和偏好比三天前的一条 working_note 更该出现在前面。
    rows.sort(key=lambda r: (_TYPE_PRIORITY.get(r.memory_type, 9), -r.updated_at.timestamp()))
    return rows[:limit]


def render_prompt_block(rows: Sequence[Memory]) -> str:
    """把记忆拼成一段可直接塞进 prompt 的文本。

    刻意写得很短，并且明确「与当前对话冲突时以当前为准」——
    记忆是旧结论，用户改主意是常态，不能让模型拿旧记录反驳用户。
    """
    if not rows:
        return ""

    lines: list[str] = ["[已知用户信息]"]
    for row in rows:
        label = _TYPE_LABEL.get(row.memory_type, "信息")
        text = (row.content or "").strip().replace("\n", " ")
        if not text:
            continue
        line = f"- {label}｜{row.title}：{text}"
        if sum(len(x) for x in lines) + len(line) > PROMPT_BLOCK_BUDGET:
            lines.append("- （其余记忆已省略）")
            break
        lines.append(line)

    if len(lines) == 1:
        return ""

    lines.append(
        "以上是历史对话中确认过的信息，仅作背景参考；"
        "与用户本轮明确表述冲突时，以本轮为准，不要用这些信息反推用户意图。"
    )
    return "\n".join(lines)
