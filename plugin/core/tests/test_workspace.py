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
