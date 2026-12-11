# app/tools/builtins/acp_tools.py
"""把 ACP 编程智能体接成两个工具：提交、查结果。

## 为什么是「两个」而不是一个

工具超时与对话超时都远短于一次改代码（20s / 160s vs 十几分钟）。
一个阻塞式工具只有两种结局：超时，或者把对话拖死。所以必须拆成
「提交拿 job_id」与「按 id 查状态」，与 `codex_submit` / `codex_job_status` 同形。

## 写工具的核验证据从哪来

`acp_submit_task` 标 `write`，审批通过后它做两件事：给工作区打 git 基线、
起一个后台作业。verifier 核的是**这两件事真的发生了**——基线提交存在、
作业在表里、租户对得上。

它**不**声称「代码改对了」：那是作业跑完之后、`acp_task_status` 拿
`changed_files` 与 `diff` 才能回答的事。把两者混成一句「已核验」，
就会让审批单在代码还没动的时候显示「已完成」。

## 为什么要求 git

没有基线就没有 diff，`acp_task_status` 只剩 agent 的自述——而「它说它改了」
不是证据。宁可在提交前明确失败，也不要在任务跑完之后说「验不了」。

## 边界在哪

**在会话档位，不在权限回调。** `codex-acp` 的 `session/new` 默认给 `agent`
（Auto review），该档位下写工作区外的文件是允许的——2026-12-11 实测
`echo > /root/x` 直接落盘。所以每次会话都必须 `set_mode("workspace-write")`，
把可写范围收到 cwd。权限回调则一律拒绝：工作区内的写不会走到那里，
走到那里的都是越界请求。
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.integrations import acp_client
from app.tools.types import (
    RiskLevel,
    ToolDefinition,
    ToolExecutionContext,
    ToolExecutionResult,
)


async def _preflight(context: ToolExecutionContext, arguments: dict[str, Any]) -> str | None:
    """注定失败的提交不该弹确认卡。

    返回的是给用户看的拒绝理由；真正执行时 handler 还会再判一次，
    因为预检到执行之间状态可能变了。
    """
    if not settings.acp_enabled:
        return "ACP 未启用，无法提交编程任务。"
    if not (settings.acp_agent_command or "").strip():
        return "未配置 ACP_AGENT_COMMAND，不知道要拉起哪个编程智能体。"
    return None


async def _summarize(context: ToolExecutionContext, arguments: dict[str, Any]) -> str:
    """确认卡正文。

    审批人不会去读 JSON 参数，所以这里必须把「要发生什么」写成一句话：
    交给谁、在哪个目录、让它做什么。改动内容此时还不存在——正是这一点
    要让人明白：批的是**这件事**，不是一个已经确定的 patch。
    """
    command = acp_client.parse_agent_command(settings.acp_agent_command)
    who = command[0] if command else "（未配置）"
    prompt = str(arguments.get("prompt") or "").strip()
    trimmed = prompt if len(prompt) <= 300 else prompt[:300] + "…"

    return "\n".join(
        [
            f"交给：{who}（ACP）",
            f"工作区：{settings.acp_workspace_root} 下新建独立目录",
            "动作：后台运行一次编程任务，结束后回传文件改动与 diff。",
            "",
            f"任务内容：{trimmed}",
            "",
            "注意：批准的是这次委托，不是一份确定的改动。实际改了哪些文件，"
            "跑完之后用任务状态查看。",
        ]
    )


async def submit_task(
    context: ToolExecutionContext, arguments: dict[str, Any]
) -> ToolExecutionResult:
    prompt = str(arguments.get("prompt") or "").strip()
    if not prompt:
        return ToolExecutionResult(
            success=False,
            message="缺少任务内容（prompt）。",
            error_code="invalid_arguments",
        )

    allow_writes = bool(arguments.get("allow_writes", True))

    try:
        job = await acp_client.submit_coding_task(
            prompt=prompt,
            workspace=str(arguments.get("workspace") or "") or None,
            tenant_id=context.tenant_id,
            # 不传放宽 handler：默认拒绝一切权限请求。
            #
            # 早先这里传的是「审批通过就放行所有 allow 项」。那个设计在
            # `workspace-write` 档位下是多余的（工作区内写根本不请求权限），
            # 在有越界请求时却是有害的——它会替一个「想写工作区外」的请求点同意。
            # 现在边界由会话档位 + 默认拒绝组成：工作区内自由改，越界一律拒。
            allow_workspace_writes=allow_writes,
        )
    except acp_client.AcpUnavailableError as exc:
        return ToolExecutionResult(
            success=False,
            message=str(exc),
            error_code="acp_unavailable",
        )

    return ToolExecutionResult(
        success=True,
        message=(
            f"已提交编程任务 {job.job_id}，工作区 {job.cwd}。"
            "任务在后台运行，用 acp_task_status 查结果与改动。"
        ),
        result={
            "job_id": job.job_id,
            "workspace": job.cwd,
            "baseline": job.baseline,
            "status": job.status,
        },
        # 恢复与核验都靠这个标识按 id 回读作业。
        external_operation_id=job.job_id,
    )


async def task_status(
    context: ToolExecutionContext, arguments: dict[str, Any]
) -> ToolExecutionResult:
    job_id = str(arguments.get("job_id") or "").strip()
    job = acp_client.get_job_runner().get(job_id)

    if job is None or (job.tenant_id and job.tenant_id != context.tenant_id):
        # 不存在与别人的作业返回同一句：区分了就成了一条探测原语。
        return ToolExecutionResult(
            success=False,
            message="找不到这个任务，或它不属于当前租户。",
            error_code="job_not_found",
        )

    payload = job.public()

    if job.status in ("queued", "running"):
        message = f"任务 {job_id} 仍在运行（{job.status}），暂无改动可查。"
    elif job.status == "failed":
        message = f"任务 {job_id} 失败：{job.error or '未给出原因'}"
    elif not job.changed_files:
        # 跑完了但一个文件都没动：这是「没有产出」，不是「产出为空」。
        message = f"任务 {job_id} 已结束，但没有改动任何文件。"
    else:
        message = (
            f"任务 {job_id} 已结束，改动 {len(job.changed_files)} 个文件："
            + "、".join(job.changed_files[:10])
        )

    return ToolExecutionResult(
        success=job.status == "completed",
        message=message,
        result=payload,
        error_code=None if job.status == "completed" else job.status,
    )


async def verify_submitted(
    context: ToolExecutionContext, arguments: dict[str, Any]
) -> ToolExecutionResult:
    """核验「提交这件事」而不是「代码改对了」。

    正向证据三样：作业在表里、租户对得上、基线提交存在。
    缺任何一样都只能说「核不出结论」——不能因为 handler 返回了 success
    就当作已经发生。
    """
    job_id = str(
        context.external_operation_id or arguments.get("job_id") or ""
    ).strip()
    if not job_id:
        return ToolExecutionResult(
            success=True,
            verified=False,
            message="这次提交没有留下可回读的 job_id。",
            verification={"verified": False, "reason": "no_ref"},
        )

    job = acp_client.get_job_runner().get(job_id)
    if job is None:
        return ToolExecutionResult(
            success=True,
            verified=False,
            message="回读不到这个作业，可能进程已重启（作业表只在内存里）。",
            verification={"verified": False, "reason": "job_missing"},
        )

    if job.tenant_id and job.tenant_id != context.tenant_id:
        return ToolExecutionResult(
            success=True,
            verified=False,
            message="作业归属与当前租户不一致，无法核验。",
            verification={"verified": False, "reason": "tenant_mismatch"},
        )

    if not job.baseline:
        return ToolExecutionResult(
            success=True,
            verified=False,
            message="作业没有基线提交，跑完之后取不出改动差异。",
            verification={"verified": False, "reason": "no_baseline"},
        )

    return ToolExecutionResult(
        success=True,
        verified=True,
        message=f"已提交，基线 {job.baseline[:8]}，作业 {job_id} 状态 {job.status}。",
        verification={
            "verified": True,
            "job_id": job_id,
            "baseline": job.baseline,
            "status": job.status,
        },
    )


def build_acp_tools() -> list[ToolDefinition]:
    """未启用时返回空列表：模型看不到工具，也就不会去调一个必然失败的端点。"""
    if not settings.acp_enabled:
        return []

    return [
        ToolDefinition(
            name="acp_submit_task",
            display_name="委托编程智能体",
            description=(
                "把一个代码任务交给外部编程智能体（Codex / Claude Code 等，走 ACP 协议）"
                "在独立工作区里执行，返回 job_id。"
                "**它看不到本对话**：任务必须自己写完整，说清改哪个文件、改成什么、"
                "怎么算改好了。它改的是独立工作区，不是 PAP 自身的代码。"
                "任务在后台跑，不会立刻有结果；用 acp_task_status 查进度与改动。"
                "适合「改一处代码并给出 diff」，不适合查资料、写文档或回答问题。"
            ),
            kind="python",
            risk_level=RiskLevel.WRITE,
            requires_approval=True,
            required_scopes=("tools:read",),
            timeout_seconds=30,
            input_schema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 8000,
                        "description": (
                            "要它做的事，写成一个完整任务：改哪个文件、改成什么、验收标准。"
                        ),
                    },
                    "workspace": {
                        "type": "string",
                        "description": (
                            "已有工作区目录（绝对路径）。省略则在 ACP_WORKSPACE_ROOT "
                            "下新建一个独立目录。"
                        ),
                    },
                    "allow_writes": {
                        "type": "boolean",
                        "description": "是否允许它在工作区内写文件，默认允许。",
                    },
                },
                "required": ["prompt"],
                "additionalProperties": False,
            },
            handler=submit_task,
            verifier=verify_submitted,
            preflight=_preflight,
            summarize=_summarize,
            verification_hint=(
                "按 job_id 回读作业：作业存在、租户一致、基线提交存在才算提交成功。"
                "代码改了什么要用 acp_task_status 看 changed_files 与 diff。"
            ),
        ),
        ToolDefinition(
            name="acp_task_status",
            display_name="查询编程任务",
            description=(
                "按 job_id 查编程任务的进度与结果。"
                "返回 status（queued/running/completed/failed/cancelled）、"
                "changed_files 与 diff。"
                "`completed` 但 changed_files 为空，表示它跑完了但没改任何文件。"
            ),
            kind="python",
            risk_level=RiskLevel.READ,
            required_scopes=("tools:read",),
            timeout_seconds=20,
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "minLength": 1,
                        "description": "acp_submit_task 返回的 job_id。",
                    }
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
            handler=task_status,
        ),
    ]
