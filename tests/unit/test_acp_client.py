# tests/unit/test_acp_client.py
"""ACP 客户端：真子进程、真 JSON-RPC。

不 mock 传输层。原因很直接——这类客户端最常坏的地方不是业务逻辑，
而是时序：agent 在 prompt 期间**先**发通知、**再**发权限请求，
如果客户端按「发一条读一行」实现，在这里就会死锁。用假 transport
测不出来，必须有一个会真的插话的对端。

盯四件事：

1. 权限请求能被应答，且默认拒绝；
2. 文件写入被限制在工作区内（路径穿越要挡住）；
3. 协议版本不兼容时明确失败，而不是带着猜的语义继续跑；
4. 进程起不来时报「没装」，不是报「协议错误」。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from app.integrations import acp_client
from app.integrations.acp_client import (
    AcpClient,
    AcpPermissionDenied,
    AcpProtocolError,
    AcpUnavailableError,
    PromptResult,
    run_coding_task,
)

AGENT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_acp_agent.py"


def _command(*flags: str) -> list[str]:
    # -u：别让 Python 缓冲 stdout，否则客户端读不到第一行就超时。
    return [sys.executable, "-u", str(AGENT), *flags]


async def test_full_round_trip_with_permission(tmp_path):
    """一轮完整交互：通知 → 权限请求 → 文件写入 → stopReason。"""
    decisions: list[dict] = []

    async def allow(tool_call, options):
        decisions.append(tool_call)
        return "allow-once"

    # 显式 read-only：只有这个档位才会为「工作区内的一次编辑」发权限请求。
    # workspace-write 下沙箱直接放行，测不到 handler 这条路径。
    result = await run_coding_task(
        command=_command(),
        cwd=str(tmp_path),
        prompt="改一下入口",
        permission_handler=allow,
        timeout=20,
        mode="read-only",
    )

    assert isinstance(result, PromptResult)
    assert result.stop_reason == "end_turn"
    assert "收到：改一下入口" in result.text
    assert decisions and decisions[0]["title"] == "编辑 main.py"

    # 工具调用被记录，且最终状态来自 tool_call_update
    assert result.tool_calls[0]["tool_call_id"] == "call-1"
    assert result.tool_calls[0]["status"] == "completed"

    # fs/write_text_file 真的落盘了
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "改一下入口"


async def test_permission_denied_by_default(tmp_path):
    """不传 handler 时一个都不批：协议层不替平台做治理决定。

    用 read-only 档位测：workspace-write 下工作区内的编辑由沙箱直接放行，
    根本不会走到权限回调——那条路径上没有「批不批」这回事。
    """
    result = await run_coding_task(
        command=_command(),
        cwd=str(tmp_path),
        prompt="改一下入口",
        timeout=20,
        mode="read-only",
    )

    assert result.tool_calls[0]["status"] == "failed"
    assert not (tmp_path / "out.txt").exists()


async def test_protocol_version_mismatch_fails_fast(tmp_path):
    with pytest.raises(AcpProtocolError) as excinfo:
        async with AcpClient(command=_command("--fail-init"), cwd=str(tmp_path)) as client:
            await client.initialize()

    assert "版本" in str(excinfo.value)


async def test_missing_binary_is_reported_as_unavailable(tmp_path):
    with pytest.raises(AcpUnavailableError) as excinfo:
        async with AcpClient(
            command=["definitely-not-a-real-acp-agent-xyz"], cwd=str(tmp_path)
        ) as client:
            await client.initialize()

    assert "找不到" in str(excinfo.value)


async def test_path_outside_workspace_is_refused(tmp_path):
    """绝对路径不等于允许路径：指向工作区外必须拒绝。"""
    client = AcpClient(command=_command(), cwd=str(tmp_path))

    with pytest.raises(AcpPermissionDenied):
        client._resolve_path("/etc/passwd")

    # 工作区内的相对路径正常解析
    assert client._resolve_path("out.txt") == (tmp_path / "out.txt").resolve()


async def test_write_disabled_refuses_file_writes(tmp_path):
    client = AcpClient(command=_command(), cwd=str(tmp_path), allow_workspace_writes=False)

    with pytest.raises(AcpPermissionDenied):
        client._write_text_file({"path": "a.txt", "content": "x"})

    assert not (tmp_path / "a.txt").exists()


async def test_updates_are_collected_only_during_prompt(tmp_path):
    """会话建立阶段的更新不该混进 prompt 结果。"""
    async with AcpClient(command=_command(), cwd=str(tmp_path)) as client:
        await client.initialize()
        session_id = await client.new_session()
        result = await client.prompt(session_id, "你好", timeout=20)

    # 没传 handler → 权限被拒 → 但正文分片仍应收到
    assert "收到：你好" in result.text
    assert result.updates >= 3


# ---------------------------------------------------------------- 作业形状


def test_parse_command_keeps_windows_backslashes():
    """`shlex.split(posix=True)` 会吃掉反斜杠，这是踩过的坑。"""
    win = "C:\\tools\\codex.exe"
    assert acp_client.parse_agent_command(win + " acp") == [win, "acp"]


def test_parse_command_handles_quotes():
    quoted = '"' + "C:\\Program Files\\x.exe" + '" --flag'
    assert acp_client.parse_agent_command(quoted) == [
        "C:\\Program Files\\x.exe",
        "--flag",
    ]


def test_parse_command_rejects_unclosed_quote():
    with pytest.raises(AcpUnavailableError):
        acp_client.parse_agent_command('"C://Program Files//x.exe')


async def test_job_runner_reports_completion(tmp_path):
    runner = acp_client.AcpJobRunner(max_concurrent=1)

    job = await runner.submit(
        command=_command(),
        cwd=str(tmp_path),
        prompt="跑一下",
        permission_handler=lambda call, options=None: _allow(),
        timeout=20,
    )

    assert job.status in ("queued", "running")

    for _ in range(100):
        current = runner.get(job.job_id)
        if current is not None and current.status in ("completed", "failed"):
            break
        await asyncio.sleep(0.05)

    assert current is not None
    assert current.status == "completed", current.error
    assert "收到：跑一下" in current.text
    assert current.finished_at is not None


async def test_submit_requires_acp_enabled(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "acp_enabled", False)

    with pytest.raises(AcpUnavailableError) as excinfo:
        await acp_client.submit_coding_task(prompt="x")

    assert "未启用" in str(excinfo.value)


async def _allow():
    return "allow-once"


# ---------------------------------------------------------------- 改动证据


async def test_allowed_run_records_baseline_and_diff(tmp_path):
    """基线在任务前建、差异在任务后算：这是审批「改了什么」的唯一证据。"""

    async def allow(tool_call, options):
        return "allow-once"

    result = await acp_client.run_coding_task(
        command=_command(),
        cwd=str(tmp_path),
        prompt="写到文件里",
        permission_handler=allow,
        timeout=20,
    )

    assert result.changed_files == ["out.txt"]
    assert "写到文件里" in result.diff
    assert len(result.baseline) >= 7  # 至少是个短 sha


async def test_read_only_mode_refuses_writes(tmp_path):
    """read-only 档位下要写就得问，没人答就不写。

    这不是默认档位：默认是 workspace-write，工作区内可以改。
    read-only 才是「什么都不许改」的那一档。
    """
    result = await acp_client.run_coding_task(
        command=_command(),
        cwd=str(tmp_path),
        prompt="写到文件里",
        timeout=20,
        mode="read-only",
    )

    assert result.changed_files == []
    assert result.diff == ""


async def test_workspace_write_needs_no_handler(tmp_path):
    """默认档位下工作区内直接可写，不经过权限回调。

    这是设计意图：审批发生在 PAP 的确认卡，到这一步人已经点过了；
    再来一道「每个文件都要批」只会让任务在无人值守时卡死。
    """
    result = await run_coding_task(
        command=_command(),
        cwd=str(tmp_path),
        prompt="写到文件里",
        timeout=20,
    )

    assert result.changed_files == ["out.txt"]
    assert (tmp_path / "out.txt").exists()


async def test_unknown_mode_is_rejected(tmp_path):
    """设不上预期档位就直接失败，不静默降级。"""
    with pytest.raises(AcpProtocolError) as excinfo:
        await run_coding_task(
            command=_command(),
            cwd=str(tmp_path),
            prompt="写到文件里",
            timeout=20,
            mode="definitely-not-a-mode",
        )

    assert "档位" in str(excinfo.value)


# ---------------------------------------------------------------- 工具层


def _context(tenant: str = "t1"):
    from app.tools.types import ToolExecutionContext

    return ToolExecutionContext(
        tenant_id=tenant,
        user_id="u1",
        thread_id="th1",
        run_id="r1",
        request_id="req1",
    )


def test_tools_absent_when_acp_disabled(monkeypatch):
    from app.core.config import settings
    from app.tools.builtins import acp_tools

    monkeypatch.setattr(settings, "acp_enabled", False)
    assert acp_tools.build_acp_tools() == []


async def test_submit_then_status_returns_changes(monkeypatch, tmp_path):
    from dataclasses import replace

    from app.core.config import settings
    from app.tools.builtins import acp_tools

    monkeypatch.setattr(settings, "acp_enabled", True)
    monkeypatch.setattr(
        settings, "acp_agent_command", f'"{sys.executable}" -u "{AGENT}"'
    )
    monkeypatch.setattr(settings, "acp_workspace_root", str(tmp_path))
    monkeypatch.setattr(settings, "acp_task_timeout_seconds", 30.0)

    ctx = _context()

    submitted = await acp_tools.submit_task(ctx, {"prompt": "生成 out.txt"})
    assert submitted.success, submitted.message
    job_id = submitted.external_operation_id
    assert job_id

    for _ in range(200):
        current = await acp_tools.task_status(ctx, {"job_id": job_id})
        if current.result.get("status") in ("completed", "failed"):
            break
        await asyncio.sleep(0.05)

    assert current.result["status"] == "completed", current.result.get("error")
    assert "out.txt" in current.result["changed_files"]
    assert current.result["diff"]

    # verifier 核的是「提交发生了」，不是「代码改对了」
    verified = await acp_tools.verify_submitted(
        replace(ctx, external_operation_id=job_id), {}
    )
    assert verified.verified is True
    assert verified.verification["baseline"]


async def test_status_hides_other_tenant_job(monkeypatch, tmp_path):
    from app.core.config import settings
    from app.tools.builtins import acp_tools

    monkeypatch.setattr(settings, "acp_enabled", True)
    monkeypatch.setattr(
        settings, "acp_agent_command", f'"{sys.executable}" -u "{AGENT}"'
    )
    monkeypatch.setattr(settings, "acp_workspace_root", str(tmp_path))
    monkeypatch.setattr(settings, "acp_task_timeout_seconds", 30.0)

    submitted = await acp_tools.submit_task(_context("t1"), {"prompt": "x"})
    job_id = submitted.external_operation_id

    peek = await acp_tools.task_status(_context("t2"), {"job_id": job_id})
    assert peek.success is False
    assert peek.error_code == "job_not_found"


async def test_preflight_rejects_without_command(monkeypatch):
    from app.core.config import settings
    from app.tools.builtins import acp_tools

    monkeypatch.setattr(settings, "acp_enabled", True)
    monkeypatch.setattr(settings, "acp_agent_command", "  ")

    reason = await acp_tools._preflight(_context(), {})
    assert reason and "ACP_AGENT_COMMAND" in reason


# ---------------------------------------------------------------- 基线隔离


def test_baseline_never_uses_an_enclosing_repo(tmp_path):
    """工作区落在某个仓库的子目录里时，基线必须建在工作区自己身上。

    2026-12-11 生产实测：默认工作区 `./data/acp/...` 在平台仓库里，
    `git rev-parse --git-dir` 一路向上找到主仓并成功返回，于是
    `git add -A` + commit 打在了平台主仓上，多出一个 `acp-baseline` 提交。
    这道断言就是那次事故的守门人。
    """
    import subprocess

    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "a.txt").write_text("x", encoding="utf-8")
    git = ["git", "-C", str(outer)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    outer_head = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    inner = outer / "inner"
    inner.mkdir()
    sha = acp_client.init_baseline(str(inner))

    # 内层长出了自己的仓库，且基线就是它的提交
    assert (inner / ".git").exists()
    assert sha != outer_head

    # 外层的 HEAD 一动没动
    after = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert after == outer_head

    # 外层没有把内层文件 staged 进去（未跟踪的目录本身是正常的）
    staged = subprocess.run(
        [*git, "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert staged.strip() == ""


def test_spawn_env_excludes_service_secrets(monkeypatch):
    """子进程的环境里不能有服务自己的凭据。

    服务进程的 env 由 systemd 的 EnvironmentFile 注入，含 DATABASE_URL
    与 SANDBOX_API_KEY。整份继承的话，codex 跑一句 `env` 就读到了。
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/pap")
    monkeypatch.setenv("SANDBOX_API_KEY", "sk-sandbox")
    monkeypatch.setenv("MCP_TENANT_TOKENS", '{"default":"tok"}')

    client = acp_client.AcpClient(command=_command(), cwd=".")
    env, _ = client._spawn_environment()

    assert "DATABASE_URL" not in env
    assert "SANDBOX_API_KEY" not in env
    assert "MCP_TENANT_TOKENS" not in env
    # 跑起来必须的还在
    assert env.get("PATH")
