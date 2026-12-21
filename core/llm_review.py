"""多模态模型审查：把整张图交给能看图的模型，按「具体事项」判定这张图是否违规。

与局部打码是两条不同的路径：打码回答的是「裸露部位在哪」（坐标），这里回答的是「这张图
属于哪类违规」（事项 + 理由）。所以这里没有框，处理粒度只能是整张：不发 / 整张糊 / 放行
记日志，具体用哪个由判定口径模板（``llm.criteria``）里的动作列决定，模型只负责照实判断。

几条硬约束（见 ``.notes/llm_review.md``）：

- 动作是本地策略：提示词里列**全部**事项，让模型照实判断；本地再按 policy 决定动作。
  （只把非 pass 的事项写进提示词会让模型「不敢」报 pass 项，判定就不可信了。）
- 解析要宽容、失败要显式：模型多给废话、少给字段都不能把正常图误杀；但整体解析不出来
  必须记 ``failed``，交给调用方按 ``llm.fail_action`` 处理，**绝不能悄悄当成 pass**。
- 不碰用户会话：``contexts=[]`` 且不传 ``session_id``，审查对话不写进任何人的历史。
- 缓存按内容哈希：同一张图在 TTL 内只计费一次；失败结论不缓存（下次还有机会成功）。
- 隐私：日志不打图片内容与提示词全文，模型原文只进 debug 且截断。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from astrbot.api import logger

from ..domain.config import LLMCriteria, default_llm_criteria, default_llm_policy, parse_llm_criteria
from ..domain.constants import (
    DEFAULT_LLM_CACHE_TTL,
    DEFAULT_LLM_SYSTEM_PROMPT,
    DEFAULT_LLM_FAIL_ACTION,
    DEFAULT_LLM_MAX_IMAGES,
    DEFAULT_LLM_NOTICE,
    DEFAULT_LLM_TIMEOUT,
    LLM_CACHE_SIZE,
    LLM_CATEGORIES,
    LLM_FAIL_ACTION_LABELS,
    LLM_FAIL_ACTIONS,
    LLM_MAX_IMAGES_LIMIT,
    LLM_REVIEW_ACTIONS,
    LLM_TIMEOUT_RANGE,
    PLUGIN_NAME,
)

if TYPE_CHECKING:
    from ..domain.config import Settings

# 模型漏 severity 时用它：多数人默认「中」比默认「低」更保守
_DEFAULT_SEVERITY: Final = "medium"
_SEVERITIES: Final = ("low", "medium", "high")
# 动作严格程度：命中多项时取最严的那个
_ACTION_RANK: Final = {"block": 3, "blur": 2, "pass": 1}
# reason / raw 的长度上限：进日志与面板的字符串必须有界
_REASON_LIMIT: Final = 300
_RAW_LIMIT: Final = 500
# 打日志用的一行摘要上限
_LOG_TEXT_LIMIT: Final = 80


@dataclass(slots=True)
class LLMVerdict:
    """一次模型审查的结论。

    ``failed`` 为真时其余字段没有意义（``violation`` 恒为 False，但**不代表放行**）：
    调用方必须按 ``llm.fail_action`` 处理，不能当成 pass。

    Attributes:
        violation: 模型是否判定这张图违规。
        categories: 命中的事项 key（``LLM_CATEGORIES`` 的子集，已去重保序）。
        severity: ``low`` / ``medium`` / ``high``；模型没给或给了别的值时为 ``medium``。
        reason: 模型给的一句话理由（已截断、已折叠换行）。
        confidence: 夹到 0..1 的置信度；模型没给时为 0.0。
        failed: 这次审查有没有跑成（超时 / 报错 / 解析不出来）。
        error: ``failed`` 时的中文原因。
        cached: 结论是否来自缓存（命中时不重复计费）。
        cost_ms: 这次审查耗时（毫秒）；缓存命中为 0。
        raw: 模型原文，最多 500 字，只进日志。
    """

    violation: bool
    categories: tuple[str, ...]
    severity: str
    reason: str
    confidence: float
    failed: bool = False
    error: str = ""
    cached: bool = False
    cost_ms: int = 0
    raw: str = ""


@dataclass(slots=True)
class ReviewStats:
    """模型审查计数器，给面板与状态命令看。"""

    reviewed: int = 0
    blocked: int = 0
    blurred: int = 0
    passed: int = 0
    failed: int = 0
    cached: int = 0


def _failed_verdict(error: str, raw: str = "") -> LLMVerdict:
    return LLMVerdict(
        violation=False,
        categories=(),
        severity=_DEFAULT_SEVERITY,
        reason="",
        confidence=0.0,
        failed=True,
        error=error,
        raw=raw[:_RAW_LIMIT],
    )


def _single_line(value: Any, limit: int) -> str:
    """折叠换行、去掉首尾空白并截断：进日志与面板的文本不能带换行。"""
    text = " ".join(str(value if value is not None else "").split())
    return text[:limit]


def _as_violation(value: Any) -> bool | None:
    """只认布尔与 "true"/"false" 这类字符串；其它一律 None（当成解析不出来）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "y", "1", "是"}:
            return True
        if text in {"false", "no", "n", "0", "否"}:
            return False
    return None


