"""降级码：插件在这台 Hermes 上「暂时做不到」的事，说出来给客户端看。

每个降级都意味着某个功能在缩水运行。只写日志是没用的——没人看日志，
用户在手机上只会觉得「这个功能怎么没了 / 怎么点了没反应」。所以这里按
短码记账，`/status` 与诊断信息都带上它，面板与 App 才有机会给出诚实解释。

借鉴 hermes-conduit-notifier 的同名模块：**进程级共享**。Hermes 会为每个
profile 各加载一份插件，dashboard 还有自己的一份；每份拷贝各记一份账，
同一件事就会在两个页面上显示不一致。所以借 `sys.modules` 上挂一个模块
对象当公共账本，凡是同一个进程里的拷贝都读写这一份。

记账是**单向**的：note 之后一直有效，直到 clear 或用进程重启来清。降级
状态本来就该持续到问题消失，而不是被下一次请求覆盖。
"""
from __future__ import annotations

import sys
import types

_HOLDER = "_hermes_companion_degraded"

# ---- 已知降级码 ----
# 上游端点没有 session-authority-v1：会话流、审批卡片、断点续接全部不可用，
# 只剩纯转发。旧网关或 legacy 路由上会出现。
AUTHORITY_MISSING = "authority-missing"
# 隧道没起来（cloudflared 缺席/启动失败/被回收）：远程通道不可用，局域网仍可。
TUNNEL_UNAVAILABLE = "tunnel-unavailable"
# 上游不认 llm.oneshot：提示词增强只能退回本地模板改写。
ONESHOT_MISSING = "oneshot-missing"
# 主机拒绝列目录（策略限制或路径不可读）：产物选择器只能看到缓存。
WORKSPACE_UNAVAILABLE = "workspace-unavailable"
# 上游没开 REST 代发通道：删会话只能报错，用户会看到「删不掉」。
DELETE_UNAVAILABLE = "delete-unavailable"

KNOWN = frozenset({
    AUTHORITY_MISSING, TUNNEL_UNAVAILABLE, ONESHOT_MISSING,
    WORKSPACE_UNAVAILABLE, DELETE_UNAVAILABLE,
})


def _codes() -> dict[str, bool]:
    holder = sys.modules.get(_HOLDER)
    if holder is None:
        holder = sys.modules.setdefault(_HOLDER, types.ModuleType(_HOLDER))
    codes = getattr(holder, "codes", None)
    if codes is None:
        codes = holder.__dict__.setdefault("codes", {})
    return codes


def note(code: str) -> None:
    """从此刻起 ``code`` 生效，直到 clear 或进程结束。重复 note 幂等。"""
    if code:
        _codes()[code] = True


def clear(code: str) -> None:
    _codes().pop(code, None)


def is_set(code: str) -> bool:
    return code in _codes()


def current() -> list[str]:
    """当前生效的降级码，排序后返回（便于测试与肉眼对比，不依赖插入顺序）。"""
    return sorted(_codes())


def reset() -> None:
    """清空账本。给测试与「用户手动重新检测」用，运行期不需要。"""
    _codes().clear()


__all__ = [
    "AUTHORITY_MISSING", "TUNNEL_UNAVAILABLE", "ONESHOT_MISSING",
    "WORKSPACE_UNAVAILABLE", "DELETE_UNAVAILABLE", "KNOWN",
    "note", "clear", "is_set", "current", "reset",
]
