"""`workspace.artifacts` / `workspace.read` 的边界。

这两个方法是手机端**能主动读主机文件**的入口，所以每条约束都得是断言：
白名单（只看报告与代码）、home 边界（符号链接也不放过）、隐藏文件、
体积上限、`since` 过滤。约束写在文档里等于没有。
"""
from __future__ import annotations

import base64
import os
import time

import pytest

from hermes_companion import workspace


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    return tmp_path


def test_lists_only_allowlisted_extensions(home):
    (home / "报告.md").write_text("# hi", encoding="utf-8")
    (home / "calc.py").write_text("print(1)", encoding="utf-8")
    (home / "notes.docx").write_bytes(b"PK\x03\x04")
    (home / "secrets.env").write_text("TOKEN=x", encoding="utf-8")
    (home / "archive.zip").write_bytes(b"PK")

    result = workspace.list_artifacts({"cwd": str(home)})

    names = sorted(item["name"] for item in result["entries"])
    assert names == ["calc.py", "notes.docx", "报告.md"]
    assert result["count"] == 3
    assert "cwd" in result


def test_skips_hidden_files_and_junk_dirs(home):
    (home / ".env").write_text("TOKEN=x", encoding="utf-8")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_rsa.md").write_text("x", encoding="utf-8")
    junk = home / "node_modules"
    junk.mkdir()
    (junk / "index.js").write_text("x", encoding="utf-8")

    result = workspace.list_artifacts({"cwd": str(home)})

    assert result["entries"] == []


def test_newest_first_and_since_filters(home):
    old = home / "old.md"
    old.write_text("old", encoding="utf-8")
    ancient = time.time() - 7 * 86400
    os.utime(old, (ancient, ancient))
    new = home / "new.md"
    new.write_text("new", encoding="utf-8")

    result = workspace.list_artifacts({"cwd": str(home), "since": time.time() - 3600})
    assert [item["name"] for item in result["entries"]] == ["new.md"]

    everything = workspace.list_artifacts({"cwd": str(home)})
    assert [item["name"] for item in everything["entries"]] == ["new.md", "old.md"]


def test_since_accepts_milliseconds(home):
    path = home / "a.md"
    path.write_text("x", encoding="utf-8")
    result = workspace.list_artifacts({"cwd": str(home), "since": (time.time() - 60) * 1000})
    assert [item["name"] for item in result["entries"]] == ["a.md"]


def test_limit_is_capped(home):
    for index in range(8):
        (home / f"r{index}.md").write_text("x", encoding="utf-8")
    result = workspace.list_artifacts({"cwd": str(home), "limit": 3})
    assert len(result["entries"]) == 3
    assert result["truncated"] is True
    assert result["count"] == 8


def test_cwd_outside_home_is_rejected(home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.list_artifacts({"cwd": str(outside)})
    assert excinfo.value.code == "PATH_OUTSIDE_HOME"


def test_cwd_is_required(home):
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.list_artifacts({})
    assert excinfo.value.code == "PATH_REQUIRED"


def test_read_returns_text_for_markdown(home):
    path = home / "报告.md"
    path.write_text("# 标题\n正文", encoding="utf-8")

    result = workspace.read_file({"path": str(path)})

    assert result["encoding"] == "text"
    assert result["text"] == "# 标题\n正文"
    assert result["ext"] == "md"
    assert result["size"] == len("# 标题\n正文".encode())


def test_read_raw_returns_original_bytes_for_large_binary(home):
    """大字版 PDF 这类大文件：HTTP 通道回原始字节，不受 WS base64 单帧限制。"""
    payload = b"%PDF-1.7\n" + b"x" * (9 * 1024 * 1024)  # 9 MiB，超过 WS 8 MiB 帧上限
    target = home / "大字版.pdf"
    target.write_bytes(payload)
    encoding, data, meta = workspace.read_raw({"path": str(target)})
    assert encoding == "base64"
    assert data == payload
    assert meta["ext"] == "pdf"
    assert meta["name"] == "大字版.pdf"
    assert meta["size"] == len(payload)


def test_read_raw_keeps_same_path_guards(home):
    """HTTP 通道必须复用 read_file 的路径校验：越界、隐藏、非白名单都挡住。"""
    (home / ".secret.md").write_text("x", encoding="utf-8")
    (home / "ok.md").write_text("hello", encoding="utf-8")
    (home / "bad.exe").write_bytes(b"MZ")

    # 隐藏文件必须拒
    with pytest.raises(workspace.WorkspaceError) as hidden:
        workspace.read_raw({"path": str(home / ".secret.md")})
    assert hidden.value.code == "PATH_DENIED"
    # 非白名单后缀必须拒
    with pytest.raises(workspace.WorkspaceError) as bad_ext:
        workspace.read_raw({"path": str(home / "bad.exe")})
    assert bad_ext.value.code == "EXT_NOT_ALLOWED"
    # 正常文本文件回 text 编码
    encoding, data, _ = workspace.read_raw({"path": str(home / "ok.md")})
    assert encoding == "text" and data == b"hello"


def test_read_raw_respects_max_bytes(home):
    target = home / "big.pdf"
    target.write_bytes(b"x" * (2 * 1024 * 1024))
    with pytest.raises(workspace.WorkspaceError) as err:
        workspace.read_raw({"path": str(target)}, max_bytes=1024)
    assert err.value.code == "FILE_TOO_LARGE"


def test_read_returns_base64_for_binary(home):
    payload = b"%PDF-1.4 fake"
    path = home / "r.pdf"
    path.write_bytes(payload)

    result = workspace.read_file({"path": str(path)})

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["base64"]) == payload


