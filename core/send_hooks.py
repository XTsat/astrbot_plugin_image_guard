"""把出图审核挂到「真正发送」的三个入口上。

AstrBot 没有出图中间件：官方钩子 ``on_decorating_result`` 只覆盖由事件管线产出的回复，
``event.send``、``context.send_message``（含 LLM 的 send_message_to_user、定时任务、跨会话
推送）、``platform.send_by_session``（Dashboard 开放 API、插件直接按会话推送）都绕过它。
要做到「所有图片都先审核再发」，只能包住这三个入口：

1. :meth:`AstrMessageEvent.send` —— 各平台事件类各自 override，必须逐个包装（含之后才
   加载的第三方适配器，用 ``on_astrbot_loaded`` / ``on_platform_loaded`` 补扫）；
2. :meth:`Context.send_message` —— 主动发送的公共入口；aiocqhttp、telegram 这类适配器
   内部走自己的静态方法，根本不经过 ``send``，只有这里拦得住；
3. :meth:`Platform.send_by_session` —— 按会话直推；Dashboard 的开放 API
   （``/api/v1/im/messages``）与直接调平台适配器的插件走这条路，不经过 ``Context``。

包装只做一件事：先把整条消息链交给 :class:`core.send_guard.ImageSendGuard`，再调用原方法。
返回值原样透传——上层靠它判断成败。嵌套调用（``Context.send_message`` → 平台的
``send_by_session`` → 适配器内部再调 ``event.send``）用上下文标记只审一次，避免同一张图
重复计数。插件重载或卸载时必须还原，否则下次加载会叠第二层包装。
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.platform import Platform
from astrbot.api.star import Context

from ..domain.constants import (
    CHANNEL_CONTEXT_SEND_MESSAGE,
    CHANNEL_EVENT_SEND,
    CHANNEL_PLATFORM_SEND_BY_SESSION,
    PLUGIN_NAME,
)
from .send_guard import ImageSendGuard

# 标记「这个方法的原方法是谁」：重载时据此取回未包装的版本，而不是叠一层
_ORIGIN_ATTR = "_image_guard_orig"
_WRAPPED_ATTR = "_image_guard_wrapped"

# 活着的接管实例：晚于本插件 import 的适配器类在类创建那一刻就能被补包
_ACTIVE_HOOKS: list["OutgoingSendHooks"] = []
# 类创建钩子原本的 __init_subclass__（多数版本没有自定义实现）
_ORIGINAL_EVENT_INIT_SUBCLASS: Any = None
_ORIGINAL_PLATFORM_INIT_SUBCLASS: Any = None
_EVENT_HOOK_ON = False
_PLATFORM_HOOK_ON = False

# 嵌套包装只审一次：Context.send_message 已审过，它内部调 platform.send_by_session 或
# 适配器再调 event.send 时带着这个标记，直接透传，避免同一张图重复计数。
_GUARD_SKIP: ContextVar[bool] = ContextVar("image_guard_skip", default=False)


def _call_original_init_subclass(original: Any, cls: type, kwargs: dict[str, Any]) -> None:
    if original is None:
        return
    try:
        original.__func__(cls, **kwargs)
    except TypeError:  # 老签名的自定义实现不接受 kwargs
        original.__func__(cls)


def _on_subclass_created(cls: type, **kwargs: Any) -> None:
    """新事件类被定义时补一次包装。

    适配器模块是懒加载的：插件先加载、平台后加载时，``send`` 的 override 在插件安装
    那一刻还不存在，只靠 ``on_platform_loaded`` 复检会漏掉「没有触发平台加载事件」的
    第三方适配器。挂在类创建上补包，扫描就不再有时序假设。
    """
    _call_original_init_subclass(_ORIGINAL_EVENT_INIT_SUBCLASS, cls, kwargs)
    for hooks in tuple(_ACTIVE_HOOKS):
        try:
            hooks._wrap_class_send(cls)
        except Exception as exc:  # 单个类包不上不能影响类创建本身
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 补包 {cls.__name__}.send 失败: {exc}"
            )


def _on_platform_subclass_created(cls: type, **kwargs: Any) -> None:
    """新平台适配器类被定义时补一次 ``send_by_session`` 包装（同事件类的补包逻辑）。"""
    _call_original_init_subclass(_ORIGINAL_PLATFORM_INIT_SUBCLASS, cls, kwargs)
    for hooks in tuple(_ACTIVE_HOOKS):
        try:
            hooks._wrap_class_send_by_session(cls)
        except Exception as exc:
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 补包 {cls.__name__}.send_by_session 失败: {exc}"
            )


def _install_subclass_hooks() -> None:
    global _ORIGINAL_EVENT_INIT_SUBCLASS, _ORIGINAL_PLATFORM_INIT_SUBCLASS
    global _EVENT_HOOK_ON, _PLATFORM_HOOK_ON
    if not _EVENT_HOOK_ON:
        _ORIGINAL_EVENT_INIT_SUBCLASS = AstrMessageEvent.__dict__.get("__init_subclass__")
        AstrMessageEvent.__init_subclass__ = classmethod(_on_subclass_created)
        _EVENT_HOOK_ON = True
    if not _PLATFORM_HOOK_ON:
        _ORIGINAL_PLATFORM_INIT_SUBCLASS = Platform.__dict__.get("__init_subclass__")
        Platform.__init_subclass__ = classmethod(_on_platform_subclass_created)
        _PLATFORM_HOOK_ON = True


def _restore_init_subclass(cls: type, original: Any) -> None:
    if original is None:
        try:
            del cls.__init_subclass__
        except AttributeError:
            return
    else:
        cls.__init_subclass__ = original


def _remove_subclass_hooks() -> None:
    global _EVENT_HOOK_ON, _PLATFORM_HOOK_ON
    if _ACTIVE_HOOKS:
        return
    if _EVENT_HOOK_ON:
        _restore_init_subclass(AstrMessageEvent, _ORIGINAL_EVENT_INIT_SUBCLASS)
        _EVENT_HOOK_ON = False
    if _PLATFORM_HOOK_ON:
        _restore_init_subclass(Platform, _ORIGINAL_PLATFORM_INIT_SUBCLASS)
        _PLATFORM_HOOK_ON = False


def _iter_subclasses(base: type) -> Iterator[type]:
    """遍历 ``base`` 及其全部子类（含第三方插件里的适配器）。"""
    stack: list[type] = [base]
    seen: set[type] = set()
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        yield cls
        try:
            stack.extend(cls.__subclasses__())
        except Exception:  # 极端情况下元类被改坏，跳过这一支而不是让整轮接管失败
            continue


def iter_event_classes() -> Iterator[type]:
    """当前进程里的全部消息事件类（含插件适配器自定义的事件类）。"""
    return _iter_subclasses(AstrMessageEvent)


def iter_platform_classes() -> Iterator[type]:
    """当前进程里的全部平台适配器类（``Platform`` 及其子类）。"""
    return _iter_subclasses(Platform)


class OutgoingSendHooks:
    """接管/还原发送入口；一个实例对应一次插件加载。"""

    def __init__(self, guard: ImageSendGuard) -> None:
        self.guard = guard
        self._wrapped: list[tuple[type, str, Any]] = []

    @property
    def active(self) -> bool:
        return bool(self._wrapped)

    @property
    def wrapped_count(self) -> int:
        return len(self._wrapped)

    @property
    def wrapped_names(self) -> list[str]:
        """被接管的发送入口清单，形如 ``["AiocqhttpMessageEvent.send", "Context.send_message"]``。

        只读快照：面板「状态」页据此展示接管面有多大，也方便用户判断某个适配器到底有没有被拦。
        """
        return [f"{cls.__name__}.{attr}" for cls, attr, _original in self._wrapped]

    @property
    def event_send_names(self) -> list[str]:
        """被接管的事件类 ``send`` 清单（面板「发送渠道」页按类列）。"""
        return [
            f"{cls.__name__}.send"
            for cls, attr, _original in self._wrapped
            if attr == "send"
        ]

    @property
    def send_by_session_names(self) -> list[str]:
        """被接管的平台类 ``send_by_session`` 清单（面板「发送渠道」页按类列）。"""
        return [
            f"{cls.__name__}.send_by_session"
            for cls, attr, _original in self._wrapped
            if attr == "send_by_session"
        ]

    @property
    def context_hooked(self) -> bool:
        """``Context.send_message`` 是否被本插件接管（主动推送的唯一公共入口）。"""
        return any(
            cls is Context and attr == "send_message" for cls, attr, _original in self._wrapped
        )

    def is_wrapped(self, cls: type, attr: str) -> bool:
        """某个类（含继承到的方法）当前是否被接管。

        适配器实例的类可能是插件动态派生的子类（例如 qq_official_v2 的 ``OwnedAdapter``），
        包装挂在它父类上，所以先按解析后的方法看标记，再查接管表。
        """
        method = getattr(cls, attr, None)
        if getattr(method, _WRAPPED_ATTR, False):
            return True
        return any(c is cls and a == attr for c, a, _original in self._wrapped)

    def install(self) -> int:
        """包装当前可见的全部发送入口，返回本次接管的方法数。"""
        if self not in _ACTIVE_HOOKS:
            _ACTIVE_HOOKS.append(self)
        _install_subclass_hooks()
        count = 0
        for cls in iter_event_classes():
            if self._wrap_class_send(cls):
                count += 1
        for cls in iter_platform_classes():
            if self._wrap_class_send_by_session(cls):
                count += 1
        if self._wrap_context_send():
            count += 1
        return count

    def refresh(self) -> int:
        """补扫后加载的适配器类；已经接管过的跳过，不会叠包装。"""
        return self.install()

    def uninstall(self) -> None:
        """还原所有被包装的方法；顺序反过来，先解绑后加载的。"""
        if self in _ACTIVE_HOOKS:
            _ACTIVE_HOOKS.remove(self)
        for cls, attr, original in reversed(self._wrapped):
            try:
                setattr(cls, attr, original)
            except (AttributeError, TypeError) as exc:
                logger.warning(
                    f"[{PLUGIN_NAME}] ⚠️ 还原 {cls.__name__}.{attr} 失败: {exc}"
                )
        self._wrapped.clear()
        _remove_subclass_hooks()

    async def _guard_then_call(
        self,
        message: Any,
        *,
        event: Any,
        channel: str,
        call: Callable[[Any], Awaitable[Any]],
        blocked_result: Any,
    ) -> Any:
        """先过审核再调原方法；嵌套包装里只审一次（上下文标记）。"""
        if _GUARD_SKIP.get():
            return await call(message)
        guarded = await self.guard.guard_message(message, event=event, channel=channel)
        # 只有「有消息、但图全被拦下」才整条不发；send(None) 这类特殊调用原样透传
        if guarded is None and message is not None:
            return blocked_result
        token = _GUARD_SKIP.set(True)
        try:
            return await call(guarded)
        finally:
            _GUARD_SKIP.reset(token)

    def _wrap_class_send(self, cls: type) -> bool:
        """只包子类自己定义（override）的 ``send``；继承来的由父类那一次包装覆盖。"""
        own = cls.__dict__.get("send")
        if own is None or not callable(own) or isinstance(own, (classmethod, staticmethod)):
            return False
        if getattr(own, _WRAPPED_ATTR, False):
            return False  # 已经是本插件包过的（上一轮实例留下的），别叠第二层
        original = getattr(own, _ORIGIN_ATTR, own)

        @functools.wraps(original)
        async def send(self_event: Any, message: Any, *args: Any, **kwargs: Any) -> Any:
            return await self._guard_then_call(
                message,
                event=self_event,
                channel=CHANNEL_EVENT_SEND,
                call=lambda item: original(self_event, item, *args, **kwargs),
                blocked_result=None,
            )

        setattr(send, _WRAPPED_ATTR, True)
        setattr(send, _ORIGIN_ATTR, original)
        cls.send = send
        self._wrapped.append((cls, "send", original))
        return True

    def _wrap_class_send_by_session(self, cls: type) -> bool:
        """包平台适配器自己实现的 ``send_by_session``（基类是空实现，不用包）。"""
        if cls is Platform:
            return False
        own = cls.__dict__.get("send_by_session")
        if own is None or not callable(own) or isinstance(own, (classmethod, staticmethod)):
            return False
        if getattr(own, _WRAPPED_ATTR, False):
            return False
        original = getattr(own, _ORIGIN_ATTR, own)

        @functools.wraps(original)
        async def send_by_session(
            self_platform: Any,
            session: Any,
            message_chain: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            return await self._guard_then_call(
                message_chain,
                event=None,
                channel=CHANNEL_PLATFORM_SEND_BY_SESSION,
                call=lambda item: original(self_platform, session, item, *args, **kwargs),
                blocked_result=None,
            )

        setattr(send_by_session, _WRAPPED_ATTR, True)
        setattr(send_by_session, _ORIGIN_ATTR, original)
        cls.send_by_session = send_by_session
        self._wrapped.append((cls, "send_by_session", original))
        return True

    def _wrap_context_send(self) -> bool:
        own = Context.__dict__.get("send_message")
        if own is None or not callable(own):
            return False
        if getattr(own, _WRAPPED_ATTR, False):
            return False
        original = getattr(own, _ORIGIN_ATTR, own)

        @functools.wraps(original)
        async def send_message(
            self_ctx: Any, session: Any, message_chain: Any, *args: Any, **kwargs: Any
        ) -> Any:
            return await self._guard_then_call(
                message_chain,
                event=None,
                channel=CHANNEL_CONTEXT_SEND_MESSAGE,
                call=lambda item: original(self_ctx, session, item, *args, **kwargs),
                blocked_result=True,
            )

        setattr(send_message, _WRAPPED_ATTR, True)
        setattr(send_message, _ORIGIN_ATTR, original)
        Context.send_message = send_message
        self._wrapped.append((Context, "send_message", original))
        return True


__all__ = ["OutgoingSendHooks", "iter_event_classes", "iter_platform_classes"]
