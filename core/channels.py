"""发送渠道清单：面板「发送渠道」页只读这一份快照。

每个渠道按**运行时实际状态**给：已接管 / 部分接管 / 未接管 / 不支持。数据来自发送入口包装表
（:class:`core.send_hooks.OutgoingSendHooks`）、当前进程里真实定义的事件类与平台类，以及
已加载的平台实例；不写死「已经支持」的结论，适配器实现变了也会照实显示。
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from astrbot.api import logger

from ..domain.constants import (
    CHANNEL_CONTEXT_SEND_MESSAGE,
    CHANNEL_EVENT_SEND,
    CHANNEL_PLATFORM_SEND_BY_SESSION,
    CHANNEL_STATE_LABELS,
    PLUGIN_NAME,
    SEND_BY_SESSION_NOTES,
    STREAMING_BEHAVIOR,
)
from .send_hooks import OutgoingSendHooks, iter_event_classes, iter_platform_classes

_STREAMING_STATES: dict[str, tuple[str, str]] = {
    "via_send": ("on", "间接走 send"),
    "partial": ("partial", "部分走 send"),
    "direct": ("unsupported", "直发平台"),
    "no_media": ("na", "不收媒体"),
    "unknown": ("unsupported", "未判定"),
}


def _state_text(state: str) -> str:
    return str(CHANNEL_STATE_LABELS.get(state, state))


def _own_method(cls: type, attr: str) -> Any:
    """类自己在 ``__dict__`` 里定义的方法（继承来的不算，由父类那条覆盖）。"""
    own = cls.__dict__.get(attr)
    if own is None or not callable(own) or isinstance(own, (classmethod, staticmethod)):
        return None
    return own


def _counters(data: Mapping[str, Any] | None) -> dict[str, Any]:
    data = data or {}
    return {
        "calls": int(data.get("calls", 0) or 0),
        "passed": int(data.get("passed", 0) or 0),
        "censored": int(data.get("censored", 0) or 0),
        "failed": int(data.get("failed", 0) or 0),
        "dropped": int(data.get("dropped", 0) or 0),
        "last_at": float(data.get("last_at", 0.0) or 0.0),
    }


def _covered_state(enabled: bool, on: int, total: int) -> str:
    """按已接管比例给渠道状态：全接管 on，部分 partial，没接管 / 总开关关着 off。"""
    if not enabled or total <= 0 or on <= 0:
        return "off"
    if on >= total:
        return "on"
    return "partial"


def _event_send_items(hooks: OutgoingSendHooks | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cls in sorted(iter_event_classes(), key=lambda item: item.__name__):
        if _own_method(cls, "send") is None:
            continue
        on = bool(hooks is not None and hooks.is_wrapped(cls, "send"))
        state = "on" if on else "off"
        items.append(
            {
                "name": f"{cls.__name__}.send",
                "state": state,
                "state_text": _state_text(state),
                "note": "",
            }
        )
    return items


def _platform_items(hooks: OutgoingSendHooks | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cls in sorted(iter_platform_classes(), key=lambda item: item.__name__):
        if cls.__name__ == "Platform":
            continue
        if _own_method(cls, "send_by_session") is None:
            continue
        on = bool(hooks is not None and hooks.is_wrapped(cls, "send_by_session"))
        state = "on" if on else "off"
        _code, support_text = SEND_BY_SESSION_NOTES.get(
            cls.__name__, ("yes", "支持主动推送")
        )
        items.append(
            {
                "name": f"{cls.__name__}.send_by_session",
                "state": state,
                "state_text": _state_text(state),
                "note": support_text,
            }
        )
    return items


def _platform_instances(
    hooks: OutgoingSendHooks | None, platform_insts: Sequence[Any] | None
) -> list[dict[str, Any]]:
    """当前加载的平台实例：显示平台 id / 适配器类 / 是否已接管 / 该平台是否支持主动推送。"""
    out: list[dict[str, Any]] = []
    for inst in tuple(platform_insts or ()):
        try:
            meta = inst.meta()
            cls = type(inst)
            code, support_text = SEND_BY_SESSION_NOTES.get(
                cls.__name__, ("yes", "支持主动推送")
            )
            out.append(
                {
                    "id": str(getattr(meta, "id", "") or ""),
                    "name": str(getattr(meta, "name", "") or ""),
                    "class": cls.__name__,
                    "wrapped": bool(
                        hooks is not None and hooks.is_wrapped(cls, "send_by_session")
                    ),
                    "support": code,
                    "support_text": support_text,
                }
            )
        except Exception as exc:  # 平台实例可能是不完整的第三方实现，读不到就跳过
            logger.warning(f"[{PLUGIN_NAME}] 面板读取平台实例信息失败: {exc}")
    return out


def _streaming_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cls in sorted(iter_event_classes(), key=lambda item: item.__name__):
        if cls.__name__ == "AstrMessageEvent":
            continue
        if _own_method(cls, "send_streaming") is None:
            continue
        behavior, note = STREAMING_BEHAVIOR.get(
            cls.__name__, ("unknown", "未收录的适配器：流式不经过 send，按不审核处理")
        )
        state, state_text = _STREAMING_STATES.get(behavior, ("unsupported", "未判定"))
        items.append(
            {
                "name": f"{cls.__name__}.send_streaming",
                "state": state,
                "state_text": state_text,
                "note": note,
            }
        )
    return items


def collect_channels(
    *,
    hooks: OutgoingSendHooks | None,
    enabled: bool,
    channel_stats: Mapping[str, Mapping[str, Any]] | None,
    platform_insts: Sequence[Any] | None = None,
    streaming_enabled: bool | None = None,
) -> dict[str, Any]:
    """汇总「发送渠道」页需要的全部数据。

    Args:
        hooks: 发送入口接管对象；用来核对每个类当前是否真的被包住。
        enabled: 审核总开关当前是否生效（关闭时所有渠道都按「未接管」显示）。
        channel_stats: ``ImageSendGuard.channel_snapshot()`` 的结果，按渠道记的调用计数。
        platform_insts: 当前加载的平台实例（``Context.platform_manager.platform_insts``）。
        streaming_enabled: AstrBot 的流式回复开关；``None`` 表示没读到。
    """
    stats = channel_stats or {}

    event_items = _event_send_items(hooks)
    event_on = sum(1 for item in event_items if item["state"] == "on")
    event_state = _covered_state(enabled, event_on, len(event_items))

    context_hooked = bool(hooks is not None and hooks.context_hooked)
    context_state = "on" if enabled and context_hooked else "off"

    platform_items = _platform_items(hooks)
    platform_on = sum(1 for item in platform_items if item["state"] == "on")
    platform_state = _covered_state(enabled, platform_on, len(platform_items))

    if streaming_enabled is True:
        streaming_note = (
            "AstrBot 当前开启了流式回复：下表中「直发平台」的适配器在流式输出里发的媒体"
            "不会经过审核，「间接走 send」的仍会经过。"
        )
    elif streaming_enabled is False:
        streaming_note = (
            "AstrBot 当前没有开启流式回复（provider_settings.streaming_response 为关），"
            "这条路径平时不会走到。"
        )
    else:
        streaming_note = ""

    channels: list[dict[str, Any]] = [
        {
            "key": CHANNEL_EVENT_SEND,
            "name": "事件回复发送",
            "entry": "AstrMessageEvent.send",
            "state": event_state,
            "state_text": _state_text(event_state),
            "scope": "插件回复、指令回复、LLM 回复（含文本转图）、合并转发节点里的图",
            "detail": f"已接管 {event_on} / {len(event_items)} 个事件类",
            "note": "",
            "counters": _counters(stats.get(CHANNEL_EVENT_SEND)),
            "items": event_items,
            "platforms": [],
        },
        {
            "key": CHANNEL_CONTEXT_SEND_MESSAGE,
            "name": "主动发送",
            "entry": "Context.send_message",
            "state": context_state,
            "state_text": _state_text(context_state),
            "scope": "LLM 工具 send_message_to_user、定时任务、插件跨会话推送",
            "detail": "已接管 Context.send_message" if context_state == "on" else "未接管 Context.send_message",
            "note": "",
            "counters": _counters(stats.get(CHANNEL_CONTEXT_SEND_MESSAGE)),
            "items": [
                {
                    "name": "Context.send_message",
                    "state": context_state,
                    "state_text": _state_text(context_state),
                    "note": "主动发送的唯一公共入口",
                }
            ],
            "platforms": [],
        },
        {
            "key": CHANNEL_PLATFORM_SEND_BY_SESSION,
            "name": "按会话直推",
            "entry": "Platform.send_by_session",
            "state": platform_state,
            "state_text": _state_text(platform_state),
            "scope": "Dashboard 开放 API（/api/v1/im/messages）、插件直接调平台适配器按会话推送",
            "detail": f"已接管 {platform_on} / {len(platform_items)} 个平台类",
            "note": "平台是否支持主动推送以适配器实现为准：「不支持」的平台调用会直接报错，与审核无关",
            "counters": _counters(stats.get(CHANNEL_PLATFORM_SEND_BY_SESSION)),
            "items": platform_items,
            "platforms": _platform_instances(hooks, platform_insts),
        },
        {
            "key": "streaming",
            "name": "流式发送",
            "entry": "AstrMessageEvent.send_streaming",
            "state": "unsupported",
            "state_text": _state_text("unsupported"),
            "scope": "LLM / 插件用流式输出时，适配器对每条分片的直接发送",
            "detail": "未接管：流式输出由适配器直接处理，不经过 event.send",
            "note": streaming_note,
            "counters": _counters(None),
            "items": _streaming_items(),
            "platforms": [],
        },
        {
            "key": "direct_protocol",
            "name": "协议端直连",
            "entry": "平台 / 协议端接口",
            "state": "unsupported",
            "state_text": _state_text("unsupported"),
            "scope": "插件绕过 AstrBot 发送入口，直接调平台 / 协议端接口发的图（如 bot.api.send_group_msg）",
            "detail": "设计上无法接管：本插件只包 AstrBot 的公共发送入口",
            "note": "这类插件要在它自己的发送处单独处理",
            "counters": _counters(None),
            "items": [],
            "platforms": [],
        },
        {
            "key": "text_links",
            "name": "文本里的图片链接",
            "entry": "—",
            "state": "unsupported",
            "state_text": _state_text("unsupported"),
            "scope": "以纯文本贴出的图片 URL",
            "detail": "不处理：那是文字，不是图片组件",
            "note": "",
            "counters": _counters(None),
            "items": [],
            "platforms": [],
        },
    ]

    summary: dict[str, int] = {"total": len(channels)}
    for channel in channels:
        key = str(channel["state"])
        summary[key] = int(summary.get(key, 0)) + 1

    return {
        "enabled": bool(enabled),
        "checked_at": time.time(),
        "streaming_enabled": streaming_enabled,
        "summary": summary,
        "channels": channels,
    }


__all__ = ["collect_channels"]
