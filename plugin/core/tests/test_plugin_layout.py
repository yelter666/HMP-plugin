"""插件包布局守卫：一次 Hermes 升级就让「面板能开、点出码没反应」。

事故（2026-12-13）：新版 `hermes_cli/plugins_loader.py::_load_directory_module`
要求 `plugin.yaml` 同级有 `__init__.py`，缺失时抛

    FileNotFoundError: No __init__.py in ~/.hermes/plugins/hermes-mobile-partner

插件整体被判加载失败（启动日志 `60 found, 57 enabled`），`/api/plugins/
hermes-mobile-partner/*` 因此不再挂载；面板照常渲染，但每个请求都到不了后端，
表现是「生成配对码」点了没有任何反应。三个文件都没动过，坏的是宿主契约。

这条测试把「能被宿主加载」的四个硬条件钉在仓库里，升级再撞同样的墙时先红：

1. `plugin/__init__.py` 存在且暴露可调用的 `register`（新版加载器只认这个）；
2. `plugin/plugin.yaml` 存在且 `name` 与面板清单一致；
3. `dashboard/manifest.json` 声明的 `api` 文件真实存在（挂面板后端的前提）；
4. `core/hermes_companion` 随包发布（安装后不缺核心）；
5. `__init__.py` 顶层不 import 重依赖——它跑在网关启动的导入路径上，
   有 10s 加载上限，顶层拖依赖等于把插件加载拖进超时。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
INIT = PLUGIN / "__init__.py"
MANIFEST_YAML = PLUGIN / "plugin.yaml"
DASHBOARD_MANIFEST = PLUGIN / "dashboard" / "manifest.json"
CORE_PKG = PLUGIN / "core" / "hermes_companion"

#: 只允许这些标准库在顶层出现；其余（fastapi / hermes_cli / core）必须在函数里 import。
_TOP_LEVEL_OK = {"__future__", "typing", "os", "sys", "logging", "pathlib"}


def _load_init_module():
    spec = importlib.util.spec_from_file_location(
        "hm_companion_plugin_init", INIT, submodule_search_locations=[str(PLUGIN)])
    assert spec and spec.loader, f"无法为 {INIT} 建立 module spec"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PluginLayoutTest(unittest.TestCase):
    def test_package_has_a_register_entrypoint(self):
        self.assertTrue(INIT.is_file(),
                        "缺少 plugin/__init__.py：新版 Hermes 会判插件加载失败，"
                        "面板出码随之失效")
        module = _load_init_module()
        register = getattr(module, "register", None)
        self.assertTrue(callable(register), "plugin/__init__.py 必须暴露可调用的 register(ctx)")
        # 空实现也要能安全调用：宿主会在加载期直接调一次。
        self.assertIsNone(register(None))

    def test_init_has_no_heavy_top_level_imports(self):
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        offenders = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                offenders += [a.name for a in node.names if a.name.split(".")[0] not in _TOP_LEVEL_OK]
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                if root not in _TOP_LEVEL_OK and node.level == 0:
                    offenders.append(node.module or "")
        self.assertFalse(offenders,
                         f"plugin/__init__.py 顶层不许 import 重依赖（拖慢插件加载）：{offenders}")

    def test_manifest_names_agree(self):
        import re
        text = MANIFEST_YAML.read_text(encoding="utf-8")
        match = re.search(r"^name:\s*[\"']?([^\"'\s]+)", text, re.MULTILINE)
        self.assertTrue(match, "plugin.yaml 里找不到 name")
        dashboard = json.loads(DASHBOARD_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(dashboard["name"], match.group(1),
                         "plugin.yaml 与 dashboard/manifest.json 的 name 不一致："
                         "面板会按另一个名字挂载，前端请求 404")

    def test_dashboard_api_file_exists(self):
        dashboard = json.loads(DASHBOARD_MANIFEST.read_text(encoding="utf-8"))
        api_name = dashboard.get("api")
        self.assertTrue(api_name, "dashboard/manifest.json 必须声明 api（面板后端）")
        api_path = DASHBOARD_MANIFEST.parent / api_name
        self.assertTrue(api_path.is_file(), f"manifest 声明了 api={api_name}，但文件不存在")

    def test_core_package_ships_with_the_plugin(self):
        self.assertTrue((CORE_PKG / "__init__.py").is_file(),
                        "缺少 core/hermes_companion：装完插件桥会起不来（README 已声明自包含）")


if __name__ == "__main__":
    unittest.main()
