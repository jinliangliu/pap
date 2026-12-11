# tests/unit/test_log_extra_keys.py
"""`extra=` 里不能用 LogRecord 的保留属性名。

为什么值得单独一条测试：这个错的后果远大于「日志没打出来」。
`logging.Logger.makeRecord` 见到 `extra` 与保留属性同名会直接抛

    KeyError: Attempt to overwrite 'created' in LogRecord

而它往往发生在业务事务内部。线上实测：`schedule_service` 用了
`extra={"created": ...}`，于是每次定时触发都在 `session.begin()` 里抛，
整个事务回滚——任务没入库、`next_fire_at` 没推进，外层只留一句
「定时触发失败」。调度器**从此再也不会触发任何任务**，而日志里没有原因。

同类坑在 `snapshot_service` 用 `name` 也有一份。
"""

from __future__ import annotations

import ast
import io
import pathlib

import pytest

# CPython logging.LogRecord 的实例属性。写进 extra 会被 makeRecord 拒绝。
RESERVED = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
    "message",
    "asctime",
}

_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


def _iter_extra_keys(path: pathlib.Path):
    tree = ast.parse(io.open(path, encoding="utf-8").read(), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr in _LOG_METHODS):
            continue
        for kw in node.keywords:
            if kw.arg != "extra" or not isinstance(kw.value, ast.Dict):
                continue
            for key in kw.value.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    yield node.lineno, key.value


@pytest.mark.parametrize(
    "path",
    sorted(pathlib.Path("app").rglob("*.py")),
    ids=lambda p: str(p).replace("\\", "/"),
)
def test_no_reserved_logrecord_keys_in_extra(path: pathlib.Path):
    """任何 `logger.*(..., extra={...})` 都不许用保留属性名。"""
    bad = [(lineno, key) for lineno, key in _iter_extra_keys(path) if key in RESERVED]
    assert not bad, (
        f"{path} 在 extra 里用了 LogRecord 保留属性名 {bad}；"
        "改名（例如 created -> is_new、name -> dir_name），否则 logging 会抛 KeyError。"
    )
