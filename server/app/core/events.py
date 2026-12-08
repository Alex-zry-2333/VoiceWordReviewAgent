"""极简事件发射器 — 对齐 Node EventEmitter 的 on/emit 用法。

仅在进程内同步分发事件；监听器的异常不影响其他监听器。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable


class EventEmitter:
    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[..., Any]]] = defaultdict(list)

    def on(self, event: str, callback: Callable[..., Any]) -> None:
        self._listeners[event].append(callback)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        if callback in self._listeners.get(event, []):
            self._listeners[event].remove(callback)

    def emit(self, event: str, *args: Any, **kwargs: Any) -> None:
        for callback in list(self._listeners.get(event, [])):
            callback(*args, **kwargs)
