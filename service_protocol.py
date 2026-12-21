"""出图审核对外提供的插件服务契约（AstrBot >= 4.30.4）。

其它插件通过 AstrBot 的插件服务接口调用本插件的审核与打码能力：

    service = await ctx.service.require(
        plugin_id="xtsat/astrbot_plugin_image_guard",
        service_id="image-guard",
    )
    result = await service.moderate("/path/to/image.jpg")

硬约束（详见 agent-docs/plugin-services.md）：

- 契约是公开 API：服务 ID 与方法签名一经发布，同一主版本内只增不改；
- 参数与返回值都是可序列化的基础类型（字符串、数字、布尔、None、列表、字符串键字典）；
- 图片引用 ``image`` 支持：本地路径、``file://``、``http(s)://``、``base64://<base64>``。

四组能力彼此独立，也可以组合使用：``detect`` 只检测、``censor`` 只打码、
``review`` 只做模型审查、``moderate`` 是「审核 + 按检出打码」一条龙（与发送链路同一套判定）。
"""

from __future__ import annotations

from typing import Protocol, TypedDict

from astrbot.api.star import service_contract

# 图片引用格式：本地路径 / file:// / http(s):// / base64://<base64>
IMAGE_REF_DOC = "local path, file://, http(s):// or base64://<base64>"


class DetectionItem(TypedDict):
    """一处检出：部位名、置信度与原图像素框。"""

    label: str
    confidence: float
    box: list[float]


class DetectResult(TypedDict):
    """本地 NSFW 检测结果（不修改图片）。"""

    ok: bool
    error: str
    width: int
    height: int
    score: float
    coverage: float
    boxes: list[list[float]]
    labels: list[str]
    detections: list[DetectionItem]
    cost_ms: float


class CensorResult(TypedDict):
    """打码结果：产物落在提供方数据目录里（按 TTL 自动清理），原图不动。"""

    ok: bool
    error: str
    changed: bool
    full: bool
    path: str
    bytes: int
    coverage: float
    cost_ms: float


class ReviewResult(TypedDict):
    """多模态模型审查结果；``ok=False`` 表示审查没跑成（failed）。"""

    ok: bool
    error: str
    violation: bool
    categories: list[str]
    severity: str
    reason: str
    confidence: float
    action: str
    cached: bool
    cost_ms: int


class ModerateResult(TypedDict):
    """审核 + 按检出打码的结果（与出图审核发送链路同一套判定）。"""

    ok: bool
    error: str
    action: str
    path: str
    censored: bool
    full: bool
    score: float
    coverage: float
    boxes: list[list[float]]
    labels: list[str]
    review: ReviewResult | None
    cost_ms: float


@service_contract("image-guard")
class ImageGuardService(Protocol):
    """图片审核与打码服务（提供方 astrbot_plugin_image_guard）。

    服务 ID 为 ``image-guard``，插件 ID 为 ``xtsat/astrbot_plugin_image_guard``。
    所有方法都不向调用方抛异常：失败写进返回值的 ``ok`` / ``error``，需要时按插件配置兜底。
    """

    async def detect(self, image: str, *, threshold: float | None = None) -> DetectResult:
        """只做本地 NSFW 检测，不改图。

        Args:
            image: 图片引用（本地路径 / file:// / http(s):// / base64://）。
            threshold: 置信度阈值；None 用插件当前配置。

        Returns:
            DetectResult: ``ok=False`` 时 ``error`` 给中文原因（取不到图 / 权重未就位 / 推理失败）。
        """

    async def censor(
        self,
        image: str,
        *,
        boxes: list[list[float]] | None = None,
        full: bool = False,
        style: str | None = None,
        block: int | None = None,
        padding: int | None = None,
        full_area: float | None = None,
    ) -> CensorResult:
        """按给定框（或整张）打码，产物另存一份，原图不动。

        Args:
            image: 图片引用（本地路径 / file:// / http(s):// / base64://）。
            boxes: 原图像素框 ``[[x1, y1, x2, y2], ...]``；``full=True`` 时忽略。
            full: 整张打码（不依赖检测结果）。
            style: 打码样式 ``mosaic`` / ``blur`` / ``bar``；None 用插件当前配置。
            block: 马赛克块大小；None 用插件当前配置。
            padding: 打码框外扩像素；None 用插件当前配置。
            full_area: 检出并集达到该比例就整张糊；None 用插件当前配置。

        Returns:
            CensorResult: ``path`` 是打码产物路径（``changed=False`` 时为空串）。
        """

    async def review(self, image: str) -> ReviewResult:
        """只做多模态模型审查（不看本地检测）。

        需要插件里配置了可用的多模态模型服务商；没配或模型不支持图像时返回 ``ok=False``。
        """
        ...

    async def moderate(
        self,
        image: str,
        *,
        use_llm: bool = True,
        style: str | None = None,
        block: int | None = None,
        padding: int | None = None,
        full_area: float | None = None,
        threshold: float | None = None,
    ) -> ModerateResult:
        """审核 + 按检出打码：与出图审核发送链路同一套判定。

        先按插件配置走可选的模型审查，再走本地检测；命中就按检出部位局部打码（面积超过
        阈值则整张糊）。检测不可用时按插件的「审核失败时」策略兜底。

        Args:
            image: 图片引用（本地路径 / file:// / http(s):// / base64://）。
            use_llm: 是否允许走模型审查（插件没开模型审查时自动跳过）。
            style / block / padding / full_area: None 用插件当前配置。
            threshold: 本地检测阈值；None 用插件当前配置。

        Returns:
            ModerateResult: ``action`` 为 ``pass``（原图照发，``path`` 是传入的 image 引用）/
            ``censor``（已打码，``path`` 是产物路径）/ ``block``（不要发，``path`` 为空串）。
            ``pass`` 的原图与 ``censor`` 的产物会登记为已审核：交给发送链路时不会再被
            出图审核重复处理。
        """
        ...


__all__ = [
    "CensorResult",
    "DetectResult",
    "DetectionItem",
    "ImageGuardService",
    "ModerateResult",
    "ReviewResult",
]
