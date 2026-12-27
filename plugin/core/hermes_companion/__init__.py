"""Hermes移动伴侣 —— 宿主无关核心。

这一层刻意不 import fastapi / hermes_cli / tui_gateway 的任何东西：
桌面插件（进程内线程）和 `hermes-mobile-partner` 独立进程（CLI 模式）都复用同一套
配对、设备、票据、桥逻辑。宿主差异全部收敛到 hosts/ 下的适配器。
"""

__version__ = "0.3.0"

PROTOCOL_VERSION = 1
