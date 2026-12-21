"""插件间服务（image-guard）的实现：把本地检测 / 打码 / 模型审查暴露给其它插件。

底层能力本来就是分开的（检测给框、打码按框糊、模型审查给事项），这里把它们按同一套规则
包装成四个 async 方法：

- :meth:`ImageGuardServiceImpl.detect` —— 只跑本地 NSFW 检测；
- :meth:`ImageGuardServiceImpl.censor` —— 只按给定框（或整张）打码；
- :meth:`ImageGuardServiceImpl.review` —— 只跑多模态模型审查；
- :meth:`ImageGuardServiceImpl.moderate` —— 审核 + 按检出打码一条龙（与发送链路同一套判定）。

几条硬约束（与发送链路一致）：

- **只读不改原图**：所有打码都在数据目录 ``temp/service/`` 的副本上做，产物留 TTL 给调用方取用；
- **失败要确定性**：``moderate`` 的失败分支按插件配置的 ``fail_mode`` / ``llm.fail_action`` 兜底，
  不静默放行也不抛异常给调用方；
- 返回值只用可序列化的基础类型（字符串、数字、布尔、None、列表、字符串键字典）。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import cast

from PIL import Image as PilImage
from astrbot.api import logger

from ..domain.config import Settings
from ..domain.constants import (
    CENSOR_BLOCK_RANGE,
    CENSOR_PADDING_RANGE,
    CENSOR_STYLES,
    NSFW_THRESHOLD_RANGE,
    PLUGIN_NAME,
    SEND_GUARD_FILE_TTL,
)
from ..service_protocol import (
    CensorResult,
    DetectResult,
    DetectionItem,
    ImageGuardService,
    ModerateResult,
    ReviewResult,
)
from .llm_review import LLMReviewer, LLMVerdict, decision_for
from .nsfw import Detector, NsfwScore, censor_cover, censor_full_image
from .send_guard import resolve_image_bytes

# 常见图片格式魔数 → 落盘后缀（与发送链路一致，协议端/调用方按后缀认图片）
_SUFFIX_BY_MAGIC = (
    (b"\xff\xd8", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"BM", ".bmp"),
)


def _suffix_for(data: bytes) -> str:
    for magic, suffix in _SUFFIX_BY_MAGIC:
        if data.startswith(magic):
            return suffix
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _clamp_int(value: object, low: int, high: int, fallback: int) -> int:
    try:
        number = int(value) if value is not None else fallback
    except (TypeError, ValueError):
        number = fallback
    return max(low, min(high, number))


def _clamp_float(value: object, low: float, high: float, fallback: float) -> float:
    try:
        number = float(value) if value is not None else fallback
    except (TypeError, ValueError):
        number = fallback
    return max(low, min(high, number))


def _clean_boxes(boxes: object) -> list[tuple[float, float, float, float]]:
    """只保留「四个有限数」的框，脏数据静默丢掉（调用方不可信）。"""
    if not isinstance(boxes, (list, tuple)):
        return []
    out: list[tuple[float, float, float, float]] = []
    for raw in boxes:
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            continue
        try:
            x1, y1, x2, y2 = (float(value) for value in raw)
        except (TypeError, ValueError):
            continue
        if not all(value == value and abs(value) != float("inf") for value in (x1, y1, x2, y2)):
            continue
        out.append((x1, y1, x2, y2))
    return out


def _image_size(path: Path) -> tuple[int, int]:
    with PilImage.open(path) as image:
        return int(image.width), int(image.height)


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


class ImageGuardServiceImpl(ImageGuardService):
    """``image-guard`` 服务的实现。

    Args:
        settings_getter: 取当前配置快照（热更新后立即生效）。
        detector_getter: 取当前检测器；未就绪时是 ``NullDetector``（``model_path`` 为 None）。
        reviewer: 模型审查对象（与发送链路共用同一套缓存与策略）。
        temp_root: 插件数据目录的 ``temp/`` 根；产物写在 ``temp/service/`` 下。
        trust: 登记「已审核」的回调（传路径或 sha256）；``moderate`` 的结论会登记进去，
            调用方把结果图交给发送链路时不再重复审核（出图审核总开关同时开着时）。
    """

    def __init__(
        self,
        *,
        settings_getter: Callable[[], Settings],
        detector_getter: Callable[[], Detector],
        reviewer: LLMReviewer,
        temp_root: Path,
        trust: Callable[[str], None] | None = None,
    ) -> None:
        self._settings_getter = settings_getter
        self._detector_getter = detector_getter
        self._reviewer = reviewer
        self._dir = Path(temp_root) / "service"
        self._trust = trust

    # ---- 公共工具 ----

    def _settings(self) -> Settings:
        return self._settings_getter()

    async def _read_image(self, image: str) -> tuple[bytes, str]:
        """把图片引用解成二进制；失败返回 ``(b"", 中文原因)``。"""
        ref = str(image or "").strip()
        if not ref:
            return b"", "image 为空：需要本地路径 / file:// / http(s):// 或 base64:// 图片引用"
        try:
            data = await resolve_image_bytes(ref, timeout=float(self._settings().timeout))
        except Exception as exc:  # 取图不该把调用方拖崩
            logger.warning(f"[{PLUGIN_NAME}] 服务取图异常 {ref[:80]}: {exc}")
            return b"", "取图失败，详情看 AstrBot 日志"
        if not data:
            return b"", "取不到图片内容（路径不存在、下载失败或不是图片）"
        return data, ""

    def _write_temp(self, data: bytes, *, tag: str = "") -> Path:
        """落一份临时副本（原图一个字节都不动）。"""
        self._dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()[:16]
        suffix = _suffix_for(data)
        name = f"{digest}-{tag}{suffix}" if tag else f"{digest}{suffix}"
        path = self._dir / name
        path.write_bytes(data)
        return path

    def _cleanup(self) -> None:
        """清掉 TTL 过期的产物：调用方取图可能是异步的，产物必须留够时间。"""
        now = time.time()
        if not self._dir.is_dir():
            return
        for path in self._dir.iterdir():
            try:
                if path.is_file() and now - path.stat().st_mtime > SEND_GUARD_FILE_TTL:
                    path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"[{PLUGIN_NAME}] 服务清理过期产物失败 {path.name}: {exc}")

    def _censor_params(
        self,
        settings: Settings,
        *,
        style: str | None,
        block: int | None,
        padding: int | None,
        full_area: float | None,
    ) -> tuple[str, int, int, float]:
        style_value = style if style in CENSOR_STYLES else settings.censor_style
        block_value = _clamp_int(
            block, CENSOR_BLOCK_RANGE[0], CENSOR_BLOCK_RANGE[1], settings.censor_block
        )
        padding_value = _clamp_int(
            padding, CENSOR_PADDING_RANGE[0], CENSOR_PADDING_RANGE[1], settings.censor_padding
        )
        full_area_value = _clamp_float(
            full_area, 0.0, 1.0, settings.censor_full_area
        )
        return style_value, block_value, padding_value, full_area_value

    async def _analyze(
        self, source: Path, threshold: float
    ) -> tuple[NsfwScore | None, str]:
        """线程里跑一次本地检测；失败返回 ``(None, 中文原因)``。"""
        detector = self._detector_getter()
        if detector is None or detector.model_path is None:
            return None, "检测权重未就位：先在出图审核面板下载模型，或把 .onnx 放进插件 models 目录"
        try:
            score = await asyncio.to_thread(detector.analyze, source, threshold=threshold)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 服务检测失败: {exc}")
            return None, f"检测失败：{exc}"
        if score.failed:
            return None, "检测没跑起来（缺 onnxruntime 或推理失败），详情看 AstrBot 日志"
        return score, ""

    @staticmethod
    def _review_dict(verdict: LLMVerdict, action: str) -> ReviewResult:
        return ReviewResult(
            ok=not verdict.failed,
            error=verdict.error if verdict.failed else "",
            violation=bool(verdict.violation),
            categories=[str(item) for item in verdict.categories],
            severity=str(verdict.severity),
            reason=str(verdict.reason),
            confidence=round(float(verdict.confidence), 4),
            action=action,
            cached=bool(verdict.cached),
            cost_ms=int(verdict.cost_ms or 0),
        )

    async def _censor_to_file(
        self,
        data: bytes,
        *,
        boxes: list[tuple[float, float, float, float]],
        full: bool,
        style: str,
        block: int,
        padding: int,
        full_area: float,
    ) -> tuple[str, bool, float, str]:
        """打码并落到临时产物：返回 ``(产物路径, 是否改动, 覆盖率, 错误)``。"""
        product = self._write_temp(data, tag=uuid.uuid4().hex[:6])
        try:
            if full:
                await asyncio.to_thread(censor_full_image, product, style=style, block=block)
                changed, coverage = True, 1.0
            else:
                changed, coverage = await asyncio.to_thread(
                    censor_cover,
                    product,
                    boxes,
                    style=style,
                    block=block,
                    padding=padding,
                    full_area=full_area,
                )
        except Exception as exc:
            product.unlink(missing_ok=True)
            logger.warning(f"[{PLUGIN_NAME}] 服务打码失败: {exc}")
            return "", False, 0.0, f"打码失败：{exc}"
        if not changed:
            product.unlink(missing_ok=True)
            return "", False, float(coverage), ""
        self._cleanup()
        return str(product), True, float(coverage), ""

    # ---- 服务方法 ----

    async def detect(self, image: str, *, threshold: float | None = None) -> DetectResult:
        started = time.perf_counter()
        empty: DetectResult = {
            "ok": False,
            "error": "",
            "width": 0,
            "height": 0,
            "score": 0.0,
            "coverage": 0.0,
            "boxes": [],
            "labels": [],
            "detections": [],
            "cost_ms": 0.0,
        }
        data, error = await self._read_image(image)
        if error:
            return {**empty, "error": error, "cost_ms": _ms(started)}

        settings = self._settings()
        conf = _clamp_float(
            threshold,
            NSFW_THRESHOLD_RANGE[0],
            NSFW_THRESHOLD_RANGE[1],
            settings.model_threshold,
        )
        source = self._write_temp(data)
        try:
            try:
                width, height = await asyncio.to_thread(_image_size, source)
            except Exception as exc:
                return {
                    **empty,
                    "error": f"读不出图片尺寸（不是有效图片）：{exc}",
                    "cost_ms": _ms(started),
                }
            score, error = await self._analyze(source, conf)
        finally:
            source.unlink(missing_ok=True)
        if score is None:
            return {
                **empty,
                "error": error,
                "width": width,
                "height": height,
                "cost_ms": _ms(started),
            }

        boxes = [[round(float(value), 1) for value in box] for box in score.boxes]
        detections: list[DetectionItem] = [
            {
                "label": str(item.label),
                "confidence": round(float(item.confidence), 4),
                "box": [round(float(value), 1) for value in item.box],
            }
            for item in score.detections
        ]
        return {
            "ok": True,
            "error": "",
            "width": width,
            "height": height,
            "score": float(score.value),
            "coverage": round(float(score.coverage), 4),
            "boxes": boxes,
            "labels": [str(label) for label in score.labels],
            "detections": detections,
            "cost_ms": _ms(started),
        }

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
        started = time.perf_counter()

        def result(**fields: object) -> CensorResult:
            base: CensorResult = {
                "ok": False,
                "error": "",
                "changed": False,
                "full": False,
                "path": "",
                "bytes": 0,
                "coverage": 0.0,
                "cost_ms": _ms(started),
            }
            return cast(CensorResult, {**base, **fields})

        data, error = await self._read_image(image)
        if error:
            return result(error=error)

        clean_boxes = _clean_boxes(boxes)
        if not full and not clean_boxes:
            return result(error="没有提供有效的打码框：传 boxes（原图像素框）或 full=True 整张打码")

        settings = self._settings()
        style_value, block_value, padding_value, full_area_value = self._censor_params(
            settings, style=style, block=block, padding=padding, full_area=full_area
        )
        path, changed, coverage, error = await self._censor_to_file(
            data,
            boxes=clean_boxes,
            full=full,
            style=style_value,
            block=block_value,
            padding=padding_value,
            full_area=full_area_value,
        )
        if error:
            return result(error=error, coverage=round(coverage, 4))
        full_hit = bool(
            full or (changed and full_area_value > 0 and coverage >= full_area_value)
        )
        return result(
            ok=True,
            changed=changed,
            full=full_hit,
            path=path,
            bytes=_file_size(Path(path)) if path else 0,
            coverage=round(coverage, 4),
        )

    async def review(self, image: str) -> ReviewResult:
        started = time.perf_counter()
        data, error = await self._read_image(image)
        if error:
            return {
                "ok": False,
                "error": error,
                "violation": False,
                "categories": [],
                "severity": "",
                "reason": "",
                "confidence": 0.0,
                "action": "",
                "cached": False,
                "cost_ms": int(_ms(started)),
            }
        source = self._write_temp(data)
        try:
            verdict = await self._reviewer.review(source)
        finally:
            source.unlink(missing_ok=True)
        action = "pass" if verdict.failed else decision_for(verdict, self._reviewer.policy)
        result = self._review_dict(verdict, action)
        if not result["cost_ms"]:
            result["cost_ms"] = int(_ms(started))
        if verdict.failed:
            result["action"] = ""
        return result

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
        """审核 + 按检出打码：与出图审核发送链路同一套判定（契约见 service_protocol）。"""
        result = await self._moderate_impl(
            image,
            use_llm=use_llm,
            style=style,
            block=block,
            padding=padding,
            full_area=full_area,
            threshold=threshold,
        )
        await self._remember_moderated(result)
        return result

    async def _moderate_impl(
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
        started = time.perf_counter()
        settings = self._settings()

        def result(**fields: object) -> ModerateResult:
            base: ModerateResult = {
                "ok": False,
                "error": "",
                "action": "block",
                "path": "",
                "censored": False,
                "full": False,
                "score": 0.0,
                "coverage": 0.0,
                "boxes": [],
                "labels": [],
                "review": None,
                "cost_ms": _ms(started),
            }
            return cast(ModerateResult, {**base, **fields})

        data, error = await self._read_image(image)
        if error:
            # 取不到图：可按 fail_mode=pass 放行，否则拦下（blur 没有图可糊，等同 drop）
            if settings.fail_mode == "pass":
                return result(error=error, action="pass", path=str(image))
            return result(error=error)

        style_value, block_value, padding_value, full_area_value = self._censor_params(
            settings, style=style, block=block, padding=padding, full_area=full_area
        )
        conf = _clamp_float(
            threshold,
            NSFW_THRESHOLD_RANGE[0],
            NSFW_THRESHOLD_RANGE[1],
            settings.model_threshold,
        )
        source = self._write_temp(data)
        try:
            # ---- 第一道闸：模型审查（与发送链路一致，看的是打码前原图）----
            review_result: ReviewResult | None = None
            if use_llm and settings.llm_enable:
                verdict = await self._reviewer.review(source)
                action = "pass" if verdict.failed else decision_for(verdict, self._reviewer.policy)
                review_result = self._review_dict(verdict, action)
                if verdict.failed:
                    mode = settings.llm_fail_action
                    if mode == "drop":
                        return result(error=verdict.error, review=review_result)
                    if mode == "blur":
                        path, changed, coverage, error = await self._censor_to_file(
                            data,
                            boxes=[],
                            full=True,
                            style=style_value,
                            block=block_value,
                            padding=padding_value,
                            full_area=full_area_value,
                        )
                        if changed:
                            return result(
                                ok=False,
                                error=verdict.error,
                                action="censor",
                                path=path,
                                censored=True,
                                full=True,
                                coverage=round(coverage, 4),
                                review=review_result,
                            )
                        return result(
                            error=error or verdict.error, review=review_result
                        )
                    if mode == "pass":
                        return result(
                            ok=False,
                            error=verdict.error,
                            action="pass",
                            path=str(image),
                            review=review_result,
                        )
                    # mode == "local"：继续走本地检测
                else:
                    if action == "block":
                        return result(ok=True, review=review_result)
                    if action == "blur":
                        path, changed, coverage, error = await self._censor_to_file(
                            data,
                            boxes=[],
                            full=True,
                            style=style_value,
                            block=block_value,
                            padding=padding_value,
                            full_area=full_area_value,
                        )
                        if changed:
                            return result(
                                ok=True,
                                action="censor",
                                path=path,
                                censored=True,
                                full=True,
                                coverage=round(coverage, 4),
                                review=review_result,
                            )
                        return result(error=error or "模型审查判违规，但整张打码失败", review=review_result)
                    # action == "pass"：继续走本地检测

            if not settings.model_enable:
                # 本地模型检测开关关了：大模型检测放行（或没开）就是放行
                return result(
                    ok=True, action="pass", path=str(image), review=review_result
                )

            # ---- 第二道闸：本地检测 + 按检出打码 ----
            score, error = await self._analyze(source, conf)
            if score is None:
                mode = settings.fail_mode
                if mode == "blur":
                    path, changed, coverage, censor_error = await self._censor_to_file(
                        data,
                        boxes=[],
                        full=True,
                        style=style_value,
                        block=block_value,
                        padding=padding_value,
                        full_area=full_area_value,
                    )
                    if changed:
                        return result(
                            ok=False,
                            error=error,
                            action="censor",
                            path=path,
                            censored=True,
                            full=True,
                            coverage=round(coverage, 4),
                            review=review_result,
                        )
                    return result(error=censor_error or error, review=review_result)
                if mode == "pass":
                    return result(
                        ok=False, error=error, action="pass", path=str(image), review=review_result
                    )
                return result(error=error, review=review_result)

            boxes: list[tuple[float, float, float, float]] = list(score.boxes)
            label_boxes = [[round(float(value), 1) for value in box] for box in boxes]
            base_extra = {
                "score": float(score.value),
                "coverage": round(float(score.coverage), 4),
                "boxes": label_boxes,
                "labels": [str(label) for label in score.labels],
                "review": review_result,
            }
            if not boxes:
                return result(ok=True, action="pass", path=str(image), **base_extra)

            path, changed, coverage, error = await self._censor_to_file(
                data,
                boxes=boxes,
                full=False,
                style=style_value,
                block=block_value,
                padding=padding_value,
                full_area=full_area_value,
            )
            if error:
                return result(error=error, **base_extra)
            if not changed:
                return result(ok=True, action="pass", path=str(image), **base_extra)
            full_hit = bool(full_area_value > 0 and coverage >= full_area_value)
            return result(
                ok=True,
                action="censor",
                path=path,
                censored=True,
                full=full_hit,
                **base_extra,
            )
        finally:
            source.unlink(missing_ok=True)

    async def _remember_moderated(self, result: ModerateResult) -> None:
        """把 ``moderate`` 的结论登记成「已审核」。

        调用方把 ``moderate`` 给的原图（``pass``）或打码产物（``censor``）交给发送链路时，
        出图审核的发送入口会直接放行，不再审第二遍——不然同一张图要跑两轮检测 / 模型审查。
        """
        trust = self._trust
        if trust is None:
            return
        if str(result.get("action") or "") not in ("pass", "censor"):
            return
        path = str(result.get("path") or "").strip()
        if not path:
            return
        trust(path)
        try:
            data = await resolve_image_bytes(path, timeout=float(self._settings().timeout))
        except Exception as exc:  # 登记不了不影响本次结果
            logger.debug(f"[{PLUGIN_NAME}] 服务结果登记已审核时读图失败: {exc}")
            return
        if data:
            trust(hashlib.sha256(data).hexdigest())


__all__ = ["ImageGuardServiceImpl"]
