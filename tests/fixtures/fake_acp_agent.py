# tests/fixtures/fake_acp_agent.py
"""一个最小 ACP agent，用于客户端端到端测试。

它不是玩具：行为按 ACP v1 的时序来——先应答 initialize，再建会话，
prompt 期间**先**推 session/update，**再**向客户端发 permission 请求，
等到回应之后才收尾。客户端如果按「发一条读一行」实现，会在这里死锁，
所以这个脚本本身也是那条设计约束的守门人。

用法：
    python fake_acp_agent.py [--deny-write] [--fail-init] [--slow]
"""

from __future__ import annotations

import json
import sys
import time

NEXT_ID = 1000

# 当前会话的权限档位。默认值故意写成真实 codex-acp 的默认档位 `agent`：
# 那个档位能写工作区外，客户端必须显式设成 workspace-write 才收窄。
MODE = {"id": "agent"}


def _send(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _read() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)


def _notify(session_id: str, update: dict) -> None:
    _send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": update},
        }
    )


def _request_client(method: str, params: dict) -> dict:
    """向客户端发请求，等它的响应。响应 id 必须与请求 id 对上。"""
    global NEXT_ID
    NEXT_ID += 1
    request_id = NEXT_ID
    _send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

    while True:
        message = _read()
        if message is None:
            raise SystemExit(0)
        # 客户端可能在期间发通知（session/cancel），忽略即可。
        if message.get("id") == request_id:
            return message


def main() -> None:
    deny_write = "--deny-write" in sys.argv
    fail_init = "--fail-init" in sys.argv
    slow = "--slow" in sys.argv

    session_id = "sess-test-1"

    while True:
        message = _read()
        if message is None:
            return

        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            if fail_init:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"protocolVersion": 99},
                    }
                )
                continue
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"loadSession": False},
                        "agentInfo": {"name": "fake-acp", "version": "0"},
                    },
                }
            )
            continue

        if method == "session/new":
            params = message.get("params") or {}
            if not params.get("cwd"):
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "缺少 cwd"},
                    }
                )
                continue
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"sessionId": session_id},
                }
            )
            continue

        if method == "session/set_mode":
            # 真实的 codex-acp 有这一步，默认档位能写工作区外。
            # 假 agent 必须复现它，否则测试跑的是「客户端从没设过档位」的路径。
            mode = (message.get("params") or {}).get("modeId") or ""
            if mode not in ("workspace-write", "read-only"):
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32602,
                            "message": f"未知档位：{mode}",
                        },
                    }
                )
                continue
            MODE["id"] = mode
            _send({"jsonrpc": "2.0", "id": request_id, "result": {}})
            continue

        if method == "session/prompt":
            text = ""
            for block in message.get("params", {}).get("prompt") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    text += str(block.get("text") or "")

            _notify(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"收到：{text}。"},
                },
            )
            _notify(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "title": "编辑 main.py",
                    "kind": "edit",
                    "status": "pending",
                },
            )

            # 真实行为：workspace-write 档位下，工作区内的编辑由沙箱直接放行，
            # 不会发权限请求；只有越界（写工作区外、开网络）才请求。
            # 假 agent 必须照着做——否则测试里「客户端默认拒绝」会让每一次
            # 合法写入都失败，跑出来的结论与生产正好相反。
            if MODE["id"] == "workspace-write":
                status = "completed"
            else:
                # 关键时序：权限请求要等客户端回应，客户端必须能同时处理
                # 「响应」与「对方请求」，否则这里会卡死。
                decision = _request_client(
                    "session/request_permission",
                    {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "call-1", "title": "编辑 main.py"},
                        "options": [
                            {"optionId": "allow-once", "name": "允许一次", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "拒绝", "kind": "reject_once"},
                        ],
                    },
                )

                outcome = (decision.get("result") or {}).get("outcome") or {}
                status = "completed" if outcome.get("outcome") == "selected" else "failed"
            if deny_write and status == "completed":
                status = "failed"

            _notify(
                session_id,
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call-1",
                    "status": status,
                },
            )

            # 文件能力：写一个文件证明 fs 通道可用（客户端会限制在工作区内）。
            if status == "completed":
                write = _request_client(
                    "fs/write_text_file",
                    {
                        "sessionId": session_id,
                        "path": "out.txt",
                        "content": text,
                    },
                )
                if write.get("error"):
                    _notify(
                        session_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": " [写文件被拒]"},
                        },
                    )

            if slow:
                time.sleep(0.2)

            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"stopReason": "end_turn"},
                }
            )
            continue

        if method == "session/cancel":
            continue

        if request_id is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"未知方法 {method}"},
                }
            )


if __name__ == "__main__":
    main()
