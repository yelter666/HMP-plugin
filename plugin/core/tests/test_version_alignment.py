"""三处版本号必须一致：``__init__.py`` / ``plugin.yaml`` / ``dashboard/manifest.json``。

这条测试来自一次真实事故：仓库里三处都改了 0.2.0，但用户重装后 UI 仍显示
0.1.9——先查了一轮「是不是还有第二份副本」，最后才发现桥进程常驻内存、
读到的是旧模块。同类的第二个事故更隐蔽：bump 时只改了 ``__init__.py``，
``plugin.yaml`` 与 ``manifest.json`` 落在后面，CLI 注册表和面板各显示一个版本。

两处版本号分布在三个文件里，靠人记是记不住的，所以让测试来盯：
**只要版本号对不上，整条流水线立刻红**，比让人在面板上肉眼比对可靠。

顺带守两件事：
* ``docs/distribution.md`` 的兼容矩阵必须有一条当前版本的行（新增版本却忘了
  写「契约变更」，下游 App 就不知道该不该抬最低版本）；
* 版本号必须是三段数字，避免 ``v0.2.2`` / ``0.2.2-beta`` 这类混写同时出现在
  三个文件里（解析方各自按不同规则处理，最难查）。
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
REPO = PLUGIN.parent
INIT = PLUGIN / "core" / "hermes_companion" / "__init__.py"
MANIFEST_YAML = PLUGIN / "plugin.yaml"
DASHBOARD_MANIFEST = PLUGIN / "dashboard" / "manifest.json"
DISTRIBUTION = REPO / "docs" / "distribution.md"

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _init_version() -> str:
    match = re.search(r'^__version__ = "([^"]+)"', INIT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, "__init__.py 里找不到 __version__"
    return match.group(1)


def _yaml_version() -> str:
    match = re.search(r"^version:\s*[\"']?([^\"'\s]+)", MANIFEST_YAML.read_text(encoding="utf-8"),
                      re.MULTILINE)
    assert match, "plugin.yaml 里找不到 version"
    return match.group(1)


def _manifest_version() -> str:
    data = json.loads(DASHBOARD_MANIFEST.read_text(encoding="utf-8"))
    assert "version" in data, "dashboard/manifest.json 里找不到 version"
    return str(data["version"])


class VersionAlignmentTest(unittest.TestCase):
    def test_all_three_files_agree(self):
        versions = {
            "__init__.py": _init_version(),
            "plugin.yaml": _yaml_version(),
            "dashboard/manifest.json": _manifest_version(),
        }
        distinct = set(versions.values())
        self.assertEqual(len(distinct), 1,
                         f"版本号不一致，改一处等于没改：{versions}")

    def test_version_is_three_numbers(self):
        self.assertTrue(SEMVER.match(_init_version()),
                        f"版本号必须是 X.Y.Z：{_init_version()!r}")

    def test_compat_matrix_has_a_row_for_this_version(self):
        text = DISTRIBUTION.read_text(encoding="utf-8")
        version = _init_version()
        rows = [line for line in text.splitlines() if line.startswith("|") and version in line]
        self.assertTrue(rows,
                        f"docs/distribution.md 的兼容矩阵缺少 {version} 行："
                        f"新增版本要写清契约变更与最低 App 版本")


if __name__ == "__main__":
    unittest.main()