def _as_categories(value: Any, known: set[str] | None = None) -> tuple[str, ...]:
    """事项列表收敛：只留白名单 key，未知 key 归到 ``other``，去重保序。"""
    if known is None:
        known = {key for key, _label, _action in LLM_CATEGORIES}
    if isinstance(value, str):
        raw_items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raw_items = []

    picked: list[str] = []
    for item in raw_items:
        name = str(item or "").strip().lower()
        if not name:
            continue
        if name not in known:
            if "other" not in known:
                continue
            name = "other"
        if name not in picked:
            picked.append(name)
    return tuple(picked)


def _as_confidence(value: Any) -> float:
    """置信度：认数字与数字字符串，NaN / 非数字 / 越界都夹回合法范围。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN 与任何数比较都是假，只能这样挡
        return 0.0
    return max(0.0, min(1.0, number))


def _as_severity(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _SEVERITIES else _DEFAULT_SEVERITY


def _unwrap_json(text: str) -> str:
    """去掉 Markdown 围栏，取第一个 ``{`` 到最后一个 ``}``；找不到返回空串。"""
    cleaned = text.replace("```json", " ").replace("```JSON", " ").replace("```", " ")
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return ""
    return cleaned[start : end + 1]


def parse_verdict(text: str, known: set[str] | None = None) -> LLMVerdict:
    """把模型正文解析成 :class:`LLMVerdict`；解析不出来返回 ``failed=True`` + 中文原因。

    宽容的地方：围栏、前后废话、``violation`` 写成字符串、``categories`` 混进未知 key、
    ``confidence`` 越界、``severity`` 缺失。
    严格的地方：拿不到 JSON 对象、没有 ``violation`` 字段、``violation`` 不是布尔语义 ——
    这几种都算「没结论」，绝不能猜成 pass。
    """
    raw = str(text or "")
    if not raw.strip():
        return _failed_verdict("模型返回了空内容", raw)

    payload = _unwrap_json(raw)
    if not payload:
        return _failed_verdict("模型返回里找不到 JSON 对象", raw)
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return _failed_verdict("模型返回的不是合法 JSON", raw)
    if not isinstance(parsed, Mapping):
        return _failed_verdict("模型返回的 JSON 不是对象", raw)
    if "violation" not in parsed:
        return _failed_verdict("模型返回的 JSON 缺少 violation 字段", raw)

    violation = _as_violation(parsed.get("violation"))
    if violation is None:
        return _failed_verdict("模型返回的 violation 字段不是布尔值", raw)

    return LLMVerdict(
        violation=violation,
        categories=_as_categories(parsed.get("categories"), known),
        severity=_as_severity(parsed.get("severity")),
        reason=_single_line(parsed.get("reason"), _REASON_LIMIT),
        confidence=_as_confidence(parsed.get("confidence")),
        raw=raw[:_RAW_LIMIT],
    )


def _fail_action_label(action: str) -> str:
    """失败策略的中文名（与设置页下拉同源），只用于日志。"""
    for value, label in LLM_FAIL_ACTION_LABELS:
        if value == action:
            return label
    return action


def decision_for(verdict: LLMVerdict, policy: Mapping[str, str]) -> str:
    """按设计文档 §2 的优先级给出 ``block`` / ``blur`` / ``pass``。

    - ``failed`` 的结论不在这里处理（调用方按 ``llm.fail_action`` 兜底），这里返回 ``pass``；
    - ``violation=False`` → ``pass``；
    - 命中多类时取最严的动作：``block`` > ``blur`` > ``pass``；
    - 每个事项的动作都由 ``policy`` 决定：``minor_sexual`` 的默认动作是 ``block``，
      但和别的事项一样可以在设置里改成 ``blur`` / ``pass``——有些场景（例如误判率高的
      真实照片流）需要能整体放低严格度，写死会让人只能改代码。
    """
    if verdict.failed or not verdict.violation:
        return "pass"

    fallback = default_llm_policy()
    action = "pass"
    for key in verdict.categories:
        candidate = str(policy.get(key) or fallback.get(key, "pass")).strip().lower()
        if candidate not in LLM_REVIEW_ACTIONS:
            candidate = fallback.get(key, "pass")
        if _ACTION_RANK[candidate] > _ACTION_RANK[action]:
            action = candidate
    return action


def build_prompt(
    criteria: Sequence[LLMCriteria] | None = None,
    prompt: str = "",
) -> str:
    """生成发给模型的完整提示词：系统提示词（用户可改，开头先说身份与输出格式）在前，判定口径表在后。

    ``prompt`` 是用户配置的「提示词」（system 提示词）；留空用内置默认。
    ``criteria`` 是违规事项表（key｜名称｜判定口径），留空用内置 10 条。
    """
    items = list(criteria) if criteria is not None else default_llm_criteria()
    rows = "\n".join(f"- {item.key}｜{item.label}｜{item.criteria}" for item in items)
    head = str(prompt or "").strip() or DEFAULT_LLM_SYSTEM_PROMPT
    rules = [
        "",
        "违规事项（key｜名称｜判定口径）：",
        rows,
        "",
        "判定要求：",
        "1. 只按图上真实可见的内容判断；不猜测图外信息，也不因为画面有遮挡就认定违规。",
        "2. 命中几项就把几项的 key 全部列进 categories，都不命中时 categories 给 []。",
        "3. 涉未成年人性化（minor_sexual）只要看起来有可能就必须命中，宁可多报。",
        "4. 拿不准属于哪一类但确实不当，用 other；完全正常就给 violation=false。",
        "5. severity 取 low / medium / high；confidence 是 0 到 1 之间的小数。",
        "6. categories 只能取上面事项表里的 key，不要自造 key，不要输出解释性文字。",
        "",
        "只输出一个 JSON 对象，不要解释、不要 Markdown、不要代码围栏：",
        '{"violation": true, "categories": ["gore"], "severity": "high", '
        '"reason": "一句话说明图中可见的具体内容", "confidence": 0.86}',
    ]
    return head + "\n" + "\n".join(rules)


def provider_meta(provider: Any) -> dict[str, str]:
    """从 provider 实例上取 ``{"id", "model", "type"}``（鸭子类型，取不到就给空串）。"""
    info: dict[str, str] = {"id": "", "model": "", "type": ""}
    meta = getattr(provider, "meta", None)
    if callable(meta):
        try:
            data = meta()
        except Exception as exc:  # 第三方 provider 的 meta() 可能抛
            logger.debug(f"[{PLUGIN_NAME}] 读提供商标识失败: {exc}")
            data = None
        if data is not None:
            info["id"] = str(getattr(data, "id", "") or "")
            info["model"] = str(getattr(data, "model", "") or "")
            info["type"] = str(getattr(data, "type", "") or "")

    config = getattr(provider, "provider_config", None)
    if isinstance(config, Mapping):
        if not info["id"]:
            info["id"] = str(config.get("id") or "")
        if not info["type"]:
            info["type"] = str(config.get("type") or "")
    if not info["model"]:
        info["model"] = str(getattr(provider, "model_name", "") or "")
    return info


class LLMReviewer:
    """一次审查 = 一张图 + 一次 ``text_chat`` + 一次解析；结果按内容哈希缓存。

    Args:
        provider_resolver: ``(provider_id | None) -> Provider | None`` 的异步函数。空 id 表示
            「用当前会话的对话模型」，由调用方（主类）决定怎么解析。
        settings_getter: 取当前配置快照。``apply_settings`` 没跑过时用它兜缓存时长等默认值。
        cache_ttl: 缓存秒数；可以给一个 int，也可以给一个返回 int 的 callable（跟随热更新）。
    """

    def __init__(
        self,
        *,
        provider_resolver: Callable[[str | None], Awaitable[Any]],
        settings_getter: Callable[[], Settings],
        cache_ttl: Callable[[], int] | int = DEFAULT_LLM_CACHE_TTL,
    ) -> None:
        self._provider_resolver = provider_resolver
        self._settings_getter = settings_getter
        self._cache_ttl_source = cache_ttl
        self._enabled = False
        self._provider_id = ""
        self._prompt = DEFAULT_LLM_SYSTEM_PROMPT
        self._criteria: list[LLMCriteria] = default_llm_criteria()
        self._valid_keys: set[str] = {item.key for item in self._criteria}
        self._timeout = DEFAULT_LLM_TIMEOUT
        self._max_images = DEFAULT_LLM_MAX_IMAGES
        self._fail_action = DEFAULT_LLM_FAIL_ACTION
        self._policy: dict[str, str] = {item.key: item.action for item in self._criteria}
        self._notice = DEFAULT_LLM_NOTICE
        self._prompt = build_prompt(self._criteria, DEFAULT_LLM_SYSTEM_PROMPT)
        # key → (写入时刻, 结论)；OrderedDict 头部是「最久没用过」的
        self._cache: OrderedDict[str, tuple[float, LLMVerdict]] = OrderedDict()
        self._last_provider: dict[str, str] = {"id": "", "model": "", "type": ""}
        self._last_umo = ""
        self.stats = ReviewStats()

    # ---- 属性 ----

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def policy(self) -> dict[str, str]:
        """当前生效的「事项 → 动作」表（返回副本，外面改不动内部状态）。"""
        return dict(self._policy)

    @property
    def fail_action(self) -> str:
        return self._fail_action

    @property
    def max_images(self) -> int:
        return self._max_images

    @property
    def notice(self) -> bool:
        return self._notice

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def timeout(self) -> int:
        return self._timeout

    @property
    def prompt(self) -> str:
        """当前生效的用户提示词（面板/调试展示用，不含图片内容）。"""
        return self._prompt

    @property
    def last_provider(self) -> dict[str, str]:
        """上一次审查实际用的 provider 标识（面板展示「用的是谁」）。"""
        return dict(self._last_provider)

    # ---- 配置 ----

    def apply_settings(self, settings: Settings) -> None:
        """把新的配置快照热套到这个实例上（面板保存配置后不必重载插件）。

        只换参数与提示词，不动缓存：同一张图已经付过费，改个动作策略没必要重跑。

        Args:
            settings: 已经过 :meth:`Settings.from_config` 收敛的配置快照。
        """
        self._enabled = bool(settings.llm_enable)
        self._provider_id = str(settings.llm_provider_id or "").strip()
        self._prompt = str(settings.llm_prompt or "").strip() or DEFAULT_LLM_SYSTEM_PROMPT
        criteria = parse_llm_criteria(settings.llm_criteria)
        self._criteria = criteria
        self._valid_keys = {item.key for item in criteria}
        self._policy = {item.key: item.action for item in criteria}
        self._timeout = max(
            LLM_TIMEOUT_RANGE[0], min(LLM_TIMEOUT_RANGE[1], int(settings.llm_timeout))
        )
        self._max_images = max(0, min(LLM_MAX_IMAGES_LIMIT, int(settings.llm_max_images)))
        self._fail_action = (
            settings.llm_fail_action
            if settings.llm_fail_action in LLM_FAIL_ACTIONS
            else DEFAULT_LLM_FAIL_ACTION
        )
        self._notice = bool(settings.llm_notice)
        self._prompt = build_prompt(criteria, self._prompt)
        logger.info(
            f"[{PLUGIN_NAME}] 模型审查配置：{'开' if self._enabled else '关'}｜"
            f"提供商 {self._provider_id or '当前会话默认'}｜超时 {self._timeout}s｜"
            f"跑不成时 {_fail_action_label(self._fail_action)}"
        )

    # ---- 审查 ----

    async def resolve_provider(self) -> Any | None:
        """按当前配置找 provider；找不到返回 ``None``（面板用它判断能不能试跑）。"""
        try:
            provider = self._provider_resolver(self._provider_id or None)
            if inspect.isawaitable(provider):
                provider = await provider
        except Exception as exc:  # 解析 provider 失败不该把发送链路带崩
            logger.warning(f"[{PLUGIN_NAME}] 模型审查取提供商失败: {exc}")
            return None
        if provider is None:
            return None
        self._last_provider = provider_meta(provider)
        return provider

    async def review(self, path: Path, *, umo: str | None = None) -> LLMVerdict:
        """审查一张图。**任何情况都不向外抛异常**：跑不成就回 ``failed=True``。

        Args:
            path: 图片文件路径（原始图，不是任何打码产物）。
            umo: 会话来源，只用于日志定位；审查本身不写进任何会话历史。

        Returns:
            LLMVerdict: 成功时带事项/严重度/理由，失败时 ``failed=True`` + 中文 ``error``。
        """
        started = time.perf_counter()
        self._last_umo = str(umo or "")

        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            self.stats.reviewed += 1
            self.stats.failed += 1
            logger.warning(f"[{PLUGIN_NAME}] 模型审查读图失败: {exc}")
            return _failed_verdict("读不到待审图片，详情看 AstrBot 日志")

        key = hashlib.sha256(data).hexdigest()
        cached = self._cache_get(key)
        if cached is not None:
            self.stats.reviewed += 1
            self.stats.cached += 1
            logger.debug(f"[{PLUGIN_NAME}] 模型审查命中缓存（{key[:12]}）")
            return replace(cached, cached=True, cost_ms=0)

        provider = await self.resolve_provider()
        if provider is None:
            self.stats.reviewed += 1
            self.stats.failed += 1
            error = "没有可用的多模态模型（检查「模型审查」页选择的提供商）"
            logger.warning(f"[{PLUGIN_NAME}] 模型审查没跑成：{error}")
            return _failed_verdict(error)

        text, error = await self._chat(provider, Path(path))
        self.stats.reviewed += 1
        if error:
            self.stats.failed += 1
            logger.warning(f"[{PLUGIN_NAME}] 模型审查没跑成：{error}")
            return _failed_verdict(error)

        verdict = parse_verdict(text, self._valid_keys)
        verdict.cost_ms = int(round((time.perf_counter() - started) * 1000))
        if verdict.failed:
            self.stats.failed += 1
            logger.warning(
                f"[{PLUGIN_NAME}] 模型审查结论解析失败：{verdict.error}｜"
                f"原始返回（截断）：{verdict.raw[:200]}"
            )
            return verdict

        action = decision_for(verdict, self._policy)
        if action == "block":
            self.stats.blocked += 1
        elif action == "blur":
            self.stats.blurred += 1
        else:
            self.stats.passed += 1
        self._cache_put(key, verdict)
        logger.info(
            f"[{PLUGIN_NAME}] 模型审查："
            f"{'违规 ' + '、'.join(verdict.categories) if verdict.violation else '无违规'}"
            f"｜{verdict.severity}｜置信 {verdict.confidence:.2f}｜{verdict.cost_ms}ms"
            f"｜按「{action}」处理{f'（{self._last_umo}）' if self._last_umo else ''}"
        )
        return verdict

    async def _chat(self, provider: Any, path: Path) -> tuple[str, str]:
        """调一次 ``text_chat``；返回 ``(正文, 中文错误)``。超时与异常都在这里收口。"""
        chat = getattr(provider, "text_chat", None)
        if not callable(chat):
            return "", "所选的提供商不支持文本对话（拿不到 text_chat）"
        params: dict[str, Any] = {
            "prompt": self._prompt,
            # 本地路径走 MediaResolver 转 data URL：不依赖协议端能不能读本机文件
            "image_urls": [str(path)],
            "system_prompt": DEFAULT_LLM_SYSTEM_PROMPT,
            # 明确给空：审查对话不写进任何用户会话历史（也不传 session_id）
            "contexts": [],
        }
        try:
            response = await asyncio.wait_for(chat(**params), timeout=float(self._timeout))
        except asyncio.TimeoutError:
            return "", f"审查超时（>{self._timeout} 秒）"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 网络/鉴权/模型不支持图片都会落到这里
            detail = _single_line(exc, 120) or type(exc).__name__
            return "", f"审查调用失败：{detail}"
        return str(getattr(response, "completion_text", "") or ""), ""

    # ---- 缓存 ----

    def _cache_ttl(self) -> int:
        source = self._cache_ttl_source
        if callable(source):
            try:
                return max(0, int(source()))
            except Exception as exc:
                logger.debug(f"[{PLUGIN_NAME}] 读缓存时长失败，按默认值: {exc}")
                return DEFAULT_LLM_CACHE_TTL
        if source is not None:
            return max(0, int(source))
        try:
            return max(0, int(self._settings_getter().llm_cache_ttl))
        except Exception:
            return DEFAULT_LLM_CACHE_TTL

    def _cache_get(self, key: str) -> LLMVerdict | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        written, verdict = entry
        if self._cache_ttl() <= 0 or time.monotonic() - written > self._cache_ttl():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return verdict

    def _cache_put(self, key: str, verdict: LLMVerdict) -> None:
        if self._cache_ttl() <= 0:
            return
        self._cache[key] = (time.monotonic(), verdict)
        self._cache.move_to_end(key)
        while len(self._cache) > LLM_CACHE_SIZE:
            self._cache.popitem(last=False)


__all__ = [
    "LLMReviewer",
    "LLMVerdict",
    "ReviewStats",
    "build_prompt",
    "decision_for",
    "parse_verdict",
    "provider_meta",
]
