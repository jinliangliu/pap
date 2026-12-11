# deploy/codex-gateway/gateway.py
"""codex 网关：把 `codex exec` 包成 HTTP，供 PAP 以连接器方式接入。

## 为什么需要这一层

PAP 的沙箱跑不了 codex，三条硬约束同时成立（见 docs/SANDBOX.md）：

1. `--network none`：codex 必须访问模型 API；
2. 语言白名单只有 python/javascript，没有 shell；
3. `/work` 与 `/tmp` 挂载 `noexec`，放进去的可执行文件跑不起来。

要让它跑，就得拆掉沙箱存在的全部前提。所以 codex 留在**沙箱之外**，由本服务
在自己的进程里调 CLI；PAP 只看到两个普通的 HTTP 端点。

## 这一层负责什么，不负责什么

负责：进程隔离（每任务一个临时工作区）、并发上限、墙钟超时、输出截断、
产物取证（git patch）、作业状态查询。

不负责：审批、审计、租户隔离、权限。**这些全在 PAP 侧**——网关不是权威，
它只是一个执行器。任何「谁能调、调几次、花多少钱」的判断都不应该落在这里，
否则会造出第二套权限体系。

## 凭据

网关自己持模型凭据（`CODEX_HOME` 里的 auth.json 或 `OPENAI_API_KEY`）。
PAP 只拿一个到网关的 Bearer。这样平台密钥永不进入 PAP 的库、日志与模型上下文，
这正是选「网关」而不选「改沙箱」的核心理由。

## 单进程假设

作业表在内存里。要跑多副本就得把作业表换成共享存储，否则 A 副本提交、B 副本
查询会 404。当前刻意不引 Redis：一个网关够用时不值得多一个依赖。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("codex_gateway")

# ---------------- 配置 ----------------
#
# 全部走环境变量：网关是独立部署单元，不该依赖主服务的 settings 模块
# （那个模块会连带加载数据库、限流、租户等一堆与本服务无关的东西）。

TOKEN = (os.getenv("CODEX_GATEWAY_TOKEN") or "").strip()
WORKSPACE_ROOT = Path(os.getenv("CODEX_GATEWAY_WORKSPACE_ROOT") or tempfile.gettempdir())
CODEX_BIN = os.getenv("CODEX_GATEWAY_CODEX_BIN") or ""
CONCURRENCY = int(os.getenv("CODEX_GATEWAY_CONCURRENCY") or "2")
QUEUE_LIMIT = int(os.getenv("CODEX_GATEWAY_QUEUE_LIMIT") or "8")
JOB_TIMEOUT = int(os.getenv("CODEX_GATEWAY_JOB_TIMEOUT") or "900")
KEEP_WORKSPACE = (os.getenv("CODEX_GATEWAY_KEEP_WORKSPACE") or "false").lower() == "true"
MAX_PROMPT_CHARS = int(os.getenv("CODEX_GATEWAY_MAX_PROMPT_CHARS") or "20000")
MAX_FILES = int(os.getenv("CODEX_GATEWAY_MAX_FILES") or "50")
MAX_FILE_BYTES = int(os.getenv("CODEX_GATEWAY_MAX_FILE_BYTES") or "200000")
MAX_DIFF_CHARS = int(os.getenv("CODEX_GATEWAY_MAX_DIFF_CHARS") or "200000")
JOB_TTL_SECONDS = int(os.getenv("CODEX_GATEWAY_JOB_TTL") or "3600")

# 会话：同一 session_id 的作业串行排队，不同 session_id 之间并行（受 CONCURRENCY 限制）。
#
# 为什么必须有这一层：codex 的会话是**有状态的**——同一会话的第二个 prompt 要接着
# 第一个的上下文与工作区。两个 prompt 并发跑同一个会话，等于两个进程同时改一棵树，
# 结果既不可复现也没法归因。串行是正确性要求，不是性能折中。
SESSION_QUEUE_LIMIT = int(os.getenv("CODEX_GATEWAY_SESSION_QUEUE_LIMIT") or "8")
SESSION_TTL_SECONDS = int(os.getenv("CODEX_GATEWAY_SESSION_TTL") or "3600")

if not TOKEN:
    # 没有令牌就不启动。一个能执行任意命令的端点，绝不能「默认无鉴权」。
    raise SystemExit("CODEX_GATEWAY_TOKEN 未设置，拒绝启动。")

app = FastAPI(title="PAP codex gateway", docs_url=None, redoc_url=None)

_semaphore = asyncio.Semaphore(CONCURRENCY)
_jobs: dict[str, "Job"] = {}
_tasks: dict[str, asyncio.Task] = {}
_sessions: dict[str, "SessionState"] = {}
_queued = 0


@dataclass
class SessionState:
    """一个 codex 会话：一棵持久工作区 + 一个串行锁 + 续接用的 codex 会话号。

    工作区必须跨作业保留：`resume` 续的是**对话**，但模型改过的文件在工作区里，
    换一个目录续接，它看到的就是另一棵空空如也的树。
    """

    key: str
    dir: Path
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    codex_id: str | None = None
    # 已经写过基线提交。第一次作业要把调用方给的代码树提交成基线，
    # 之后每个作业的 patch 只包含它自己改的那部分。
    initialized: bool = False
    pending: int = 0
    last_used: float = field(default_factory=time.time)


@dataclass
class Job:
    job_id: str
    prompt_chars: int
    session_id: str | None = None
    status: str = "queued"
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    summary: str = ""
    stderr_tail: str = ""
    changed_files: list[str] = field(default_factory=list)
    diff: str = ""
    diff_truncated: bool = False
    error: str | None = None
    workspace: str | None = None
    duration_ms: int | None = None

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "session_id": self.session_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "stderr_tail": self.stderr_tail,
            "changed_files": self.changed_files,
            "diff": self.diff,
            "diff_truncated": self.diff_truncated,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
        }


def _authorize(authorization: str | None) -> None:
    # 常量时间比较：令牌比较不能按字节提前返回，否则时间差能泄露前缀。
    import hmac

    expected = f"Bearer {TOKEN}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="凭据无效。")


def _resolve_codex() -> str:
    """找到 codex 可执行文件。Windows 上 npm 装的是 codex.cmd。"""
    if CODEX_BIN:
        return CODEX_BIN
    for name in ("codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("找不到 codex 可执行文件，请设置 CODEX_GATEWAY_CODEX_BIN。")


def _safe_path(name: str) -> str:
    """工作区内的相对路径。绝对路径与 `..` 一律拒绝。

    这里必须挡死：`files` 由调用方给定，若允许 `../../etc/passwd`，
    就等于给了一个写任意文件的原语，网关的隔离形同虚设。
    """
    raw = str(name or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise HTTPException(status_code=400, detail=f"非法文件路径：{name!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise HTTPException(status_code=400, detail=f"非法文件路径：{name!r}")
    if not parts:
        raise HTTPException(status_code=400, detail=f"非法文件路径：{name!r}")
    return "/".join(parts)


def _validate_files(files: dict[str, Any]) -> dict[str, str]:
    """提交时就校验，不要留到作业里。

    留到作业里做，调用方拿到的是 200 + 一个稍后变成 failed 的作业——它能做的
    只有「再查一次」，而真正的错误（路径非法、文件太大）要等到那时才看见。
    参数错误必须在提交时就是 4xx。
    """
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"文件数超过上限 {MAX_FILES}。")

    clean: dict[str, str] = {}
    for name, content in files.items():
        rel = _safe_path(name)
        data = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        if len(data.encode("utf-8")) > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail=f"文件过大：{rel}")
        clean[rel] = data
    return clean


def _write_files(root: Path, files: dict[str, str]) -> list[str]:
    written: list[str] = []
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding="utf-8")
        written.append(rel)
    return written


def _git(root: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _init_baseline(root: Path) -> None:
    """建一个基线提交，这样任务结束后能算出「codex 到底改了什么」。

    patch 是这一层唯一可信的产物：PAP 的写工具要求回读核验，没有可回读的
    差异，审批单会停在 EXECUTED 而没有结论（见 docs/APPROVALS.md）。
    """
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gateway@pap.local")
    _git(root, "config", "user.name", "codex-gateway")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "baseline", "--allow-empty")


def _collect_patch(root: Path) -> tuple[list[str], str, bool]:
    _git(root, "add", "-A")
    status = _git(root, "status", "--porcelain")
    changed = [
        line[3:].strip()
        for line in (status.stdout or "").splitlines()
        if line.strip() and not line.startswith("?? .git")
    ]
    diff = _git(root, "diff", "--cached", "--no-color")
    text = diff.stdout or ""
    truncated = len(text) > MAX_DIFF_CHARS
    if truncated:
        text = text[:MAX_DIFF_CHARS] + "\n...（已截断）"
    return changed, text, truncated


def _tail(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    return "…（前段已截断）\n" + text[-limit:]


def _codex_session_id(stderr: str) -> str | None:
    """从 codex 的启动横幅里取会话号（`session id: <uuid>`）。

    没有它就没法 `exec resume`：续接必须指名道姓，`--last` 在多会话并发时
    会接错人——而这恰好是本网关支持的场景。
    """
    match = re.search(r"^session id:\s*([0-9a-fA-F-]{8,64})\s*$", stderr, re.MULTILINE)
    return match.group(1) if match else None


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", message)


async def _run_codex(
    *,
    job: Job,
    prompt: str,
    files: dict[str, str],
    timeout_seconds: int,
    session: "SessionState | None" = None,
) -> None:
    root = session.dir if session is not None else Path(
        tempfile.mkdtemp(prefix=f"codex-{job.job_id[:8]}-", dir=str(WORKSPACE_ROOT))
    )
    job.workspace = str(root)
    started = time.monotonic()

    try:
        job.status = "running"
        job.started_at = datetime.now(UTC).isoformat()

        if files:
            _write_files(root, files)
        # 用子线程跑同步 git：本函数已经在事件循环里，阻塞调用会卡住其它作业。
        if session is None:
            await asyncio.to_thread(_init_baseline, root)
        elif not session.initialized:
            await asyncio.to_thread(_init_baseline, root)
            session.initialized = True

        # 最后一条消息写到工作区**之外**：写在里面会被 `git add -A` 收进 patch，
        # 于是 `changed_files` 永远多出一个 `.codex-last-message`，而那不是 codex
        # 的产物。这类污染会让「codex 到底改了什么」这个判据失效。
        #
        # `mkstemp` 返回的文件描述符必须立刻关掉：Windows 上句柄打开期间
        # 既不能读也不能删（WinError 32），Linux 上则不会报错——典型的
        # 「只在开发机复现」的差异。
        msg_fd, msg_path = tempfile.mkstemp(
            prefix=f"codex-msg-{job.job_id[:8]}-", suffix=".txt"
        )
        os.close(msg_fd)
        message_file = Path(msg_path)

        command = [
            _resolve_codex(),
            "exec",
            # 只给工作区写权限。codex 自己的沙箱是第二道闸：即使模型决定
            # `rm -rf /`，也出不了这个临时目录。
            "--sandbox",
            "workspace-write",
            "--skip-git-repo-check",
            "--color",
            "never",
            "-C",
            str(root),
            "-o",
            str(message_file),
        ]
        if session is None:
            # 一次性作业：不留会话文件，省得磁盘上堆几千个没人续接的会话。
            command.append("--ephemeral")
            command.append(prompt)
        elif session.codex_id:
            # 续接同一会话：选项必须写在 `resume` 之前（codex 的参数解析顺序）。
            command.extend(["resume", session.codex_id, prompt])
        else:
            command.append(prompt)

        logger.info(
            "codex 作业开始。",
            extra={
                "event": "codex_job_started",
                "job_id": job.job_id,
                "session_id": job.session_id,
                "resumed": bool(session and session.codex_id),
                "prompt_chars": job.prompt_chars,
            },
        )

        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "NO_COLOR": "1", "TERM": "dumb"},
        )

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            job.status = "timeout"
            job.error = f"超过 {timeout_seconds} 秒未完成，已终止。"
            return

        job.exit_code = proc.returncode
        stdout = (stdout_b or b"").decode("utf-8", errors="replace")
        stderr = (stderr_b or b"").decode("utf-8", errors="replace")
        job.stderr_tail = _tail(stderr)

        if session is not None and session.codex_id is None:
            # 首次作业记下会话号，后续 prompt 才能续接上下文。
            session.codex_id = _codex_session_id(stderr)

        # 优先用 -o 写的「最后一条消息」：stdout 里混着进度与工具调用，
        # 直接当结论喂给模型会让它把日志当答案。
        summary = ""
        try:
            if message_file.exists():
                summary = message_file.read_text(encoding="utf-8", errors="replace").strip()
        finally:
            # 无论读没读到都删：它是每次作业一个的一次性文件，留着就是垃圾。
            message_file.unlink(missing_ok=True)
        if not summary:
            summary = _tail(stdout, 6000)
        job.summary = summary[:20000]

        changed, diff, truncated = await asyncio.to_thread(_collect_patch, root)
        job.changed_files = changed
        job.diff = diff
        job.diff_truncated = truncated

        if session is not None:
            # 把这次的结果提交成新基线：下一个作业的 patch 只包含它自己改的，
            # 否则第二次调用会把第一次的改动再报一遍，调用方无法判断哪次改了啥。
            await asyncio.to_thread(_commit, root, f"after {job.job_id[:8]}")

        job.status = "succeeded" if proc.returncode == 0 else "failed"
        if proc.returncode != 0:
            job.error = f"codex 退出码 {proc.returncode}。"
    except HTTPException as exc:
        job.status = "failed"
        job.error = str(exc.detail)
    except Exception as exc:  # noqa: BLE001 - 作业失败必须落到状态里，不能静默
        job.status = "failed"
        job.error = f"{type(exc).__name__}: {exc}"
        logger.exception("codex 作业异常。", extra={"event": "codex_job_error", "job_id": job.job_id})
    finally:
        job.finished_at = datetime.now(UTC).isoformat()
        job.duration_ms = int((time.monotonic() - started) * 1000)
        if session is None and not KEEP_WORKSPACE:
            # 产物已经提取成 patch 进了内存，工作区没有保留价值；
            # 留着只会让磁盘被一堆一次性的代码树占满。
            shutil.rmtree(root, ignore_errors=True)
            job.workspace = None
        if session is not None:
            session.last_used = time.time()
        logger.info(
            "codex 作业结束。",
            extra={
                "event": "codex_job_finished",
                "job_id": job.job_id,
                "session_id": job.session_id,
                "status": job.status,
                "duration_ms": job.duration_ms,
                "changed_files": len(job.changed_files),
            },
        )


def _session_for(session_id: str) -> SessionState:
    """取或建一个会话。

    目录名用哈希而不是原值：session_id 来自调用方，直接拼进路径就等于给了
    一个路径穿越原语（与 `_safe_path` 要防的是同一件事，只是入口不同）。
    """
    key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    state = _sessions.get(key)
    if state is None:
        directory = WORKSPACE_ROOT / "sessions" / key
        directory.mkdir(parents=True, exist_ok=True)
        state = SessionState(key=key, dir=directory)
        _sessions[key] = state
    state.last_used = time.time()
    return state


def _spawn(
    job: Job,
    prompt: str,
    files: dict[str, str],
    timeout_seconds: int,
    session: "SessionState | None" = None,
) -> None:
    global _queued

    async def runner() -> None:
        global _queued
        if session is not None:
            # 先拿会话锁，再抢全局并发额度。
            #
            # 顺序不能反：先抢全局额度会让「同一会话的第 2 个作业」占着并发槽
            # 干等第 1 个跑完，而槽位是全平台共享的——两个会话就能把并发吃满，
            # 第三个会话永远排在门外。先锁会话就没有这个问题：等锁不占额度。
            async with session.lock:
                async with _semaphore:
                    _queued = max(0, _queued - 1)
                    await _run_codex(
                        job=job,
                        prompt=prompt,
                        files=files,
                        timeout_seconds=timeout_seconds,
                        session=session,
                    )
        else:
            async with _semaphore:
                _queued = max(0, _queued - 1)
                await _run_codex(
                    job=job, prompt=prompt, files=files, timeout_seconds=timeout_seconds
                )
        if session is not None:
            session.pending = max(0, session.pending - 1)

    _tasks[job.job_id] = asyncio.create_task(runner(), name=f"codex-{job.job_id[:8]}")


def _sweep() -> None:
    """清掉过期作业与会话。内存表不清理，进程跑一周就是内存泄漏。"""
    cutoff = time.time() - JOB_TTL_SECONDS
    for job_id, job in list(_jobs.items()):
        try:
            finished = datetime.fromisoformat(job.finished_at).timestamp() if job.finished_at else None
        except ValueError:
            finished = None
        if finished is not None and finished < cutoff:
            _jobs.pop(job_id, None)
            _tasks.pop(job_id, None)

    idle_cutoff = time.time() - SESSION_TTL_SECONDS
    for key, state in list(_sessions.items()):
        # 只在没有在跑的作业时回收：锁被持有说明还有作业在里面，
        # 这时候删目录会把正在干活的树从脚下抽走。
        if state.last_used < idle_cutoff and state.pending == 0 and not state.lock.locked():
            _sessions.pop(key, None)
            shutil.rmtree(state.dir, ignore_errors=True)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    """存活探针。不校验令牌：编排系统没有凭据，但它只需要知道进程活着。"""
    return {
        "status": "ok",
        "cli": os.path.basename(_resolve_codex()),
        "jobs": len(_jobs),
        "sessions": len(_sessions),
        "concurrency": CONCURRENCY,
    }


@app.post("/run")
async def run(
    payload: dict[str, Any],
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _authorize(authorization)
    _sweep()

    global _queued
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt 不能为空。")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400, detail=f"prompt 超过 {MAX_PROMPT_CHARS} 字符。")

    # `files` 允许三种形状：映射、JSON 字符串、或 null。
    #
    # 必须有字符串这一种：PAP 的自定义工具参数只支持
    # string/integer/number/boolean（app/schemas/custom_tool.py:15），
    # 表达不了嵌套对象。所以 PAP 侧只能把文件树序列化成 JSON 字符串传过来，
    # 网关这边负责解析——接口形状要迁就调用方的真实能力，不是反过来。
    files_raw = payload.get("files") or payload.get("files_json") or {}
    if isinstance(files_raw, str):
        try:
            files_raw = json.loads(files_raw) if files_raw.strip() else {}
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"files 不是合法 JSON：{exc.msg}") from None
    if not isinstance(files_raw, dict):
        raise HTTPException(status_code=400, detail="files 必须是 {相对路径: 内容} 的映射。")
    clean_files = _validate_files({str(k): v for k, v in files_raw.items()})

    timeout_seconds = int(payload.get("timeout_seconds") or JOB_TIMEOUT)
    timeout_seconds = max(30, min(timeout_seconds, JOB_TIMEOUT))
    wait_seconds = float(payload.get("wait_seconds") or 0)
    wait_seconds = max(0.0, min(wait_seconds, 110.0))

    if len(_tasks) - sum(1 for t in _tasks.values() if t.done()) > QUEUE_LIMIT:
        # 明确拒绝而不是无限排队：排到几十分钟后才执行，调用方早就超时了，
        # 那笔钱也白花。
        raise HTTPException(status_code=429, detail="网关繁忙，请稍后重试。")

    # 会话：同一 session_id 串行排队，不同 session_id 并行。
    #
    # 传了 session_id 就要求它是稳定的标识（PAP 侧一般用 conversation_id）：
    # 同一个会话的后续 prompt 会接着前一次的上下文与文件树继续。
    session_id_raw = payload.get("session_id")
    session_id = str(session_id_raw).strip() if session_id_raw else None
    if session_id is not None and (not session_id or len(session_id) > 128):
        raise HTTPException(status_code=400, detail="session_id 必须是 1–128 字符。")

    session: SessionState | None = None
    if session_id:
        session = _session_for(session_id)
        if session.pending >= SESSION_QUEUE_LIMIT:
            # 单会话排队上限：同一会话堆几十个 prompt，说明调用方在批量灌任务，
            # 那应该开多个会话（它们是并行的），而不是排一条长龙。
            raise HTTPException(
                status_code=429,
                detail=f"会话排队已满（{SESSION_QUEUE_LIMIT} 个待执行），请稍后重试或换一个 session_id。",
            )
        session.pending += 1

    job = Job(job_id=uuid.uuid4().hex, prompt_chars=len(prompt), session_id=session_id)
    _jobs[job.job_id] = job
    _queued += 1
    _spawn(job, prompt, clean_files, timeout_seconds, session=session)

    if wait_seconds > 0:
        deadline = time.monotonic() + wait_seconds
        while job.status in ("queued", "running") and time.monotonic() < deadline:
            await asyncio.sleep(0.5)

    body = job.public()
    status_code = 200
    if len(body["diff"]) > MAX_DIFF_CHARS // 2:
        # 同步响应不要把整份 patch 塞回来：PAP 的工具结果会进模型上下文，
        # 几十万字符的 diff 会直接把窗口打满。
        body["diff"] = ""
        body["diff_truncated"] = True
    return JSONResponse(content=body, status_code=status_code)


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)
    _sweep()

    job = _jobs.get(job_id)
    if job is None:
        # 404 与「已过期清理」对调用方是同一件事：查不到了。
        raise HTTPException(status_code=404, detail="作业不存在或已过期。")
    return job.public()


@app.post("/jobs/{job_id}/cancel")
async def cancel(job_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)

    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="作业不存在或已过期。")
    if job.status not in ("queued", "running"):
        return {"job_id": job_id, "status": job.status, "cancelled": False}

    task = _tasks.get(job_id)
    if task is not None:
        task.cancel()
    job.status = "cancelled"
    job.finished_at = datetime.now(UTC).isoformat()
    return {"job_id": job_id, "status": "cancelled", "cancelled": True}


@app.post("/debug/echo")
async def debug_echo(payload: dict[str, Any], authorization: str | None = Header(default=None)):
    """把请求原样回显。只用于验证 PAP 侧连接器与参数映射是否配对，
    不做任何执行——排查「参数到底发成了什么形状」时，这个端点比翻日志快。"""
    _authorize(authorization)
    return {"received": payload, "auth_seen": bool(authorization)}


def main() -> None:
    import uvicorn

    logging.basicConfig(
        level=os.getenv("CODEX_GATEWAY_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    host = os.getenv("CODEX_GATEWAY_HOST", "127.0.0.1")
    port = int(os.getenv("CODEX_GATEWAY_PORT") or "8899")
    logger.info(
        "codex 网关启动。",
        extra={"event": "gateway_started", "host": host, "port": port, "concurrency": CONCURRENCY},
    )
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
