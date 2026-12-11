# app/integrations/acp_client.py
"""ACP（Agent Client Protocol）出向客户端：让 PAP 把活交给 codex / claude-code 这类编程智能体。

## 为什么用 ACP 而不是继续给每家写适配

PAP 现有的 CodeX 是一条自建 HTTP 网关（`deploy/codex-gateway/`）：能跑，但每接一家
就要再写一套「提交 / 轮询 / 取补丁 / 取消」。ACP 把这四件事标准化了：

- `session/new` 代替「建作业」
- `session/prompt` 一次调用跑完一轮，流式进度走 `session/update`
- `session/cancel` 代替「取消作业」
- `session/request_permission` 是**协议内**的权限确认，不是各家自定义

换一家的成本从「写一个适配器」降到「换一条命令行」。

## 这一层刻意不做的事

- **不做审批**。ACP 的 permission 请求由调用方给的 `permission_handler` 决定；
  本模块默认拒绝。PAP 的审批链在工具层，不在协议层——把审批塞进这里，
  等于让协议客户端替平台做治理决定。
- **不落库、不审计**。它只返回结果，谁调、调几次、花多少由上层记账。
- **不猜 agent 能力**。`initialize` 拿到什么能力就按什么办；对方说支持
  `fs/write_text_file` 才应答文件读写，否则一律回错误让对方自己处理。

## 通信形态

JSON-RPC 2.0，**每行一个 JSON 对象**，走子进程 stdin/stdout。协议版本 1。
一条连接上同时有三类消息：我方请求（带 id）、对方请求（带 id，必须回）、
通知（无 id）。因此必须有一个常驻读循环，把所有响应按 id 分发给等待中的 Future
——「发一个请求就同步读一行」在对方先发 permission 请求时会直接死锁。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
import uuid as uuid_module
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1

# 单行 JSON 的上限。ACP 的 agent_message_chunk 可能很长，但一行几十 MB
# 说明对面在灌二进制——与其把内存吃光，不如报协议错误。
_MAX_LINE_BYTES = 4 * 1024 * 1024


class AcpError(RuntimeError):
    """ACP 调用的基类异常。"""


class AcpUnavailableError(AcpError):
    """命令起不来：没装、路径错、没有执行权限。"""


class AcpProtocolError(AcpError):
    """握手失败、返回不是 JSON-RPC、版本不兼容。"""


class AcpTimeoutError(AcpError):
    """等待响应超时。"""


class AcpPermissionDenied(AcpError):
    """调用方策略拒绝了这次工具调用。"""


# diff 上限。一次重构可能改几千行，全塞进审批单与模型上下文既看不清也贵。
_MAX_DIFF_CHARS = 20000


# 传给 ACP 子进程的环境变量白名单。
#
# **不是所有环境变量都该交给一个外部模型。** 服务进程的 env 里有
# DATABASE_URL、SANDBOX_API_KEY、MCP_TENANT_TOKENS——它们由 systemd 的
# EnvironmentFile 注入。整份继承的话，codex 只要跑一句 `env` 就能读到全部，
# 再把它写进回答里。所以这里只给「跑起来必须的」与「模型凭据」。
_ACP_ENV_ALLOW = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    # Windows 上 python 与 node 都需要这几个才能启动（缺 SYSTEMROOT 直接失败），
    # 它们不含凭据。Linux 上不存在，过滤掉也无害。
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "DEEPSEEK_API_KEY",
    "CODEX_API_KEY",
    "OPENAI_API_KEY",
)


def _service_identity(user: str) -> tuple[int, int, str] | None:
    """取得降权用的 (uid, gid, home)。Windows 上没有这套东西，返回 None。"""
    if not user or os.name != "posix":
        return None
    try:
        import pwd

        entry = pwd.getpwnam(user)
    except (ImportError, KeyError):
        return None
    return entry.pw_uid, entry.pw_gid, entry.pw_dir or "/tmp"


def _git(
    cwd: str,
    *args: str,
    timeout: int = 30,
    run_as: str = "",
) -> subprocess.CompletedProcess[str]:
    """在 cwd 里跑 git，**不许它向上找仓库**。

    没有这道限制时，工作区若落在某个仓库的子目录下（默认配置
    `./data/acp` 就在平台仓库里），`git rev-parse --git-dir` 会一路找到
    外层仓库并返回成功，于是基线提交打在了**平台主仓**上：2026-12-11
    实测在 `/personal-agent-platform` 里多出一个 `acp-baseline` 提交，
    `git add -A` 还把工作区文件 staged 进了主仓。

    `GIT_CEILING_DIRECTORIES` 的语义是「不要越过这些目录往上找」，
    取 cwd 的父目录即可。
    """
    ceiling = str(Path(cwd).resolve().parent)
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": ceiling}
    # 工作区归执行用户之后，root 去读它会被 git 判成 dubious ownership
    # （`fatal: detected dubious ownership in repository`）。两种解法：
    # 豁免检查，或者干脆也以同一个用户跑 git。这里两条都做——豁免保证
    # 只读场景不炸，降权保证新写的 .git 属主与工作区一致。
    options = ["-c", "safe.directory=*"]
    kwargs: dict[str, Any] = {}
    identity = _service_identity(run_as or "")
    if identity is not None and os.name == "posix" and os.geteuid() == 0:
        kwargs.update(user=identity[0], group=identity[1], extra_groups=[])

    return subprocess.run(
        ["git", *options, "-C", cwd, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        **kwargs,
    )


def init_baseline(cwd: str, *, run_as: str = "") -> str:
    """给工作区打一个基线提交，返回 commit sha。

    **为什么必须有它**：编程任务是异步的，审批通过时只能证明「提交了」；
    唯一能证明「真的改了什么」的，是任务前后工作区的差异。没有基线就取不出
    差异，写工具的 verifier 只能报「核不出结论」，审批单会停在 `EXECUTED`
    ——那不是保守，是链路断了。

    git 不可用时**在提交前就失败**：让任务跑到一半再说「验不了」，
    等于让人对着一份没有结论的审批单干等。
    """
    try:
        proc = _git(cwd, "rev-parse", "--git-dir", run_as=run_as)
    except FileNotFoundError as exc:
        raise AcpUnavailableError(
            "需要 git 才能给编程任务建基线（任务结束后要算改动差异）。"
        ) from exc

    if proc.returncode != 0:
        _git(cwd, "init", "-q", run_as=run_as)

    _git(cwd, "config", "user.email", "acp@pap.local", run_as=run_as)
    _git(cwd, "config", "user.name", "pap-acp", run_as=run_as)
    _git(cwd, "add", "-A", run_as=run_as)
    _git(cwd, "commit", "-q", "-m", "acp-baseline", "--allow-empty", run_as=run_as)

    head = _git(cwd, "rev-parse", "HEAD", run_as=run_as)
    sha = (head.stdout or "").strip()
    if not sha:
        raise AcpUnavailableError("基线提交失败，无法记录任务起点。")
    return sha


def collect_patch(
    cwd: str, *, run_as: str = ""
) -> tuple[list[str], str, bool]:
    """取任务造成的改动：(文件列表, diff, 是否被截断)。

    只看 `HEAD` 之后的差异：基线之前的历史不属于这次任务。
    """
    _git(cwd, "add", "-A", run_as=run_as)
    status = _git(cwd, "status", "--porcelain", run_as=run_as)
    changed = [
        line[3:].strip()
        for line in (status.stdout or "").splitlines()
        if line.strip() and not line.startswith("?? .git")
    ]

    diff = _git(cwd, "diff", "--cached", "--no-color", "HEAD", run_as=run_as)
    text = diff.stdout or ""
    truncated = len(text) > _MAX_DIFF_CHARS
    if truncated:
        text = text[:_MAX_DIFF_CHARS] + "\n...（已截断）"

    return changed, text, truncated


@dataclass
class PromptResult:
    """一轮 `session/prompt` 的结果。

    `text` 只拼 agent 的正文分片；工具调用单独列出来，因为「它改了什么」
    与「它说了什么」是两件事，混成一段字符串之后没法做审计。
    """

    stop_reason: str
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    updates: int = 0
    # 工作区改动。这是「任务真的改了什么」的唯一证据。
    baseline: str = ""
    changed_files: list[str] = field(default_factory=list)
    diff: str = ""
    diff_truncated: bool = False


# 权限回调：给工具调用与可选项，返回要选的 optionId；返回 None 表示拒绝。
PermissionHandler = Callable[
    [dict[str, Any], list[dict[str, Any]]], Awaitable[str | None]
]


async def deny_all_permissions(
    tool_call: dict[str, Any], options: list[dict[str, Any]]
) -> str | None:
    """默认策略：一个都不批。想放行必须显式传自己的 handler。"""
    return None


def _deny_outcome() -> dict[str, Any]:
    return {"outcome": {"outcome": "cancelled"}}


def _select_outcome(option_id: str) -> dict[str, Any]:
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


class AcpClient:
    """一条 ACP 连接。用 `async with` 管理生命周期。

    ```python
    async with AcpClient(command=["codex", "acp"], cwd="/work") as client:
        sid = await client.new_session()
        result = await client.prompt(sid, "把 lint 修掉")
    ```
    """

    def __init__(
        self,
        *,
        command: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        permission_handler: PermissionHandler | None = None,
        allow_workspace_writes: bool = True,
        client_name: str = "pap",
        run_as_user: str = "",
    ) -> None:
        if not command:
            raise AcpUnavailableError("ACP 命令为空。")

        self._command = list(command)
        self._cwd = str(Path(cwd).resolve())
        self._env = env
        # 默认拒绝：协议层不替平台做治理决定。
        self._permission_handler = permission_handler or deny_all_permissions
        self._allow_writes = allow_workspace_writes
        self._client_name = client_name
        self._run_as_user = run_as_user

        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._closing = False
        self._stderr_tail: list[str] = []
        # 每轮 prompt 换一个收集器；会话建立阶段为 None。
        self._collector: _UpdateCollector | None = None

    # ------------------------------------------------------------ 生命周期

    def _spawn_environment(self) -> tuple[dict[str, str], Any]:
        """给子进程准备 env 与降权钩子。

        两件事一起做，因为它们回答的是同一个问题：**这个外部进程能看到多少**。

        - env 白名单：连服务进程的数据库连接串都不给它。
        - 降权：配置了 `ACP_RUN_AS_USER` 就以该用户身份起进程，这样它读不到
          `root:600` 的 `.env`——否则模型能把它 cat 出来写进回答。

        降权只在 posix 上做；Windows 没有 setuid，配了也不生效（返回 None）。
        """
        if self._env is not None:
            base = dict(self._env)
        else:
            base = {k: v for k, v in os.environ.items() if k in _ACP_ENV_ALLOW}

        identity = _service_identity(self._run_as_user)
        if identity is None:
            return base, None

        uid, gid, home = identity
        base["HOME"] = home
        base.setdefault("CODEX_HOME", str(Path(home) / ".codex"))
        # **不要把 TMPDIR 指到工作区**：codex 的沙箱会在 TMPDIR 里建
        # `codex-bwrap-synthetic-mount-targets-*/`，落到工作区就等于每次任务
        # 都多出一堆「改动文件」，diff 里全是噪声。让它用系统的 /tmp。

        def _drop() -> None:  # pragma: no cover - 只能在 posix 上跑到
            os.setgid(gid)
            os.setuid(uid)

        return base, _drop

    async def __aenter__(self) -> AcpClient:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._proc is not None:
            return

        env, preexec = self._spawn_environment()

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                env=env,
                limit=_MAX_LINE_BYTES,
                **({"preexec_fn": preexec} if preexec is not None else {}),
            )
        except FileNotFoundError as exc:
            raise AcpUnavailableError(
                f"找不到 ACP 命令：{self._command[0]}。请确认已安装并在 PATH 中。"
            ) from exc
        except OSError as exc:
            raise AcpUnavailableError(f"ACP 命令启动失败：{exc}") from exc

        self._reader = asyncio.create_task(
            self._read_loop(), name="acp-reader"
        )
        self._stderr = asyncio.create_task(
            self._drain_stderr(), name="acp-stderr"
        )

    async def close(self) -> None:
        self._closing = True

        for future in self._pending.values():
            if not future.done():
                future.set_exception(AcpUnavailableError("ACP 连接已关闭。"))
        self._pending.clear()

        proc = self._proc
        if proc is not None and proc.returncode is None:
            # 先礼后兵：关 stdin 让 agent 自己退，等不到就 terminate。
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:  # noqa: BLE001 - 关闭阶段的异常没有处理价值
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()

        for task in (self._reader, self._stderr):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

        self._proc = None

    # ------------------------------------------------------------ RPC 基础

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise AcpUnavailableError("ACP 进程不可用。")

        line = json.dumps(payload, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(line.encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise AcpUnavailableError("ACP 进程已退出。") from exc

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future

        self._write(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )

        try:
            message = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            raise AcpTimeoutError(f"{method} 超时（{timeout:.0f}s）。") from exc
        finally:
            self._pending.pop(request_id, None)

        error = message.get("error")
        if error:
            raise AcpProtocolError(
                f"{method} 返回错误：{error.get('message') or error.get('code')}"
            )

        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return

        while not self._closing:
            try:
                raw = await proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                self._fail_all(AcpProtocolError("ACP 返回单行过长，疑似非 JSON 流。"))
                return
            except asyncio.CancelledError:
                return

            if not raw:
                self._fail_all(AcpUnavailableError("ACP 进程关闭了输出。"))
                return

            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue

            try:
                message = json.loads(line)
            except ValueError:
                # 不当作致命错误：有些 CLI 会把日志打到 stdout。
                logger.warning("ACP 输出非 JSON，已忽略：%s", line[:200])
                continue

            if not isinstance(message, dict):
                continue

            if "method" in message and "id" in message:
                await self._handle_agent_request(message)
            elif "id" in message:
                future = self._pending.get(int(message["id"]))
                if future is not None and not future.done():
                    future.set_result(message)
            elif message.get("method") == "session/update":
                self._on_update(message.get("params") or {})

    def _fail_all(self, exc: AcpError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    async def _handle_agent_request(self, message: dict[str, Any]) -> None:
        """对方（agent）发来的请求：权限、文件读写。必须回，否则它会一直等。"""
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") or {}

        try:
            if method == "session/request_permission":
                result = await self._resolve_permission(params)
            elif method == "fs/read_text_file":
                result = self._read_text_file(params)
            elif method == "fs/write_text_file":
                result = self._write_text_file(params)
            else:
                # 未声明支持的方法：回错误，别静默。静默会让对面以为成功。
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32601,
                            "message": f"不支持的方法：{method}",
                        },
                    }
                )
                return
        except AcpError as exc:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32603, "message": str(exc)},
                }
            )
            return

        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _resolve_permission(
        self, params: dict[str, Any]
    ) -> dict[str, Any]:
        tool_call = params.get("toolCall") or {}
        options = params.get("options") or []

        try:
            chosen = await self._permission_handler(tool_call, options)
        except Exception:  # noqa: BLE001 - 回调炸了按拒绝处理，不能挂住对面
            logger.warning("ACP 权限回调异常，按拒绝处理。", exc_info=True)
            chosen = None

        if not chosen:
            return _deny_outcome()
        return _select_outcome(str(chosen))

    # ------------------------------------------------------------ 文件能力

    def _resolve_path(self, raw_path: str) -> Path:
        """把对方给的路径收进工作区。

        ACP 要求绝对路径，但「绝对」不等于「在允许范围内」：一个指向
        `/etc/shadow` 的绝对路径同样合法。不做这一步，`fs/read_text_file`
        就是一条任意文件读取原语。
        """
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(self._cwd) / path

        resolved = path.resolve()
        root = Path(self._cwd).resolve()

        if resolved != root and root not in resolved.parents:
            raise AcpPermissionDenied(
                f"路径在工作区之外，已拒绝：{resolved}"
            )
        return resolved

    def _read_text_file(self, params: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_path(str(params.get("path") or ""))
        if not path.is_file():
            raise AcpError(f"文件不存在：{path.name}")

        content = path.read_text(encoding="utf-8", errors="replace")
        start = params.get("line")
        limit = params.get("limit")

        if isinstance(start, int) and start > 1:
            lines = content.splitlines(keepends=True)
            content = "".join(lines[start - 1 :])
        if isinstance(limit, int) and limit >= 0:
            content = "".join(content.splitlines(keepends=True)[:limit])

        return {"content": content}

    def _write_text_file(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self._allow_writes:
            raise AcpPermissionDenied("本次运行未开启文件写入。")

        path = self._resolve_path(str(params.get("path") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(params.get("content") or ""), encoding="utf-8")
        return {}

    # ------------------------------------------------------------ 会话流程

    async def initialize(self, *, timeout: float = 30) -> dict[str, Any]:
        """握手。协议版本不一致直接断开，不要带着猜的语义继续跑。"""
        result = await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": self._allow_writes},
                    "terminal": False,
                },
                "clientInfo": {"name": self._client_name, "version": "1"},
            },
            timeout=timeout,
        )

        version = result.get("protocolVersion")
        if version != PROTOCOL_VERSION:
            raise AcpProtocolError(
                f"协议版本不兼容：agent 支持 {version}，PAP 使用 {PROTOCOL_VERSION}。"
            )

        return result

    async def new_session(
        self,
        *,
        cwd: str | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        timeout: float = 30,
    ) -> str:
        result = await self._request(
            "session/new",
            {
                "cwd": str(Path(cwd or self._cwd).resolve()),
                # 必填字段，没有也要显式传空数组：省略会被严格实现判为非法。
                "mcpServers": list(mcp_servers or []),
            },
            timeout=timeout,
        )

        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpProtocolError("session/new 没有返回 sessionId。")

        return session_id

    async def set_mode(self, session_id: str, mode_id: str, *, timeout: float = 20) -> None:
        """切换会话的权限档位。

        **这是安全边界，不是可选偏好。** codex-acp 的 `session/new` 默认给
        `agent`（Auto review，「只拦检测为不安全」），在这个档位下写工作区外
        的文件是被允许的——2026-12-11 实测：会话默认档位下 `echo > /root/x`
        成功落盘。只有 `workspace-write` 才把可写范围收到 cwd。

        设不上就直接抛错，不降级继续：拿不到预期的边界就宁可这次任务不做。
        """
        await self._request(
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
            timeout=timeout,
        )

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        timeout: float = 600,
    ) -> PromptResult:
        """跑一轮提示，收集流式更新直到 `stopReason`。

        超时后发一次 `session/cancel` 再抛错：不发的话对面会继续跑、
        继续改文件，而调用方已经走了。
        """
        collector = _UpdateCollector()
        self._collector = collector

        try:
            result = await self._request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": text}],
                },
                timeout=timeout,
            )
        except AcpTimeoutError:
            self._safe_cancel(session_id)
            raise

        return collector.build(str(result.get("stopReason") or "end_turn"))

    def _safe_cancel(self, session_id: str) -> None:
        try:
            self._notify("session/cancel", {"sessionId": session_id})
        except AcpError:
            logger.debug("发送 session/cancel 失败，进程可能已退出。", exc_info=True)

    async def cancel(self, session_id: str) -> None:
        """取消是**通知**，没有响应；发完就返回，不等对面确认。"""
        self._notify("session/cancel", {"sessionId": session_id})

    # ------------------------------------------------------------ 流式更新

    def _on_update(self, params: dict[str, Any]) -> None:
        update = params.get("update") or {}
        # 会话建立阶段就可能收到更新（可用命令、模式切换），那时还没有
        # 收集器。丢掉是安全的：真正的正文与工具调用都在 prompt 之后。
        if isinstance(update, dict) and self._collector is not None:
            self._collector.consume(update)

    async def _drain_stderr(self) -> None:
        """把 stderr 收进环形缓冲。

        agent 的报错几乎都在 stderr 上：进程直接退出时，没有这段的话
        调用方只能看到「连接关闭了」，完全不知道是模型鉴权失败还是命令写错。
        """
        proc = self._proc
        if proc is None or proc.stderr is None:
            return

        while True:
            try:
                line = await proc.stderr.readline()
            except asyncio.CancelledError:
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if not text:
                continue
            self._stderr_tail.append(text[:500])
            if len(self._stderr_tail) > 20:
                self._stderr_tail.pop(0)

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_tail[-10:])


class _UpdateCollector:
    """把 `session/update` 通知收成一轮结果。"""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._tools: dict[str, dict[str, Any]] = {}
        self._count = 0

    def consume(self, update: dict[str, Any]) -> None:
        self._count += 1
        kind = str(update.get("sessionUpdate") or "")

        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                self._parts.append(str(content.get("text") or ""))
            return

        if kind == "tool_call":
            call_id = str(update.get("toolCallId") or "")
            if not call_id:
                return
            self._tools[call_id] = {
                "tool_call_id": call_id,
                "title": str(update.get("title") or ""),
                "kind": str(update.get("kind") or ""),
                "status": str(update.get("status") or "pending"),
                "content": _plain_content(update.get("content")),
            }
            return

        if kind == "tool_call_update":
            call_id = str(update.get("toolCallId") or "")
            entry = self._tools.setdefault(
                call_id,
                {"tool_call_id": call_id, "title": "", "kind": "", "status": ""},
            )
            if update.get("status"):
                entry["status"] = str(update["status"])
            if update.get("title"):
                entry["title"] = str(update["title"])
            if update.get("content"):
                entry["content"] = _plain_content(update.get("content"))

    def build(self, stop_reason: str) -> PromptResult:
        return PromptResult(
            stop_reason=stop_reason,
            text="".join(self._parts).strip(),
            tool_calls=list(self._tools.values()),
            updates=self._count,
        )


def _plain_content(content: Any) -> str:
    """工具调用的 content 可能是块数组，压成纯文本供展示。"""
    if isinstance(content, str):
        return content[:2000]
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, dict) and item.get("type") == "content":
                inner = item.get("content")
                if isinstance(inner, dict) and inner.get("type") == "text":
                    parts.append(str(inner.get("text") or ""))
        return "\n".join(parts)[:2000]
    return ""


@dataclass
class AcpJob:
    """一次后台编程任务的句柄。

    为什么要有这一层：PAP 的工具超时是 30 秒，而一次改代码动辄十几分钟。
    把 `run_coding_task` 直接包成工具，结果只有一个——每次都超时。
    所以对外必须是「提交拿 id，再查状态」，与 `deploy/codex-gateway` 的
    `/run` + `/jobs/{id}` 同形，将来换实现时调用方不用改。
    """

    job_id: str
    status: str = "queued"  # queued / running / completed / failed / cancelled
    command: list[str] = field(default_factory=list)
    cwd: str = ""
    text: str = ""
    stop_reason: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    created_at: float = 0.0
    finished_at: float | None = None
    # 归属租户。作业表是进程级的，没有这一位就能拿别人的 job_id 查结果。
    tenant_id: str = ""
    # 改动证据：基线提交 + 文件列表 + diff。
    baseline: str = ""
    changed_files: list[str] = field(default_factory=list)
    diff: str = ""
    diff_truncated: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "command": self.command[:1],  # 只回命令名，避免把参数里的路径泄出去
            "cwd": self.cwd,
            "text": self.text,
            "stop_reason": self.stop_reason,
            "tool_calls": self.tool_calls,
            "error": self.error,
            "baseline": self.baseline,
            "changed_files": self.changed_files,
            "diff": self.diff,
            "diff_truncated": self.diff_truncated,
        }


class AcpJobRunner:
    """进程内作业表。**只在一个进程内有效**，多副本部署要换成持久队列。

    刻意不落库：作业是「正在发生的事」，进程重启后它本来就没法续跑
    （子进程已死、工作区状态未知），存下来只会让人误以为还能恢复。
    """

    def __init__(self, *, max_jobs: int = 64, max_concurrent: int = 2) -> None:
        self._jobs: dict[str, AcpJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._max_jobs = max_jobs
        # 限并发而不是限排队：编程任务吃磁盘与 CPU，同时跑三个会把
        # 各自都拖成超时，看起来像「ACP 很慢」。
        self._slots = asyncio.Semaphore(max(1, max_concurrent))

    def _evict(self) -> None:
        if len(self._jobs) <= self._max_jobs:
            return
        finished = sorted(
            (job for job in self._jobs.values() if job.finished_at),
            key=lambda job: job.finished_at or 0,
        )
        for job in finished[: max(1, len(self._jobs) - self._max_jobs)]:
            self._jobs.pop(job.job_id, None)

    async def submit(
        self,
        *,
        command: list[str],
        cwd: str,
        prompt: str,
        tenant_id: str = "",
        permission_handler: PermissionHandler | None = None,
        allow_workspace_writes: bool = True,
        timeout: float = 600,
        collect_patch: bool = True,
        mode: str | None = None,
        run_as_user: str | None = None,
    ) -> AcpJob:
        job = AcpJob(
            job_id=uuid_module.uuid4().hex[:16],
            command=list(command),
            cwd=cwd,
            created_at=time.time(),
            tenant_id=tenant_id,
        )
        # 基线在**提交时**建：handler 是同步返回 job_id 的，作业在后台跑，
        # 事后再建基线会把任务已经做出的改动一起算进基线，差异永远是空的。
        if collect_patch:
            # subprocess 是阻塞调用，别在事件循环里跑：一次 git commit
            # 在慢盘上可能几百毫秒，足以让同时进行的检索请求抖动。
            job.baseline = await asyncio.to_thread(
                init_baseline,
                cwd,
                run_as=run_as_user or "",
            )
        self._jobs[job.job_id] = job
        self._evict()

        async def runner() -> None:
            async with self._slots:
                job.status = "running"
                await self._execute(
                    job,
                    command,
                    cwd,
                    prompt,
                    permission_handler,
                    allow_workspace_writes,
                    timeout,
                    collect_patch,
                    mode,
                    run_as_user,
                )

        # 强引用必须留：asyncio 只持弱引用，任务随时可能被回收，
        # 表现是「提交成功、状态永远 queued」。
        task = asyncio.create_task(runner(), name=f"acp-job-{job.job_id}")
        self._tasks[job.job_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(job.job_id, None))

        return job

    async def _execute(
        self,
        job: AcpJob,
        command: list[str],
        cwd: str,
        prompt: str,
        permission_handler: PermissionHandler | None,
        allow_workspace_writes: bool,
        timeout: float,
        collect_patch_enabled: bool,
        mode: str | None = None,
        run_as_user: str | None = None,
    ) -> None:
        try:
            result = await run_coding_task(
                command=command,
                cwd=cwd,
                prompt=prompt,
                permission_handler=permission_handler,
                allow_workspace_writes=allow_workspace_writes,
                timeout=timeout,
                capture_changes=collect_patch_enabled,
                baseline=job.baseline,
                mode=mode,
                run_as_user=run_as_user,
            )
            job.status = "completed"
            job.text = result.text
            job.stop_reason = result.stop_reason
            job.tool_calls = result.tool_calls
            job.changed_files = result.changed_files
            job.diff = result.diff
            job.diff_truncated = result.diff_truncated
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.error = "任务已取消。"
            raise
        except Exception as exc:  # noqa: BLE001 - 作业失败要落成状态，不是崩进程
            job.status = "failed"
            job.error = str(exc)[:500]
            logger.warning(
                "ACP 作业失败。", exc_info=True, extra={"job_id": job.job_id}
            )
        finally:
            job.finished_at = time.time()

    def get(self, job_id: str) -> AcpJob | None:
        return self._jobs.get(job_id)

    async def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        job = self._jobs.get(job_id)
        if task is None or job is None or task.done():
            return False
        task.cancel()
        return True


def parse_agent_command(raw: str) -> list[str]:
    """把 `codex acp` 这类配置切成 argv。

    不用 `shlex.split(posix=True)`：它会把 Windows 路径里的反斜杠当转义符吃掉
    （`C:\\tools\\codex.exe` 变成 `C:toolscodex.exe`）。`posix=False` 又会在
    参数里留下引号。所以自己按双引号切，其余字符原样保留。
    """
    text = (raw or "").strip()
    if not text:
        return []

    parts: list[str] = []
    buffer: list[str] = []
    in_quote = False

    for char in text:
        if char == '"':
            in_quote = not in_quote
            continue
        if char.isspace() and not in_quote:
            if buffer:
                parts.append("".join(buffer))
                buffer = []
            continue
        buffer.append(char)

    if in_quote:
        raise AcpUnavailableError("ACP 命令的引号没有闭合。")

    if buffer:
        parts.append("".join(buffer))

    return parts


_runner: AcpJobRunner | None = None


def get_job_runner() -> AcpJobRunner:
    """进程内单例。并发上限来自部署配置，第一次取用时读一次。"""
    global _runner
    if _runner is None:
        from app.core.config import settings

        _runner = AcpJobRunner(max_concurrent=settings.acp_max_concurrent_jobs)
    return _runner


async def submit_coding_task(
    *,
    prompt: str,
    cwd: str | None = None,
    workspace: str | None = None,
    tenant_id: str = "",
    permission_handler: PermissionHandler | None = None,
    allow_workspace_writes: bool = True,
    mode: str | None = None,
    run_as_user: str | None = None,
) -> AcpJob:
    """按部署配置提交一次编程任务。

    `cwd` 与 `workspace` 二选一：前者是已有目录，后者在
    `ACP_WORKSPACE_ROOT` 下开一个独立子目录（默认，避免两个任务互相覆盖）。
    """
    from pathlib import Path

    from app.core.config import settings

    if not settings.acp_enabled:
        raise AcpUnavailableError("ACP 未启用（ACP_ENABLED=false）。")

    # 一次解析，后面建目录与跑 git 都用它：两处各自取默认值时，
    # 只要一处写成 None 就会出现「目录归 root、git 以 pap-acp 跑」的错配。
    resolved_user = settings.acp_run_as_user if run_as_user is None else run_as_user

    # 一次解析，后面建目录与跑 git 都用它：两处各自取默认值时，
    # 只要一处写成 None 就会出现「目录归 root、git 以 pap-acp 跑」的错配。
    resolved_user = settings.acp_run_as_user if run_as_user is None else run_as_user

    command = parse_agent_command(settings.acp_agent_command)
    if not command:
        raise AcpUnavailableError("未配置 ACP_AGENT_COMMAND。")

    if cwd is None:
        root = Path(workspace or settings.acp_workspace_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        target = root / f"task-{uuid_module.uuid4().hex[:12]}"
        target.mkdir(parents=True, exist_ok=True)
        # 目录归到执行用户：降权之后，root 建的目录它是写不进去的。
        identity = _service_identity(resolved_user)
        if identity is not None:
            try:
                os.chown(target, identity[0], identity[1])
            except OSError as exc:  # pragma: no cover - 非 root 运行时会到这里
                raise AcpUnavailableError(
                    f"工作区无法交给执行用户 {identity[2]}：{exc}"
                ) from exc
        cwd = str(target)

    return await get_job_runner().submit(
        command=command,
        cwd=cwd,
        prompt=prompt,
        tenant_id=tenant_id,
        permission_handler=permission_handler,
        allow_workspace_writes=allow_workspace_writes,
        timeout=settings.acp_task_timeout_seconds,
        mode=mode,
        run_as_user=resolved_user,
    )


async def run_coding_task(
    *,
    command: list[str],
    cwd: str,
    prompt: str,
    permission_handler: PermissionHandler | None = None,
    allow_workspace_writes: bool = True,
    timeout: float = 600,
    mcp_servers: list[dict[str, Any]] | None = None,
    capture_changes: bool = True,
    baseline: str = "",
    mode: str | None = None,
    run_as_user: str | None = None,
) -> PromptResult:
    """一次完整的出向调用：起进程 → 握手 → 建会话 → 跑一轮 → 收尾 → 算改动。

    每次调用一条新连接、一个新会话：编程任务之间共享会话会让上下文串味，
    而「上一轮改的文件还在」正是最容易被误认为「这一轮改的」的东西。
    """
    from app.core.config import settings

    if capture_changes and not baseline:
        # 单独调用（不经作业表）时也要有基线，否则算不出差异。
        # 必须在起进程之前：起完再建，任务已经改过的文件会被算进基线。
        baseline = await asyncio.to_thread(
            init_baseline, cwd, run_as=run_as_user or settings.acp_run_as_user
        )

    async with AcpClient(
        command=command,
        cwd=cwd,
        permission_handler=permission_handler,
        allow_workspace_writes=allow_workspace_writes,
        run_as_user=(
            settings.acp_run_as_user if run_as_user is None else run_as_user
        ),
    ) as client:
        await client.initialize()
        session_id = await client.new_session(cwd=cwd, mcp_servers=mcp_servers)
        # 必须在 prompt 之前设：默认档位能写工作区外，那是安全漏洞不是偏好。
        await client.set_mode(session_id, mode or settings.acp_session_mode)
        result = await client.prompt(session_id, prompt, timeout=timeout)

    if capture_changes:
        # 基线由调用方在**任务开始前**建好；这里只负责算差异。
        # 在函数内部建基线是错的：那时子进程可能已经开始改文件了。
        changed, diff, truncated = await asyncio.to_thread(
            collect_patch, cwd, run_as=run_as_user or settings.acp_run_as_user
        )
        result.baseline = baseline
        result.changed_files = changed
        result.diff = diff
        result.diff_truncated = truncated

    return result
