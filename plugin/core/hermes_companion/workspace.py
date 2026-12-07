"""桥自持的只读文件面 —— 手机端挑工作目录、看这一回合产出的文件。

为什么不由网关转发：桌面版输入框的「+ → 文件夹…」走的是 `complete.path`，
那是**输入框补全**通道，依赖网关进程的终端后端能读到主机文件系统。实测
（2026-12-05）该网关的 `complete.path` 对 `@folder:` 一律回空数组，手机端
拿不到任何目录，功能等于不可用。

桥本身就跑在主机用户态，读目录不需要任何额外权限，于是把这件事放在桥里做：
- 只读：不创建、不删除、不改名；
- `workspace.list` 只列目录，文件不出现在里面，避免把主机文件树摊给手机；
- `workspace.artifacts` / `workspace.read` 只碰**扩展名白名单**里的文件，
  且限定在用户自己的 home 之内、隐藏文件一律跳过；
- 路径一律在 `resolve()` 之后判越界：符号链接指到 home 外也要拦住。

手机侧的语义因此与桌面版一致：选一个文件夹 → 作为 `session.create` 的 `cwd`；
看产物 → 从会话的 `cwd` 里按修改时间取最近写出的那几个文件。
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

# 一个目录最多回多少条。手机上多到翻不完也没意义，且 WS 帧越大越容易踩上限。
MAX_ENTRIES = 200

METHOD = "workspace.list"
ARTIFACTS_METHOD = "workspace.artifacts"
READ_METHOD = "workspace.read"

# 产物扫描只看这些后缀：报告、代码、网页、办公文档、图片。
# 刻意**不含** `.env` / 无后缀的私钥 / 凭据文件——「能看报告」不等于「能翻密钥」。
TEXT_EXTS: frozenset[str] = frozenset({
    "md", "markdown", "txt", "csv", "tsv", "json", "jsonl", "yaml", "yml", "toml",
    "py", "js", "mjs", "ts", "tsx", "jsx", "html", "htm", "css", "xml", "svg",
    "sh", "bash", "zsh", "rb", "go", "rs", "java", "kt", "c", "h", "cpp", "hpp",
    "cs", "php", "sql", "ini", "cfg", "conf", "log", "m", "r", "swift",
})
BINARY_EXTS: frozenset[str] = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "rtf", "pages", "numbers", "key",
    "png", "jpg", "jpeg", "gif", "webp", "heic", "bmp", "tiff",
})
ARTIFACT_EXTS: frozenset[str] = TEXT_EXTS | BINARY_EXTS

# 扫描时跳过的目录：版本库/依赖/构建产物，进去了只会把列表刷满。
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "build", "dist", ".next", "target", ".cache", ".idea", ".vscode",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "DerivedData",
})

# 扫描深度与规模上限：会话工作区可能是整个 home，不能无界遍历。
MAX_DEPTH = 3
MAX_SCANNED = 4000
MAX_ARTIFACTS = 60
# 精确模式下最多核对多少个候选路径：转录里的写文件调用可能很多，别让帧无限大。
MAX_PATH_CANDIDATES = 200

# 单个文件读取上限。手机端是「看一眼」，不是下载——超过就走系统分享，别再往 WS 里塞。
MAX_TEXT_BYTES = 1_500_000
MAX_BINARY_BYTES = 8 * 1024 * 1024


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


def error_frame(msg_id: Any, exc: WorkspaceError, method: str = METHOD) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32602,
            "message": exc.message,
            "data": {"code": exc.code, "method": method, "source": "hermes-companion-bridge"},
        },
    }


# ---------------------------------------------------------------- 产物（只读）

def _ext_of(path: Path) -> str:
    return path.suffix.lower().lstrip(".")


def _file_row(path: Path) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "path": str(path),
        "name": path.name,
        "ext": _ext_of(path),
        "size": int(stat.st_size),
        "mtime": float(stat.st_mtime),
    }


def _resolve_cwd(raw: Any) -> Path:
    """产物扫描的起点必须是绝对路径且落在 home 内。"""
    text = str(raw or "").strip()
    if not text:
        raise WorkspaceError("PATH_REQUIRED", "缺少工作目录")
    return _resolve(text)


def list_artifacts(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """列出产物（按 mtime 倒序）。两种模式：

    - `paths: [...]`：**精确模式**（手机端首选）。只核对会话转录里记录的写入路径，
      不遍历目录、因此不会把同一目录下别的会话的文件算进来，也不花那次全盘 stat。
    - `cwd` + 可选 `since`：**扫描模式**（老客户端 / 无转录可用时）。`since`（Unix 秒）
      只保留更晚写出的文件，避免把工作区里积年的老文件当成「这次的产物」。
    """
    params = params or {}
    limit = params.get("limit")
    cap = MAX_ARTIFACTS
    if isinstance(limit, int) and limit > 0:
        cap = min(limit, MAX_ARTIFACTS)

    wanted = params.get("paths")
    if isinstance(wanted, list):
        return _artifacts_from_paths(wanted, cap)

    root = _resolve_cwd(params.get("cwd"))
    if not root.is_dir():
        raise WorkspaceError("PATH_NOT_DIRECTORY", "工作目录不存在或是文件")

    since: float | None = None
    raw_since = params.get("since")
    if isinstance(raw_since, (int, float)) and raw_since > 0:
        # 有些实现给毫秒；> 1e12 视为毫秒。
        since = float(raw_since) / 1000 if float(raw_since) > 1e12 else float(raw_since)

    found: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    try:
        for base, dirs, files in os.walk(root, followlinks=False):
            depth = len(Path(base).relative_to(root).parts)
            if depth >= MAX_DEPTH:
                dirs[:] = []
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            for name in files:
                scanned += 1
                if scanned > MAX_SCANNED:
                    truncated = True
                    break
                if name.startswith("."):
                    continue
                path = Path(base) / name
                if _ext_of(path) not in ARTIFACT_EXTS:
                    continue
                row = _file_row(path)
                if row is None:
                    continue
                if since is not None and row["mtime"] < since:
                    continue
                found.append(row)
            if truncated:
                break
    except PermissionError:
        raise WorkspaceError("PATH_DENIED", "没有权限读取这个工作目录")
    except OSError:
        raise WorkspaceError("PATH_UNREADABLE", "这个工作目录读不出来")

    found.sort(key=lambda item: item["mtime"], reverse=True)
    entries = found[:cap]
    return {
        "cwd": str(root),
        "entries": entries,
        "count": len(found),
        "truncated": truncated or len(found) > len(entries),
    }


def _artifacts_from_paths(paths: list[Any], cap: int) -> dict[str, Any]:
    """只核对客户端给出的候选路径（来自会话转录里的写文件调用），不扫目录。

    为什么需要这条路径：按 `cwd` + mtime 猜产物，只要两个会话共用同一个目录
    （尤其是 home），就会把彼此的文件算成自己的——这就是「产物互相污染」。
    转录里既然记了真实写入路径，就按它来：既准确，也不用把 home 走一遍
    （最多 4000 次 stat，手机端每次开会话都要等）。

    非法候选一律**跳过**而不是整单失败：候选是从工具参数与输出里刮出来的，
    混进一两个不可读路径很正常，不该让整个产物列表消失。
    """
    rows: list[dict[str, Any]] = []
    seen: set[Path] = set()
    skipped = 0
    for raw in paths[:MAX_PATH_CANDIDATES]:
        text = raw.strip() if isinstance(raw, str) else ""
        if not text:
            skipped += 1
            continue
        try:
            target = _resolve(text)
        except WorkspaceError:
            skipped += 1
            continue
        if target in seen:
            continue
        seen.add(target)
        if target.name.startswith(".") or _ext_of(target) not in ARTIFACT_EXTS:
            skipped += 1
            continue
        row = _file_row(target) if target.is_file() else None
        if row is None:
            skipped += 1
            continue
        rows.append(row)
    rows.sort(key=lambda item: item["mtime"], reverse=True)
    entries = rows[:cap]
    return {
        "cwd": "",
        "entries": entries,
        "count": len(rows),
        "truncated": len(rows) > len(entries),
        "skipped": skipped,
        "mode": "paths",
    }


def read_file(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """读一个产物文件。

    文本格式回 `text`（UTF-8，坏字节替换成 `�` 而不是报错——半截报告也要能看到），
    二进制回 `base64`。白名单之外、隐藏文件、超过体积上限一律拒绝。
    """
    params = params or {}
    raw = str(params.get("path") or "").strip()
    if not raw:
        raise WorkspaceError("PATH_REQUIRED", "缺少文件路径")
    target = _resolve(raw)

    if target.name.startswith("."):
        raise WorkspaceError("PATH_DENIED", "不读隐藏文件")
    ext = _ext_of(target)
    if ext not in ARTIFACT_EXTS:
        raise WorkspaceError("EXT_NOT_ALLOWED", f"不支持直接打开 .{ext or '未知'} 文件")
    if not target.is_file():
        raise WorkspaceError("PATH_NOT_FILE", "这个路径不是文件")

    try:
        size = target.stat().st_size
    except OSError:
        raise WorkspaceError("PATH_UNREADABLE", "文件信息读不出来")

    is_text = ext in TEXT_EXTS
    limit = MAX_TEXT_BYTES if is_text else MAX_BINARY_BYTES
    if size > limit:
        raise WorkspaceError(
            "FILE_TOO_LARGE",
            f"文件 {size / 1048576:.1f} MB，超过手机端直接打开的 {limit / 1048576:.1f} MB 上限",
        )

    try:
        payload = target.read_bytes()
    except PermissionError:
        raise WorkspaceError("PATH_DENIED", "没有权限读取这个文件")
    except OSError:
        raise WorkspaceError("PATH_UNREADABLE", "这个文件读不出来")

    row = _file_row(target) or {}
    base = {
        "path": str(target),
        "name": target.name,
        "ext": ext,
        "size": int(row.get("size", size)),
        "mtime": row.get("mtime"),
    }
    if is_text:
        base.update(encoding="text", text=payload.decode("utf-8", errors="replace"))
    else:
        base.update(encoding="base64", base64=base64.b64encode(payload).decode("ascii"))
    return base
