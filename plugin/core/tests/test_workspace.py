"""`workspace.list` 的边界：只列目录、限定 home、越界明确报错。

这个通道是手机端唯一能主动读主机文件系统的入口，所以约束要写成断言，
而不是靠调用方自觉。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_companion import workspace


def test_lists_only_directories_and_skips_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "note.txt").write_text("x")

    result = workspace.list_directories({"path": str(tmp_path)})

    names = [item["name"] for item in result["entries"]]
    assert names == ["alpha", "beta"]
    assert result["parent"] is None          # 就在 home 根部
    assert result["home"] == str(tmp_path)


def test_empty_path_starts_at_home(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "proj").mkdir()

    assert workspace.list_directories({})["path"] == str(tmp_path)
    assert workspace.list_directories({"path": ""})["path"] == str(tmp_path)


def test_nested_directory_reports_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    child = tmp_path / "code"
    child.mkdir()
    (child / "app").mkdir()

    result = workspace.list_directories({"path": str(child)})

    assert result["parent"] == str(tmp_path)
    assert [i["name"] for i in result["entries"]] == ["app"]


def test_outside_home_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    outside = tmp_path.parent / "elsewhere"
    outside.mkdir(exist_ok=True)

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.list_directories({"path": str(outside)})

    assert exc.value.code == "PATH_OUTSIDE_HOME"


def test_relative_path_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.list_directories({"path": "relative/dir"})

    assert exc.value.code == "PATH_NOT_ABSOLUTE"


def test_file_path_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    target = tmp_path / "file.txt"
    target.write_text("x")

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.list_directories({"path": str(target)})

    assert exc.value.code == "PATH_NOT_DIRECTORY"


def test_symlink_escaping_home_is_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    outside = tmp_path.parent / "outside-target"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "escape"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("本平台不支持符号链接")

    names = [i["name"] for i in workspace.list_directories({"path": str(tmp_path)})["entries"]]
    assert "escape" not in names


def test_entry_cap_marks_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    monkeypatch.setattr(workspace, "MAX_ENTRIES", 3)
    for i in range(5):
        (tmp_path / f"d{i}").mkdir()

    result = workspace.list_directories({"path": str(tmp_path)})

    assert len(result["entries"]) == 3
    assert result["truncated"] is True


# ---------------------------------------------------------------- 写入（受控）

def test_mkdir_creates_a_folder_inside_home(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "proj").mkdir()

    result = workspace.create_directory({"path": str(tmp_path / "proj" / "new-space")})

    assert result["ok"] is True
    assert (tmp_path / "proj" / "new-space").is_dir()


def test_mkdir_rejects_hidden_and_existing_and_missing_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "real").mkdir()

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.create_directory({"path": str(tmp_path / ".hidden")})
    assert exc.value.code == "PATH_DENIED"

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.create_directory({"path": str(tmp_path / "proj" / "real")})
    assert exc.value.code == "PATH_EXISTS"

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.create_directory({"path": str(tmp_path / "proj" / "no" / "deep")})
    assert exc.value.code == "PATH_NO_PARENT"


def test_mkdir_rejects_outside_home(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    outside = tmp_path.parent / "outside-home"
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.create_directory({"path": str(outside / "x")})
    assert exc.value.code == "PATH_OUTSIDE_HOME"


def test_put_writes_attachment_and_reports_real_path(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "ws").mkdir()
    payload = base64.b64encode(b"# hello attachment").decode()

    result = workspace.write_file({"path": str(tmp_path / "ws" / "note.md"),
                                   "data_b64": payload})

    assert result["ok"] is True
    assert result["path"] == str(tmp_path / "ws" / "note.md")
    assert (tmp_path / "ws" / "note.md").read_bytes() == b"# hello attachment"


def test_put_avoids_overwriting_same_name(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "shot.png").write_bytes(b"old")

    result = workspace.write_file({"path": str(tmp_path / "ws" / "shot.png"),
                                   "data_b64": base64.b64encode(b"new").decode()})

    assert result["name"] == "shot (2).png"
    assert (tmp_path / "ws" / "shot.png").read_bytes() == b"old"
    assert (tmp_path / "ws" / "shot (2).png").read_bytes() == b"new"


def test_put_enforces_whitelist_size_and_hidden(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    (tmp_path / "ws").mkdir()

    # 扩展名白名单之外
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path / "ws" / "x.exe"),
                              "data_b64": base64.b64encode(b"mz").decode()})
    assert exc.value.code == "EXT_NOT_ALLOWED"

    # 超过 8 MB
    big = base64.b64encode(b"x" * (workspace.MAX_PUT_BYTES + 1)).decode()
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path / "ws" / "big.md"), "data_b64": big})
    assert exc.value.code == "FILE_TOO_LARGE"

    # 隐藏文件
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path / "ws" / ".env"),
                              "data_b64": base64.b64encode(b"secret").decode()})
    assert exc.value.code == "PATH_DENIED"

    # 坏 base64
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path / "ws" / "a.md"), "data_b64": "not@@b64"})
    assert exc.value.code == "DATA_INVALID"


def test_put_rejects_missing_parent_and_outside_home(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(workspace, "_home", lambda: tmp_path)
    good = base64.b64encode(b"data").decode()

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path / "no-such" / "a.md"),
                              "data_b64": good})
    assert exc.value.code == "PATH_NO_PARENT"

    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace.write_file({"path": str(tmp_path.parent / "out" / "a.md"),
                              "data_b64": good})
    assert exc.value.code == "PATH_OUTSIDE_HOME"