def test_read_rejects_extension_outside_whitelist(home):
    path = home / "run.sh.bak"
    path.write_text("rm -rf /", encoding="utf-8")
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.read_file({"path": str(path)})
    assert excinfo.value.code == "EXT_NOT_ALLOWED"


def test_read_rejects_hidden_file_even_with_allowed_ext(home):
    path = home / ".env.md"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.read_file({"path": str(path)})
    assert excinfo.value.code == "PATH_DENIED"


def test_read_rejects_oversize_text_file(home, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_TEXT_BYTES", 32)
    path = home / "big.md"
    path.write_text("x" * 64, encoding="utf-8")
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.read_file({"path": str(path)})
    assert excinfo.value.code == "FILE_TOO_LARGE"


def test_read_survives_invalid_utf8(home):
    path = home / "mixed.txt"
    path.write_bytes(b"ok \xff\xfe bad")
    result = workspace.read_file({"path": str(path)})
    assert result["encoding"] == "text"
    assert "ok" in result["text"]


def test_read_rejects_directory(home):
    (home / "folder.md").mkdir()
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.read_file({"path": str(home / "folder.md")})
    assert excinfo.value.code == "PATH_NOT_FILE"


def test_read_rejects_symlink_escaping_home(home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    secret = outside / "id.md"
    secret.write_text("secret", encoding="utf-8")
    link = home / "escape.md"
    try:
        os.symlink(secret, link)
    except OSError:
        pytest.skip("本机不允许建符号链接")

    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.read_file({"path": str(link)})
    assert excinfo.value.code == "PATH_OUTSIDE_HOME"


def test_error_frame_carries_the_method_name():
    frame = workspace.error_frame(7, workspace.WorkspaceError("X", "y"), workspace.READ_METHOD)
    assert frame["id"] == 7
    assert frame["error"]["data"]["method"] == "workspace.read"
    assert frame["error"]["data"]["code"] == "X"


# ---- 精确模式：产物按会话转录里记录的写入路径归属 ----
# 背景：按 cwd + mtime 扫描时，只要两个会话共用同一个目录（尤其 home），
# 就会把彼此的文件算成自己的 —— 手机上一度出现「所有会话的产物堆进同一个会话」。

def test_paths_mode_returns_only_the_given_files(home):
    reports = home / "a-share-reviews"
    reports.mkdir()
    (reports / "2026-12-04.md").write_text("# 复盘", encoding="utf-8")
    (reports / "chart.pdf").write_bytes(b"%PDF-1.4")
    # 同目录下别的会话留下的文件：没有被点名，就不该出现
    (reports / "other-session.md").write_text("x", encoding="utf-8")

    result = workspace.list_artifacts({"paths": [
        str(reports / "2026-12-04.md"),
        str(reports / "chart.pdf"),
    ]})

    assert result["mode"] == "paths"
    assert sorted(item["name"] for item in result["entries"]) == ["2026-12-04.md", "chart.pdf"]
    assert result["count"] == 2


def test_paths_mode_skips_bad_candidates_without_failing(home, tmp_path_factory):
    good = home / "report.md"
    good.write_text("# ok", encoding="utf-8")
    outside = tmp_path_factory.mktemp("outside") / "secret.md"
    outside.write_text("x", encoding="utf-8")
    (home / "folder.md").mkdir()

    result = workspace.list_artifacts({"paths": [
        str(good),
        str(outside),          # 出 home
        "relative/path.md",    # 非绝对
        str(home / "missing.md"),
        str(home / ".hidden.md"),
        str(home / "folder.md"),
        str(home / "archive.zip"),  # 扩展名不在白名单
        "",
    ]})

    assert [item["name"] for item in result["entries"]] == ["report.md"]
    assert result["skipped"] == 7


def test_paths_mode_dedupes_and_honours_limit(home):
    files = []
    for index in range(5):
        path = home / f"f{index}.md"
        path.write_text("x", encoding="utf-8")
        files.append(str(path))

    result = workspace.list_artifacts({"paths": files + files, "limit": 3})
    assert len(result["entries"]) == 3
    assert result["truncated"] is True


def test_paths_mode_empty_list_returns_nothing_not_scan(home):
    (home / "unrelated.md").write_text("x", encoding="utf-8")

    result = workspace.list_artifacts({"paths": []})
    assert result["entries"] == []
    assert result["count"] == 0
