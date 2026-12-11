# tests/integration/test_agent_shift_api.py
"""班次接口的闭环：配置写下来，就必须真的落成一条调度行。

这条链路最容易出的错不是报错，而是**静默不触发**：`agents.shift_json` 存了，
界面显示「已配置」，而 `schedules` 里没有对应的行，岗位永远不上班。
所以这里的断言不看响应码，看库里的行。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from app.db.session import async_session_factory
from app.models.agent import Agent
from app.models.rbac import Role, RolePermission
from app.models.task import Schedule, SchedulePurpose
from app.tenancy.context import tenant_scope

TENANT = "default"


@pytest.fixture(autouse=True)
async def _clean_agents(session, seeded_identity):
    await session.execute(delete(Schedule))
    await session.execute(delete(Agent))
    await session.commit()
    yield
    await session.execute(delete(Schedule))
    await session.execute(delete(Agent))
    # 撤掉本文件授出去的 `agent:write`：角色是**跨用例共享**的，
    # 不撤的话排在后面的 `test_agents.py` 会看到「成员能管理智能体」，
    # 那两条断言 `can_manage is False` 的用例就红了（实际踩过）。
    role = await session.scalar(select(Role).where(Role.name == "tester"))
    if role is not None:
        await session.execute(
            delete(RolePermission).where(
                RolePermission.role_id == role.id,
                RolePermission.permission.in_(
                    ["agent:write", "agent:read"]
                ),
            )
        )
    await session.commit()


async def _grant(session, permission: str) -> None:
    role = await session.scalar(select(Role).where(Role.name == "tester"))
    assert role is not None
    exists = await session.scalar(
        select(RolePermission).where(
            RolePermission.role_id == role.id,
            RolePermission.permission == permission,
        )
    )
    if exists is None:
        session.add(RolePermission(role_id=role.id, permission=permission))
        await session.commit()


async def _seed_agent(name: str = "field-ops") -> None:
    async with async_session_factory() as db:
        async with db.begin():
            db.add(
                Agent(
                    tenant_id=TENANT,
                    name=name,
                    display_name="现场作业",
                    description="巡检",
                    instruction="检查报警。",
                    allowed_tools=["prv_query_alarms"],
                    can_write=False,
                    status="active",
                )
            )


async def test_set_shift_creates_schedule_row(client, session, seeded_identity):
    """PUT shift 必须同时写 shift_json 与 schedules 行。"""
    await _grant(session, "agent:write")
    await _seed_agent()

    resp = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={
            "cron": "0 8 * * *",
            "timezone_offset_hours": 8,
            "opening": "现在是你 08:00 的巡检。按职责检查过去 8 小时的报警，只读。",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # 响应里要能看出「配置存了」和「调度行落了」两件事。
    assert body["cron"] == "0 8 * * *"
    assert body["schedule_id"], "配了班次却没落调度行 —— 这个岗位永远不会触发。"
    assert body["enabled"] is True
    assert body["next_fire_at"]

    with tenant_scope(TENANT):
        async with async_session_factory() as db:
            row = await db.scalar(
                select(Schedule).where(Schedule.agent_name == "field-ops")
            )
            assert row is not None
            assert row.purpose == SchedulePurpose.AGENT_TURN
            assert row.cron == "0 8 * * *"
            assert row.enabled is True
            # 没有 compute：agent_turn 的执行分支在 task_runner 里单独走，
            # 写一个假 compute 会让「有没有配置」变模糊。
            assert (row.task_template_json or {}) == {}


async def test_clear_cron_disables_instead_of_deleting(client, session, seeded_identity):
    """取消班次 = 停用，不是删行。

    删掉会让已发生的触发与任务挂在孤儿 schedule_id 上。
    """
    await _grant(session, "agent:write")
    await _seed_agent()

    first = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={"cron": "0 8 * * *", "opening": "巡检。"},
    )
    assert first.status_code == 200, first.text
    schedule_id = first.json()["schedule_id"]

    cleared = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={"cron": "", "opening": ""},
    )
    assert cleared.status_code == 200, cleared.text
    body = cleared.json()
    assert body["cron"] == ""
    assert body["enabled"] is False
    assert body["schedule_id"] == schedule_id, "行必须还在，只是停用。"

    with tenant_scope(TENANT):
        async with async_session_factory() as db:
            row = await db.scalar(
                select(Schedule).where(Schedule.agent_name == "field-ops")
            )
            assert row is not None and row.enabled is False


async def test_shift_requires_opening(client, session, seeded_identity):
    """配了 cron 就必须给开场白，否则模型每天口径不同，考核无从比较。"""
    await _grant(session, "agent:write")
    await _seed_agent()

    resp = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={"cron": "0 8 * * *", "opening": "   "},
    )
    assert resp.status_code == 400
    assert "上班指令" in resp.json()["detail"]


async def test_bad_cron_is_rejected_before_it_fires(client, session, seeded_identity):
    """cron 写错要当场 400。

    等到触发时才发现就晚了：那一轮没人看着，错误只会落进日志。
    """
    await _grant(session, "agent:write")
    await _seed_agent()

    resp = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={"cron": "这不是一个 cron", "opening": "巡检。"},
    )
    assert resp.status_code == 400

    with tenant_scope(TENANT):
        async with async_session_factory() as db:
            assert (
                await db.scalar(select(Schedule).where(Schedule.agent_name == "field-ops"))
            ) is None, "校验失败不能留下半条调度行。"


async def test_shift_reports_switch_state(client, session, seeded_identity):
    """总开关关着时，配置照样能存，但响应必须说明「不会真的跑」。

    「我配好了，但平台把它关了」与「我没配」是两件事，界面不能混成一件。
    """
    await _grant(session, "agent:write")
    await _seed_agent()

    resp = await client.put(
        "/api/v1/agents/field-ops/shift",
        json={"cron": "0 8 * * *", "opening": "巡检。"},
    )
    assert resp.status_code == 200
    # 默认关闭（config 里 default=False）：存量部署升级后不会凭空开始烧钱。
    assert resp.json()["turn_enabled"] is False
