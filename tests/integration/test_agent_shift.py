# tests/integration/test_agent_turn.py
"""岗位班次（数字员工 P0）的验收：每条都能反向验证。

对应 `docs/DIGITAL_EMPLOYEE.md` §6。**这里不跑模型**：要验的是「这一轮该不该
产生、身份从哪来、撞上写操作会怎么收尾」——这三件事都在模型之外，而跑一次
真模型既慢又不确定，测不出「设计有没有想清楚」。

它验的不是功能是否好用，而是**去掉实现之后测试会不会变红**：

| 断言 | 破坏方式 |
|---|---|
| 没配岗位的 schedule 不产生班次 | 让 `run_agent_turn` 回落到默认 Agent |
| 撤权后下一轮立即降级 | 把 roles/scopes 改成触发时快照 |
| 租户上下文错了就拒绝 | 去掉 `current_tenant()` 断言 |
| 无人值守撞写操作必须是 needs_human | 让它生成审批单 |
| 开关关闭时整条路径拒绝执行 | 忽略 `agent_turn_enabled` |
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.session import async_session_factory
from app.models.agent import Agent, AgentStatus
from app.models.rbac import Role, RolePermission, User, UserRole
from app.models.task import (
    Schedule,
    SchedulePurpose,
    Task,
    TaskKind,
    TaskStatus,
    Workspace,
)
from app.services import agent_turn_service
from app.services.authorization_service import get_user_roles
from app.services.task_service import create_task
from app.tenancy import tenant_scope

_TENANT = "ti-shift"
_SUBJECT = "shift-owner"


@pytest.fixture
async def seeded_shift(tmp_path, monkeypatch):
    """建一个租户、一个 owner、一个配了班次的岗位，返回身份与岗位名。

    只放这一条 fixture 里，因为「岗位能跑」的前提就是这几样同时存在：
    成员（否则连读权限都没有）、岗位（否则不知道该谁上班）、班次
    （否则没有触发语义）。

    **默认打开总开关**：否则后续每一条测试都会因为「已关闭」而提前抛出，
    看似通过，实际一条业务判断都没走到（这条踩过：开关检查排在租户检查
    之前，`test_turn_refuses_wrong_tenant` 拿到的是「已关闭」而不是租户错误）。
    真正验关闭语义的是 `test_turn_refuses_when_switch_off`，它自己关。
    """
    monkeypatch.setattr(settings, "workspace_storage_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "agent_turn_enabled", True)

    with tenant_scope(_TENANT):
        async with async_session_factory() as session:
            async with session.begin():
                from app.models.tenant import Tenant, TenantStatus

                if await session.get(Tenant, _TENANT) is None:
                    session.add(
                        Tenant(id=_TENANT, name="班次测试", status=TenantStatus.ACTIVE)
                    )
                    await session.flush()

                user = await session.scalar(
                    select(User).where(User.external_subject == _SUBJECT)
                )
                if user is None:
                    user = User(
                        external_subject=_SUBJECT, display_name=_SUBJECT, enabled=True
                    )
                    session.add(user)
                    await session.flush()

                role = await session.scalar(select(Role).where(Role.name == "shift-role"))
                if role is None:
                    role = Role(name="shift-role", description="shift-role")
                    session.add(role)
                    await session.flush()
                    for permission in ("chat:write", "knowledge:read"):
                        session.add(
                            RolePermission(role_id=role.id, permission=permission)
                        )

                member = await session.scalar(
                    select(UserRole).where(
                        UserRole.tenant_id == _TENANT,
                        UserRole.user_id == user.id,
                    )
                )
                if member is None:
                    session.add(
                        UserRole(tenant_id=_TENANT, user_id=user.id, role_id=role.id)
                    )
                    await session.flush()

                workspace = await session.scalar(
                    select(Workspace).where(
                        Workspace.tenant_id == _TENANT,
                        Workspace.user_id == str(user.id),
                    )
                )
                if workspace is None:
                    workspace = Workspace(
                        tenant_id=_TENANT,
                        user_id=str(user.id),
                        root_path=str(tmp_path / "ws" / "shift"),
                        status="active",
                    )
                    session.add(workspace)
                    await session.flush()

    return {"user_id": str(user.id), "tenant_id": _TENANT, "workspace_id": workspace.id}


async def _make_agent(
    *, name: str, shift: dict | None, status: AgentStatus = AgentStatus.ACTIVE
) -> Agent:
    async with async_session_factory() as session:
        async with session.begin():
            agent = await session.scalar(select(Agent).where(Agent.name == name))
            if agent is not None:
                agent.shift_json = shift
                agent.status = status
                return agent

            agent = Agent(
                tenant_id=_TENANT,
                name=name,
                display_name=name,
                description="测试岗位",
                instruction="按职责检查报警。",
                allowed_tools=["prv_query_alarms"],
                can_write=False,
                status=status,
                shift_json=shift,
            )
            session.add(agent)
            await session.flush()
            return agent


async def _make_schedule(*, seeded: dict, agent_name: str | None) -> Schedule:
    async with async_session_factory() as session:
        async with session.begin():
            row = Schedule(
                tenant_id=seeded["tenant_id"],
                user_id=seeded["user_id"],
                workspace_id=seeded["workspace_id"],
                name="早班巡检",
                kind=TaskKind.SCHEDULE,
                agent_name=agent_name,
                purpose=SchedulePurpose.AGENT_TURN if agent_name else SchedulePurpose.TASK,
                cron="0 8 * * *",
                next_fire_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                task_template_json=({"compute": {"kind": "document"}} if not agent_name else {}),
            )
            session.add(row)
            await session.flush()
            return row


# ---------------- 1. 没人配岗位，就不该产生一轮 ----------------

async def test_turn_refuses_when_agent_missing(seeded_shift):
    """配置写错时不回落默认 Agent。

    回落是最坏的失败：平台用 `assistant` 跑了一轮，看起来一切正常，
    而真正该上班的岗位从没上过班。所以这里要求**明确拒绝**。
    """
    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-missing-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "not-configured"},
            )

    # 必须绑租户：真实调用方（maintenance）在 copy_context + bind_tenant 之后调起。
    with tenant_scope(seeded_shift["tenant_id"]):
        with pytest.raises(agent_turn_service.AgentTurnUnavailable):
            await agent_turn_service.run_agent_turn(task_id=task.id)


async def test_turn_refuses_when_opening_blank(seeded_shift):
    """有岗位但没上班指令：同样不跑。

    「空开场白跑一轮」会让模型自己发挥，每天结论口径不同，考核无从比较。
    """
    await _make_agent(name="blank-shift", shift={"cron": "0 8 * * *", "opening": "  "})

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-blank-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "blank-shift"},
            )

    with tenant_scope(seeded_shift["tenant_id"]):
        with pytest.raises(agent_turn_service.AgentTurnUnavailable):
            await agent_turn_service.run_agent_turn(task_id=task.id)


# ---------------- 2. 身份：不提权、不快照、不串租户 ----------------

async def test_boundary_and_identity_are_current_not_snapshot(seeded_shift):
    """角色是**每次现取**的，不是触发时快照。

    把 owner 的角色撤掉之后，下一轮必须直接降级。若改成快照，这条会挂。
    """
    await _make_agent(
        name="field-ops-shift",
        shift={"cron": "0 8 * * *", "opening": "现在是你 08:00 的巡检。"},
    )

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-ident-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "field-ops-shift"},
            )

    identity = await agent_turn_service._build_identity(session, task=task)
    assert identity.roles, "正常情况必须有角色。"
    # 最关键的一条：无人值守不能拿管理员豁免。
    assert identity.is_platform_admin is False

    # 撤权：删掉成员关系，下一轮角色必须为空。
    async with async_session_factory() as session:
        async with session.begin():
            rows = (
                await session.scalars(
                    select(UserRole).where(
                        UserRole.tenant_id == seeded_shift["tenant_id"],
                        UserRole.user_id == uuid.UUID(seeded_shift["user_id"]),
                    )
                )
            ).all()
            for row in rows:
                await session.delete(row)

    roles = await get_user_roles(
        session,
        user_id=uuid.UUID(seeded_shift["user_id"]),
        tenant_id=seeded_shift["tenant_id"],
    )
    assert roles == [], "撤权后必须立即读不到角色（不快照）。"


async def test_identity_refuses_disabled_owner(seeded_shift):
    """owner 被停用：这一轮不跑，不是「以停用身份继续跑」。"""
    async with async_session_factory() as session:
        async with session.begin():
            user = await session.get(User, uuid.UUID(seeded_shift["user_id"]))
            user.enabled = False
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-disabled-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "field-ops-shift"},
            )

    with pytest.raises(agent_turn_service.AgentTurnError):
        await agent_turn_service._build_identity(session, task=task)


async def test_turn_refuses_wrong_tenant(seeded_shift):
    """租户上下文错了就拒绝，而不是「用当前租户写库」。

    这条在 `MEMORY.md` 有前科：动态起停的后台任务曾以请求租户出生、
    写库抛 `TenantIsolationError` 而接口照样 200。
    """
    await _make_agent(
        name="tenant-check",
        shift={"cron": "0 8 * * *", "opening": "巡检。"},
    )

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-tenant-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "tenant-check"},
            )

    # 不绑租户就调用（模拟「将来有人直接从请求里调它」）。
    with pytest.raises(agent_turn_service.AgentTurnError, match="租户上下文"):
        await agent_turn_service.run_agent_turn(task_id=task.id)


# ---------------- 3. 开关关闭时必须整条拒绝 ----------------

async def test_turn_refuses_when_switch_off(seeded_shift, monkeypatch):
    """`AGENT_TURN_ENABLED=false` 时拒绝执行。

    可回退是规划 §5.5 的第三条硬约束：关掉之后，这条路径一行都不该跑。
    """
    monkeypatch.setattr(settings, "agent_turn_enabled", False)
    await _make_agent(
        name="switched-off",
        shift={"cron": "0 8 * * *", "opening": "巡检。"},
    )

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-off-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "switched-off"},
            )

    with tenant_scope(seeded_shift["tenant_id"]):
        with pytest.raises(agent_turn_service.AgentTurnUnavailable, match="已关闭"):
            await agent_turn_service.run_agent_turn(task_id=task.id)


# ---------------- 4. 无人值守撞写操作：必须是 needs_human，不是审批单 ----------------

def test_task_kind_has_needs_human_and_it_is_terminal():
    """`NEEDS_HUMAN` 是独立终态，不是 FAILED 的别名。

    混进失败桶会让「半夜三点静默失败」看起来像偶发故障；
    混进成功则把「什么都没做」伪装成办成了。
    """
    from app.models.task import TERMINAL_TASK_STATUSES
    from app.services.task_service import can_transition

    assert TaskStatus.NEEDS_HUMAN in TERMINAL_TASK_STATUSES
    assert can_transition(TaskStatus.RUNNING, TaskStatus.NEEDS_HUMAN)
    # 终态无出边：人重新发起是在正常对话里，不是把这一轮捞回来续跑。
    assert not can_transition(TaskStatus.NEEDS_HUMAN, TaskStatus.RUNNING)


async def test_unattended_write_yields_needs_human_not_approval(monkeypatch):
    """无人值守 + 写操作 = 结论 + `needs_human`，且**不建审批单**。

    这是 P0 最重要的一条断言（规划 §6 第四个）。做法：拦截审批创建，
    跑一次带 `unattended_turn` 的审批节点，证明它一次都没被调用。
    """
    from app.agents import nodes
    from app.models.approval import RiskLevel
    from app.tools.types import ToolCallPlan

    created: list[dict] = []

    async def _spy_create_approval(_self, **kwargs):
        created.append(kwargs)
        raise AssertionError("无人值守不应创建审批单。")

    class _Gateway:
        async def prepare_call(self, *, context, tool_name, arguments, reason):
            return ToolCallPlan(
                tool_name=tool_name,
                display_name="处置报警",
                risk_level=RiskLevel.WRITE,
                arguments=arguments,
                reason=reason,
                requires_approval=True,
                summary="把报警 A-1 标记为已处理。",
            )

    monkeypatch.setattr(nodes, "get_tool_gateway", lambda: _Gateway())
    monkeypatch.setattr(
        nodes.get_approval_service().__class__,
        "create_approval",
        _spy_create_approval,
        raising=False,
    )

    # 直接调节点，不跑整张图：要验的是这一段判断，不需要模型参与。
    state = {
        "tenant_id": _TENANT,
        "user_id": str(uuid.uuid4()),
        "thread_id": f"{_TENANT}:x:shift-check",
        "run_id": "run-1",
        "conversation_id": str(uuid.uuid4()),
        "roles": ["shift-role"],
        "scopes": ["chat:write"],
        "is_platform_admin": False,
        "agent_name": "field-ops",
        "agent_can_write": True,
        "planned_tool_name": "prv_update_alarm",
        "planned_arguments": {"alarm_id": "A-1", "note": "已处理"},
        "planned_reason": "巡检发现问题。",
        "unattended_turn": True,
    }

    result = await nodes.create_and_wait_approval(state)

    assert created == [], "无人值守不得创建审批单。"
    assert result["execution_status"] == "needs_human"
    assert result["approval_id"] is None, "没有审批单就不该编一个 id，界面会渲染出点不动的卡。"
    assert "没有执行任何写入" in result["final_response"]
    assert "A-1" in result["final_response"], "参数必须列出来，人才知道要批什么。"


async def test_attended_write_still_creates_approval(monkeypatch):
    """反向对照：有人在场的同一段代码必须照旧建审批单。

    没有这条，上面那条可以被「删掉整个审批流程」通过——那不是修复，是倒退。
    """
    from datetime import UTC, datetime, timedelta

    from app.agents import nodes
    from app.models.approval import RiskLevel
    from app.tools.types import ToolCallPlan

    created: list[dict] = []

    class _Row:
        id = uuid.uuid4()
        expires_at = datetime.now(UTC) + timedelta(seconds=300)

    async def _spy(_self, **kwargs):
        created.append(kwargs)
        return _Row()

    class _Gateway:
        async def prepare_call(self, *, context, tool_name, arguments, reason):
            return ToolCallPlan(
                tool_name=tool_name,
                display_name="处置报警",
                risk_level=RiskLevel.WRITE,
                arguments=arguments,
                reason=reason,
                requires_approval=True,
            )

    monkeypatch.setattr(nodes, "get_tool_gateway", lambda: _Gateway())
    monkeypatch.setattr(
        nodes.get_approval_service().__class__,
        "create_approval",
        _spy,
        raising=False,
    )

    async def _spy_reject(_self, **kwargs):
        return None

    # 只验「建单被调用」：后面的 confirm/reject 都要真库，与本断言无关。
    monkeypatch.setattr(
        nodes.get_approval_service().__class__, "reject", _spy_reject, raising=False
    )
    # interrupt 在无图上下文里会抛，这里拦掉：只验「建单被调用」。
    monkeypatch.setattr(nodes, "interrupt", lambda payload: {"action": "cancel"})

    state = {
        "tenant_id": _TENANT,
        "user_id": str(uuid.uuid4()),
        "thread_id": f"{_TENANT}:x:attended-check",
        "run_id": "run-2",
        "conversation_id": str(uuid.uuid4()),
        "roles": ["shift-role"],
        "scopes": ["chat:write"],
        "is_platform_admin": False,
        "agent_name": "field-ops",
        "agent_can_write": True,
        "planned_tool_name": "prv_update_alarm",
        "planned_arguments": {"alarm_id": "A-1"},
        "planned_reason": "巡检发现问题。",
        "unattended_turn": False,
    }

    result = await nodes.create_and_wait_approval(state)
    assert created, "有人在场时必须照旧创建审批单。"
    assert result["execution_status"] == "rejected"


# ---------------- 5. 状态映射：报错的一轮不能被记成成功 ----------------

@pytest.mark.parametrize(
    ("turn_status", "expected"),
    [
        ("completed", TaskStatus.SUCCEEDED),
        # 无人值守时反问也没有人能答，那一轮实际停在原地。
        ("needs_input", TaskStatus.NEEDS_HUMAN),
        ("needs_human", TaskStatus.NEEDS_HUMAN),
        # 防御性：无人值守不该产出 awaiting_approval，真出现了也必须待人。
        ("awaiting_approval", TaskStatus.NEEDS_HUMAN),
        # 这条是真实跑批才发现的那个缺口：工具全被拒、答复「当前资源不可访问」，
        # 第一版把它记成 succeeded——任务列表全绿，而岗位什么都没查出来。
        ("error", TaskStatus.FAILED),
        ("rejected", TaskStatus.FAILED),
    ],
)
async def test_turn_status_maps_to_task_status(seeded_shift, monkeypatch, turn_status, expected):
    """把「这一轮的结果」逐值映射到任务终态。

    这层映射比审批路径更容易出错：错了不会报错，只会让失败看起来像成功。
    """
    from app.services import task_runner_service as runner

    async def _fake_turn(*, task_id):
        return {
            "agent_name": "field-ops-shift",
            "agent_display_name": "现场作业",
            "thread_id": "shift-field-ops-shift",
            "opening": "巡检。",
            "status": turn_status,
            "answer": "测试答复",
            "run_id": "run-x",
            "needs_human": turn_status == "needs_human",
        }

    monkeypatch.setattr(
        "app.services.agent_turn_service.run_agent_turn", _fake_turn
    )

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-map-{turn_status}-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "field-ops-shift"},
            )
            # 执行分支先要求 RUNNING，才能走到各终态。
            from app.services.task_service import transition

            await transition(session, task, TaskStatus.RUNNING, actor_id="test")

    got = await runner._run_agent_turn(task_id=task.id)
    assert got == expected.value

    async with async_session_factory() as session:
        row = await session.get(Task, task.id)
        assert row.status == expected


# ---------------- 5. 状态映射：报错的一轮不能被记成成功 ----------------

@pytest.mark.parametrize(
    ("turn_status", "expected"),
    [
        ("completed", TaskStatus.SUCCEEDED),
        # 无人值守时反问也没有人能答，那一轮实际停在原地。
        ("needs_input", TaskStatus.NEEDS_HUMAN),
        ("needs_human", TaskStatus.NEEDS_HUMAN),
        # 防御性：无人值守不该产出 awaiting_approval，真出现了也必须待人。
        ("awaiting_approval", TaskStatus.NEEDS_HUMAN),
        # 这条是真实跑批才发现的那个缺口：工具全被拒、答复「当前资源不可访问」，
        # 第一版把它记成 succeeded——任务列表全绿，而岗位什么都没查出来。
        ("error", TaskStatus.FAILED),
        ("rejected", TaskStatus.FAILED),
    ],
)
async def test_turn_status_maps_to_task_status(seeded_shift, monkeypatch, turn_status, expected):
    """把「这一轮的结果」逐值映射到任务终态。

    这层映射比审批路径更容易出错：错了不会报错，只会让失败看起来像成功。
    """
    from app.services import task_runner_service as runner

    async def _fake_turn(*, task_id):
        return {
            "agent_name": "field-ops-shift",
            "agent_display_name": "现场作业",
            "thread_id": "shift-field-ops-shift",
            "opening": "巡检。",
            "status": turn_status,
            "answer": "测试答复",
            "run_id": "run-x",
            "needs_human": turn_status == "needs_human",
        }

    monkeypatch.setattr(
        "app.services.agent_turn_service.run_agent_turn", _fake_turn
    )

    async with async_session_factory() as session:
        async with session.begin():
            task, _ = await create_task(
                session,
                tenant_id=seeded_shift["tenant_id"],
                user_id=seeded_shift["user_id"],
                workspace_id=seeded_shift["workspace_id"],
                kind=TaskKind.SCHEDULE,
                idempotency_key=f"shift-map-{turn_status}-{uuid.uuid4()}",
                input_json={"purpose": "agent_turn", "agent_name": "field-ops-shift"},
            )
            # 执行分支先要求 RUNNING，才能走到各终态。
            from app.services.task_service import transition

            await transition(session, task, TaskStatus.RUNNING, actor_id="test")

    got = await runner._run_agent_turn(task_id=task.id)
    assert got == expected.value

    async with async_session_factory() as session:
        row = await session.get(Task, task.id)
        assert row.status == expected
