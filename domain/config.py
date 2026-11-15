"""配置 → 强类型 :class:`Settings`。

WebUI 里存的是什么类型都不奇怪（字符串数字、被手改过的选项值、缺字段的老配置），
所以这里逐项收敛：脏值一律退回默认值并记一条 debug，绝不让一个错配置把插件加载打崩。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from .constants import (
    CENSOR_BLOCK_RANGE,
    CENSOR_PADDING_RANGE,
    CENSOR_STYLES,
    DEFAULT_CENSOR_BLOCK,
    DEFAULT_CENSOR_PADDING,
    DEFAULT_CENSOR_STYLE,
    DEFAULT_FULL_CENSOR_AREA,
    DEFAULT_NSFW_AUTO_DOWNLOAD,
    DEFAULT_NSFW_IMGSZ,
    DEFAULT_NSFW_MODEL_PRESET,
    DEFAULT_NSFW_THRESHOLD,
    DEFAULT_SEND_GUARD_ENABLED,
    DEFAULT_SEND_GUARD_FAIL_MODE,
    DEFAULT_SEND_GUARD_MAX_IMAGES,
    DEFAULT_SEND_GUARD_NOTICE,
    DEFAULT_SEND_GUARD_TIMEOUT,
    NSFW_IMGSZ_RANGE,
    NSFW_MODEL_PRESETS,
    NSFW_THRESHOLD_RANGE,
    PLUGIN_NAME,
    SEND_GUARD_FAIL_MODES,
    SEND_GUARD_MAX_IMAGES_LIMIT,
    SEND_GUARD_TIMEOUT_RANGE,
)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """只认 dict 形态的配置分组；其它形态（None / 字符串 / 列表）一律当空。"""
    return value if isinstance(value, Mapping) else {}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n", ""}:
            return False
    return default


def _as_int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _as_float(value: Any, default: float, *, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN：比较永远为假，只能这样挡
        return default
    return max(low, min(high, number))


def _as_choice(value: Any, choices: tuple[str, ...], default: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in choices else default


@dataclass(frozen=True, slots=True)
class Settings:
    """插件全部可配置项的快照（不可变，改了配置要重新 :meth:`from_config`）。"""

    enable: bool = DEFAULT_SEND_GUARD_ENABLED
    fail_mode: str = DEFAULT_SEND_GUARD_FAIL_MODE
    max_images: int = DEFAULT_SEND_GUARD_MAX_IMAGES
    timeout: int = DEFAULT_SEND_GUARD_TIMEOUT
    notice: bool = DEFAULT_SEND_GUARD_NOTICE
    censor_style: str = DEFAULT_CENSOR_STYLE
    censor_block: int = DEFAULT_CENSOR_BLOCK
    censor_padding: int = DEFAULT_CENSOR_PADDING
    censor_full_area: float = DEFAULT_FULL_CENSOR_AREA
    model_preset: str = DEFAULT_NSFW_MODEL_PRESET
    model_threshold: float = DEFAULT_NSFW_THRESHOLD
    model_imgsz: int = DEFAULT_NSFW_IMGSZ
    model_auto_download: bool = DEFAULT_NSFW_AUTO_DOWNLOAD

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "Settings":
        """把 AstrBotConfig（或普通 dict）收敛成 Settings；任何脏值都退回默认值。"""
        raw = _as_mapping(config)
        censor = _as_mapping(raw.get("censor"))
        model = _as_mapping(raw.get("model"))

        settings = cls(
            enable=_as_bool(raw.get("enable"), DEFAULT_SEND_GUARD_ENABLED),
            fail_mode=_as_choice(
                raw.get("fail_mode"), SEND_GUARD_FAIL_MODES, DEFAULT_SEND_GUARD_FAIL_MODE
            ),
            max_images=_as_int(
                raw.get("max_images"),
                DEFAULT_SEND_GUARD_MAX_IMAGES,
                low=0,
                high=SEND_GUARD_MAX_IMAGES_LIMIT,
            ),
            timeout=_as_int(
                raw.get("timeout"),
                DEFAULT_SEND_GUARD_TIMEOUT,
                low=SEND_GUARD_TIMEOUT_RANGE[0],
                high=SEND_GUARD_TIMEOUT_RANGE[1],
            ),
            notice=_as_bool(raw.get("notice"), DEFAULT_SEND_GUARD_NOTICE),
            censor_style=_as_choice(
                censor.get("style"), CENSOR_STYLES, DEFAULT_CENSOR_STYLE
            ),
            censor_block=_as_int(
                censor.get("block"),
                DEFAULT_CENSOR_BLOCK,
                low=CENSOR_BLOCK_RANGE[0],
                high=CENSOR_BLOCK_RANGE[1],
            ),
            censor_padding=_as_int(
                censor.get("padding"),
                DEFAULT_CENSOR_PADDING,
                low=CENSOR_PADDING_RANGE[0],
                high=CENSOR_PADDING_RANGE[1],
            ),
            censor_full_area=_as_float(
                censor.get("full_area"), DEFAULT_FULL_CENSOR_AREA, low=0.0, high=1.0
            ),
            model_preset=_as_choice(
                model.get("preset"), tuple(NSFW_MODEL_PRESETS), DEFAULT_NSFW_MODEL_PRESET
            ),
            model_threshold=_as_float(
                model.get("threshold"),
                DEFAULT_NSFW_THRESHOLD,
                low=NSFW_THRESHOLD_RANGE[0],
                high=NSFW_THRESHOLD_RANGE[1],
            ),
            model_imgsz=_as_int(
                model.get("imgsz"),
                DEFAULT_NSFW_IMGSZ,
                low=NSFW_IMGSZ_RANGE[0],
                high=NSFW_IMGSZ_RANGE[1],
            ),
            model_auto_download=_as_bool(
                model.get("auto_download"), DEFAULT_NSFW_AUTO_DOWNLOAD
            ),
        )
        logger.debug(
            f"[{PLUGIN_NAME}] 读取配置：审核 {'开' if settings.enable else '关'}，"
            f"失败策略 {settings.fail_mode}，档位 {settings.model_preset}"
        )
        return settings

    def signature(self) -> tuple[Any, ...]:
        """用于判断「配置变了没有」：值变了就重建审核对象，避免旧参数一直生效。"""
        return (
            self.enable,
            self.fail_mode,
            self.max_images,
            self.timeout,
            self.notice,
            self.censor_style,
            self.censor_block,
            self.censor_padding,
            self.censor_full_area,
            self.model_preset,
            self.model_threshold,
            self.model_imgsz,
            self.model_auto_download,
        )


__all__ = ["Settings"]
