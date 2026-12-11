# app/services/agent_turn_service.py
"""岗位班次：让一个 Agent 在没有用户提问时自己跑完一轮。

这是 `docs/DIGITAL_EMPLOYEE.md` P0 的主体。触发来自 `schedules`，执行**不走
沙箱**——沙箱只能跑确定性脚本，而这里要跑的是一轮带模型推理的对话。唯一的
实现是复用 `ChatService.handle_message`，不在调度器里重写一份。

四条不能破的边界（每条都有对应的反向验证，见规划 §6）：

1. **身份不提权。** `Identity` 由岗位 owner 现场构造：`roles` / `scopes`
   每一轮都从 RBAC 重查，不用任何快照。owner 被撤权，下一轮立即降级。
   `is_platform_admin=False` 写死——否则一个管理员建的巡检岗位会跳过所有
   站点授权，而它恰恰是无人值守的那个。
2. **租户必须显式绑定。** 本函数由 `maintenance_loop` 在
   `copy_context()` + `bind_tenant()` 之后调起；这里再断言一次，防止将来
   有人直接从请求里调用它以错误的租户写库（`MEMORY.md` 有这条前科）。
3. **写操作不让步。** 无人值守时遇到写操作，不生成审批单——没有人在场会去
   点它，5 分钟后静默过期。改由图内 `unattended_turn` 标志转成
   「我查到 X，要做 Y，等你批」的结论，任务以 `NEEDS_HUMAN` 收尾。
4. **可回退。** `AGENT_TURN_ENABLED=false` 时本模块整条路径拒绝执行，
   调度侧把该轮直接跳过，老路径（document/code 定时）一行不受影响。

「上班指令」不是用户提问，是岗位自己的开场白，由 `agents.shift_json["opening"]`
逐字给出。每天说法不一样的巡检，结论没法横向比。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import Identity
from app.core.config import settings
from app.db.session import async_session_factory
from app.models.agent import Agent, AgentStatus
from app.models.rbac import User
from app.models.task import Schedule, SchedulePurpose, Task, TaskKind
from app.services import agent_service
from app.services.authorization_service import get_user_permissions, get_user_roles
from app.services.chat_service import ChatService
from app.tenancy.context import current_tenant

logger = logging.getLogger(__name__)


class AgentTurnError(RuntimeError):
    """这一轮不该跑，或跑不起来。"""


class AgentTurnUnavailable(AgentTurnError):
    """岗位不可用：不存在、已停用、没配班次、开关关闭。"""


# 岗位会话的客户端 thread 前缀。固定后缀让「同一岗位」永远落在同一条会话里，
# 这样「它干过什么」是顺着一条线长出来的，而不是每天开一个新会话。
_TURN_THREAD_PREFIX = "shift"


def turn_thread_id(agent_name: str) -> str:
    """岗位固定会话的客户端 thread id（由服务端拼成内部 id）。

    不带日期：一天一轮落在同一条线上，历史结论才不会散在几十个会话里。
    `validate_client_thread_id` 只允许字母数字点下划线冒号短横线，
    所以岗位名要先过一遍白名单化，不能原样拼。
    """
    safe = "".join(ch if ch.isalnum() or ch in "._:-" else "-" for ch in agent_name)
    return f"{_TURN_THREAD_PREFIX}-{safe}"[:128]


async def sync_shift_schedule(
    session: AsyncSession,
    *,
    agent: Agent,
    owner_user_id: str,
    actor_id: str | None = None,
):
    """把 `agents.shift_json` 落成/更新一条 `schedules` 行。

    这一步不做，岗位就永远不会被触发：`shift_json` 只是配置，真正让它按点
    开工的是 `schedules` 行。反过来，如果没有这个函数，改班次就得手写 SQL，
    而「配置在哪」会有两个答案。

    三条约定：

    - **取消班次是停用，不是删除**。已发生的触发与任务都挂在 schedule_id 上，
      删掉会让历史变成孤儿。`cron` 留空 = 停用。
    - **同一岗位只有一条班次**（按 `agent_name` + `purpose` 唯一识别）。
      一岗多班次属于 P3「一岗多人」，现在做就是过度设计。
    - **改 cron 要把 `next_fire_at` 一起推进**，否则旧的下次触发时间会让
      新班次在错误的时间点第一次开工（或者永远不再开工）。
    """
    from app.services.schedule_service import next_fire_at, parse_cron

    shift = agent.shift_json or {}
    cron = str(shift.get("cron") or "").strip()
    offset = int(shift.get("timezone_offset_hours") or 8)

    existing = await session.scalar(
        select(Schedule).where(
            Schedule.agent_name == agent.name,
            Schedule.purpose == SchedulePurpose.AGENT_TURN,
        )
    )

    if not cron:
        if existing is not None:
            existing.enabled = False
            existing.updated_at = datetime.now(UTC)
        return existing

    # cron 写错要当场拒绝，不能等到触发时才发现——那时没人看着。
    parse_cron(cron)
    now = datetime.now(UTC)
    upcoming = next_fire_at(cron, after=now, timezone_offset_hours=offset)

    if existing is not None:
        existing.cron = cron
        existing.timezone_offset_hours = offset
        existing.next_fire_at = upcoming
        existing.enabled = True
        existing.user_id = owner_user_id
        existing.updated_at = now
        return existing

    from app.services import workspace_service

    workspace, _ = await workspace_service.get_or_create(
        session,
        tenant_id=agent.tenant_id,
        user_id=owner_user_id,
        actor_id=actor_id,
    )

    row = Schedule(
        tenant_id=agent.tenant_id,
        user_id=owner_user_id,
        workspace_id=workspace.id,
        name=f"{agent.display_name or agent.name} 的班次",
        kind=TaskKind.SCHEDULE,
        agent_name=agent.name,
        purpose=SchedulePurpose.AGENT_TURN,
        cron=cron,
        timezone_offset_hours=offset,
        next_fire_at=upcoming,
        enabled=True,
        # agent_turn 不需要 compute：执行分支在 task_runner 里单独走，
        # 这里留空是刻意的，写个假 compute 反而会让「有没有配置」变模糊。
        task_template_json={},
    )
    session.add(row)
    await session.flush()
    return row


async def _load_shift(
    session: AsyncSession, *, agent_name: str
) -> tuple[Agent, str]:
    """取岗位与它的开场白。空开场白是配置错误，不是「跑个空轮次」。"""
    if not agent_name:
        raise AgentTurnUnavailable("定时任务没有指明岗位。")

    agent = await session.scalar(select(Agent).where(Agent.name == agent_name))
    if agent is None:
        raise AgentTurnUnavailable(f"岗位「{agent_name}」不存在。")
    if agent.status != AgentStatus.ACTIVE:
        raise AgentTurnUnavailable(
            f"岗位「{agent.display_name or agent.name}」当前不可用（{agent.status.value}）。"
        )

    shift = agent.shift_json or {}
    opening = str(shift.get("opening") or "").strip()
    if not opening:
        raise AgentTurnUnavailable(
            f"岗位「{agent.display_name or agent.name}」没有配置上班指令。"
        )
    return agent, opening


async def _build_identity(session: AsyncSession, *, task: Task) -> Identity:
    """为这一轮构造 owner 身份。

    `user_id` 取任务的 `user_id`（即建这个岗位的人）。**权限现取**：
    与 `delivery_service._current_permissions` 同一口径，撤权立即生效。
    """
    try:
        parsed = uuid.UUID(task.user_id)
    except (ValueError, AttributeError, TypeError):
        raise AgentTurnError(
            f"岗位所有者标识不是合法 UUID：{task.user_id!r}。"
        ) from None

    user = await session.get(User, parsed)
    if user is None or not user.enabled:
        raise AgentTurnError("岗位所有者不存在或已停用。")

    roles = await get_user_roles(session, user_id=parsed, tenant_id=task.tenant_id)
    if not roles:
        # 不是这个租户的成员：这一轮连读权限都没有，不能当成「跑了个空的」。
        raise AgentTurnError("岗位所有者已不在该组织内。")
    scopes = await get_user_permissions(
        session, user_id=parsed, tenant_id=task.tenant_id
    )

    return Identity(
        user_id=str(parsed),
        tenant_id=task.tenant_id,
        subject=user.external_subject,
        display_name=user.display_name,
        roles=tuple(roles),
        scopes=tuple(scopes),
        # 无人值守恰恰是最不能放松权限的场景：写死不可豁免。
        is_platform_admin=False,
        tenants=(task.tenant_id,),
    )


async def _resolve_boundary(
    session: AsyncSession, *, tenant_id: str, agent_name: str
    ) -> agent_service.AgentBoundary:
    """按岗位名解析边界。岗位不给就拒绝——绝不回落到默认 Agent。

    回落是最坏的一种失败：配置写错了，结果平台用「assistant」跑了一轮，
    看起来一切正常，而真正该上班的那个岗位从没上过班。
    """
    agent = await agent_service.get_agent(session, ref=agent_name)
    return agent_service.boundary_of(agent)


async def run_agent_turn(*, task_id: uuid.UUID) -> dict[str, Any]:
    """执行一轮岗位对话，返回写进 `task.output_json` 的结论。

    调用方（`task_runner_service.run_task`）负责把任务迁到 RUNNING 与收尾，
    这里只负责「跑这一轮」。异常不吞：由调用方按错误类型落 FAILED。
    """
    if not settings.agent_turn_enabled:
        # 可回退开关。任务照常收口，但明确说「没跑」，不假装跑过。
        raise AgentTurnUnavailable("岗位班次已关闭（AGENT_TURN_ENABLED=false）。")

    async with async_session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise AgentTurnError("任务不存在。")

        tenant_id = task.tenant_id
        if current_tenant() != tenant_id:
            raise AgentTurnError(
                f"岗位班次租户上下文错误：期望 {tenant_id}，实际 {current_tenant()!r}。"
            )

        payload = dict(task.input_json or {})
        agent_name = str(payload.get("agent_name") or "")

        agent, opening = await _load_shift(session, agent_name=agent_name)
        identity = await _build_identity(session, task=task)
        boundary = await _resolve_boundary(
            session, tenant_id=tenant_id, agent_name=agent_name
        )

    thread_id = turn_thread_id(agent_name)

    service = ChatService()
    response = await service.handle_message(
        identity=identity,
        thread_id=thread_id,
        message=opening,
        boundary=boundary,
        # 这一轮没有人在场。图内据此把写操作转成「等你批」，而不是开审批单；
        # 会话也据此记成 `channel=agent`，不混进人的对话台（见 `_channel_of`）。
        unattended=True,
    )

    return {
        "agent_name": agent.name,
        "agent_display_name": agent.display_name,
        "thread_id": thread_id,
        "opening": opening,
        "status": response.status,
        "answer": response.answer or "",
        "run_id": response.run_id,
        "needs_human": response.status == "needs_human",
    }
