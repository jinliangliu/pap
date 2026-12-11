# tests/integration/test_custom_tool_connector_id.py
"""自定义工具通过 API 绑定连接器。

盯的是今天在生产上靠人工改库补关联的那个缺口：
创建/更新 API 必须能直接落 connector_id，且注册时带上连接器，
否则 URL 前缀与租户凭据都拿不到，工具看起来"已注册"却调不通。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from app.db.session import async_session_factory
from app.models.connector import Connector, ConnectorAuthType, ConnectorKind
from app.models.custom_tool import CustomTool
from app.services.custom_tool_service import unregister_row
from app.tools.dependencies import get_tool_gateway

pytestmark = pytest.mark.anyio

BASE = "/api/v1/admin/tools"


def _payload(name: str = "e2e_bound_tool", **overrides) -> dict:
    data = {
        "name": name,
        "display_name": "绑定连接器的工具",
        "description": "验证 connector_id 落库与注册",
        "method": "GET",
        "url": "http://127.0.0.1:9999/ping",
        "risk_level": "read",
        "timeout_seconds": 15,
        "params": [],
        "headers": {},
        "enabled": True,
    }
    data.update(overrides)
    return data


@pytest.fixture
async def clean():
    yield
    gateway = get_tool_gateway()
    async with async_session_factory() as session:
        async with session.begin():
            names = (await session.scalars(select(CustomTool.name))).all()
            await session.execute(delete(CustomTool))
            await session.execute(delete(Connector))
    for name in names:
        unregister_row(gateway, name)


async def _create_connector(admin_client, name: str) -> int:
    response = await admin_client.post(
        "/api/v1/connectors",
        json={
            "name": name,
            "display_name": name,
            "kind": "http",
            "base_url": "http://127.0.0.1:9999",
            "auth_type": "bearer",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_create_with_connector_id_persists_and_registers(
    admin_client, clean
) -> None:
    cid = await _create_connector(admin_client, "e2e_bind_connector")

    response = await admin_client.post(BASE, json=_payload(connector_id=cid))
    assert response.status_code == 201, response.text
    assert response.json()["registered"] is True

    async with async_session_factory() as session:
        row = await session.scalar(
            select(CustomTool).where(CustomTool.name == "e2e_bound_tool")
        )
        assert row is not None
        assert row.connector_id == cid

    definition = get_tool_gateway().get_tool("e2e_bound_tool")
    assert definition is not None
    assert definition.connector_id == cid
    assert definition.connector_name == "e2e_bind_connector"


async def test_create_with_unknown_connector_is_rejected(admin_client, clean) -> None:
    response = await admin_client.post(BASE, json=_payload(connector_id=999999))
    assert response.status_code == 400, response.text
    assert "连接器不存在" in response.json()["detail"]


async def test_update_can_bind_and_unbind_connector(admin_client, clean) -> None:
    cid = await _create_connector(admin_client, "e2e_bind_connector_2")
    created = await admin_client.post(BASE, json=_payload())
    assert created.status_code == 201, created.text
    tool_id = created.json()["id"]

    bound = await admin_client.put(f"{BASE}/{tool_id}", json={"connector_id": cid})
    assert bound.status_code == 200, bound.text
    assert get_tool_gateway().get_tool("e2e_bound_tool").connector_id == cid

    unbound = await admin_client.put(f"{BASE}/{tool_id}", json={"connector_id": None})
    assert unbound.status_code == 200, unbound.text
    assert get_tool_gateway().get_tool("e2e_bound_tool").connector_id is None
