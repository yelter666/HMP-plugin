"""桥自持的只读目录列举 —— 手机端挑「新任务工作目录」用。

为什么不由网关转发：桌面版输入框的「+ → 文件夹…」走的是 `complete.path`，
那是**输入框补全**通道，依赖网关进程的终端后端能读到主机文件系统。实测
（2026-12-05）该网关的 `complete.path` 对 `@folder:` 一律回空数组，手机端
拿不到任何目录，功能等于不可用。

桥本身就跑在主机用户态，读目录不需要任何额外权限，于是把这件事放在桥里做：
- 只读：不读文件内容、不创建、不删除、不改名；
- 只列目录：文件不出现，避免把主机文件树摊给手机；
- 限定在用户自己的 home 之内：`path` 必须落在 `~` 下，越界一律拒绝。

手机侧的语义因此与桌面版一致：选一个文件夹 → 作为 `session.create` 的 `cwd`。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# 一个目录最多回多少条。手机上多到翻不完也没意义，且 WS 帧越大越容易踩上限。
MAX_ENTRIES = 200

METHOD = "workspace.list"


class WorkspaceError(Exception):
    """参数或路径不合法；回给手机的是一句人话，不是堆栈。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _home() -> Path:
    return Path.home().resolve()


def _resolve(raw: str | None) -> Path:
    """把手机给的路径解析成绝对路径，并保证在 home 之内。

    空值 = home 本身（首次打开就落在用户目录，和桌面版选择器的起点一致）。
    """
    home = _home()
    text = (raw or "").strip()
    if not text:
        return home
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        raise WorkspaceError("PATH_NOT_ABSOLUTE", "路径必须是绝对路径")
    try:
        target = Path(expanded).resolve(strict=False)
    except OSError:
        raise WorkspaceError("PATH_UNREADABLE", "路径无法解析")
    # 越界检查放在 resolve 之后：符号链接指到 home 之外也要拦住。
    if target != home and home not in target.parents:
        raise WorkspaceError("PATH_OUTSIDE_HOME", "只能浏览当前用户主目录下的文件夹")
    return target


def list_directories(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回 `path` 下的子目录。失败抛 WorkspaceError，由调用方翻成错误帧。"""
    params = params or {}
    target = _resolve(params.get("path"))

    if not target.is_dir():
        raise WorkspaceError("PATH_NOT_DIRECTORY", "这个路径不是文件夹")

    try:
        entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        raise WorkspaceError("PATH_DENIED", "没有权限读取这个文件夹")
    except OSError:
        raise WorkspaceError("PATH_UNREADABLE", "这个文件夹读不出来")

    items: list[dict[str, Any]] = []
    for entry in entries:
        if len(items) >= MAX_ENTRIES:
            break
        name = entry.name
        # 隐藏目录不给：.git / .cache 之类既不是用户想选的工作区，也会把列表刷满。
        if name.startswith("."):
            continue
        try:
            if not entry.is_dir():
                continue
            if entry.is_symlink() and _home() not in entry.resolve(strict=False).parents \
                    and entry.resolve(strict=False) != _home():
                continue
        except OSError:
            continue
        items.append({"name": name, "path": str(entry)})

    home = _home()
    parent = None if target == home else str(target.parent)
    return {
        "path": str(target),
        "parent": parent,
        "home": str(home),
        "entries": items,
        "truncated": len(items) >= MAX_ENTRIES,
    }


def error_frame(msg_id: Any, exc: WorkspaceError) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32602,
            "message": exc.message,
            "data": {"code": exc.code, "method": METHOD, "source": "hermes-companion-bridge"},
        },
    }
