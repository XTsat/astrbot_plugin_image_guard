"""配置 → 强类型 :class:`Settings`。

WebUI 里存的是什么类型都不奇怪（字符串数字、被手改过的选项值、缺字段的老配置），
所以这里逐项收敛：脏值一律退回默认值并记一条 debug，绝不让一个错配置把插件加载打崩。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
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
    DEFAULT_LLM_CACHE_TTL,
    DEFAULT_LLM_FAIL_ACTION,
    DEFAULT_LLM_MAX_IMAGES,
    DEFAULT_LLM_NOTICE,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_MODEL_ENABLED,
    DEFAULT_NSFW_AUTO_DOWNLOAD,
    DEFAULT_NSFW_IMGSZ,
    DEFAULT_NSFW_MODEL_PRESET,
    DEFAULT_NSFW_THRESHOLD,
    DEFAULT_SEND_GUARD_ENABLED,
    DEFAULT_SEND_GUARD_FAIL_MODE,
    DEFAULT_SEND_GUARD_MAX_IMAGES,
    DEFAULT_SEND_GUARD_NOTICE,
    DEFAULT_SEND_GUARD_TIMEOUT,
    LLM_CATEGORIES,
    LLM_FAIL_ACTIONS,
    LLM_MAX_IMAGES_LIMIT,
    LLM_REVIEW_ACTIONS,
    LLM_TIMEOUT_RANGE,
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


def _first(mapping: Mapping[str, Any], key: str, fallback: Any) -> Any:
    """取映射里的值；键不存在或值为 None 时退回 fallback（兼容旧版扁平配置）。"""
    value = mapping.get(key)
    return fallback if value is None else value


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


def default_llm_policy() -> dict[str, str]:
    """``LLM_CATEGORIES`` 里每一项的默认动作，构成一份完整策略表。"""
    return {key: action for key, _label, action in LLM_CATEGORIES}


def _as_llm_policy(value: Any) -> dict[str, str]:
    """违规事项策略：以默认表为底，只接受已知事项与已知动作。

    未知 key 直接丢掉（别让一个手改过的配置项带进提示词/决策里），未知动作退回该事项的
    默认动作——策略表永远是「10 个事项各有一个合法动作」的完整形状，调用方不必再兜底。
    """
    policy = default_llm_policy()
    for raw_key, raw_action in _as_mapping(value).items():
        key = str(raw_key or "").strip()
        if key not in policy:
            logger.debug(f"[{PLUGIN_NAME}] 忽略未知的审查事项配置：{key}")
            continue
        action = str(raw_action or "").strip().lower()
        if action in LLM_REVIEW_ACTIONS:
            policy[key] = action
        elif action:
            logger.debug(
                f"[{PLUGIN_NAME}] 审查事项 {key} 的动作 {action} 不认识，退回默认 {policy[key]}"
            )
    return policy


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
    model_enable: bool = DEFAULT_MODEL_ENABLED
    # ---- 模型审查（第二道闸：把整张图交给能看图的模型判断违规事项）----
    llm_enable: bool = False
    llm_provider_id: str = ""
    llm_model: str = ""
    llm_timeout: int = DEFAULT_LLM_TIMEOUT
    llm_max_images: int = DEFAULT_LLM_MAX_IMAGES
    llm_fail_action: str = DEFAULT_LLM_FAIL_ACTION
    # category → action；缺项用 LLM_CATEGORIES 的默认，未知 key 丢弃，未知动作退回默认
    llm_policy: dict[str, str] = field(default_factory=default_llm_policy)
    llm_extra_rules: str = ""
    llm_notice: bool = DEFAULT_LLM_NOTICE
    llm_cache_ttl: int = DEFAULT_LLM_CACHE_TTL

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "Settings":
        """把 AstrBotConfig（或普通 dict）收敛成 Settings；任何脏值都退回默认值。"""
        raw = _as_mapping(config)
        switches = _as_mapping(raw.get("switches"))
        basic = _as_mapping(raw.get("basic"))
        censor = _as_mapping(raw.get("censor"))
        model = _as_mapping(raw.get("model"))
        llm = _as_mapping(raw.get("llm"))

        settings = cls(
            enable=_as_bool(
                switches.get("enable"),
                _as_bool(raw.get("enable"), DEFAULT_SEND_GUARD_ENABLED),
            ),
            fail_mode=_as_choice(
                _first(basic, "fail_mode", raw.get("fail_mode")),
                SEND_GUARD_FAIL_MODES,
                DEFAULT_SEND_GUARD_FAIL_MODE,
            ),
            max_images=_as_int(
                _first(basic, "max_images", raw.get("max_images")),
                DEFAULT_SEND_GUARD_MAX_IMAGES,
                low=0,
                high=SEND_GUARD_MAX_IMAGES_LIMIT,
            ),
            timeout=_as_int(
                _first(basic, "timeout", raw.get("timeout")),
                DEFAULT_SEND_GUARD_TIMEOUT,
                low=SEND_GUARD_TIMEOUT_RANGE[0],
                high=SEND_GUARD_TIMEOUT_RANGE[1],
            ),
            notice=_as_bool(
                _first(basic, "notice", raw.get("notice")), DEFAULT_SEND_GUARD_NOTICE
            ),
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
            model_enable=_as_bool(
                switches.get("model"),
                _as_bool(model.get("enable"), DEFAULT_MODEL_ENABLED),
            ),
            llm_enable=_as_bool(
                switches.get("llm"), _as_bool(llm.get("enable"), False)
            ),
            llm_provider_id=str(llm.get("provider_id") or "").strip(),
            llm_model=str(llm.get("model") or "").strip(),
            llm_timeout=_as_int(
                llm.get("timeout"),
                DEFAULT_LLM_TIMEOUT,
                low=LLM_TIMEOUT_RANGE[0],
                high=LLM_TIMEOUT_RANGE[1],
            ),
            llm_max_images=_as_int(
                llm.get("max_images"),
                DEFAULT_LLM_MAX_IMAGES,
                low=0,
                high=LLM_MAX_IMAGES_LIMIT,
            ),
            llm_fail_action=_as_choice(
                llm.get("fail_action"), LLM_FAIL_ACTIONS, DEFAULT_LLM_FAIL_ACTION
            ),
            llm_policy=_as_llm_policy(llm.get("policy")),
            llm_extra_rules=str(llm.get("extra_rules") or ""),
            llm_notice=_as_bool(llm.get("notice"), DEFAULT_LLM_NOTICE),
            llm_cache_ttl=_as_int(
                llm.get("cache_ttl"), DEFAULT_LLM_CACHE_TTL, low=0, high=3600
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
            self.model_enable,
            self.llm_enable,
            self.llm_provider_id,
            self.llm_model,
            self.llm_timeout,
            self.llm_max_images,
            self.llm_fail_action,
            # dict 不能直接进签名比较，摊成有序元组：既能比较也能看出改了哪一项
            tuple(sorted(self.llm_policy.items())),
            self.llm_extra_rules,
            self.llm_notice,
            self.llm_cache_ttl,
        )


__all__ = ["Settings", "default_llm_policy"]
