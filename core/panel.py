"""插件面板（出图审核面板）的业务逻辑：暂存上传的图，按页面传来的参数跑评分与打码。

面板是**测试工具**，与「出图审核」总开关无关：审核关着、``guard`` 为 ``None`` 时，首屏
元信息、状态页与打码测试照样能用——页面只关心两件事，「这张图现在几分」和「按这组参数
糊完长什么样」。

链路做得很薄：图片进一个有上限的临时暂存表，评分与打码**复用 :mod:`core.nsfw` 的真实实现**
（和发送链路上跑的是同一套检测器与打码函数），推理与读写盘一律丢线程里跑，不阻塞事件循环。

页面侧的检测参数（档位、阈值、输入尺寸）由请求携带：测试页存在的意义就是拿不同参数去试，
所以这些不读也不写插件配置。只有「设置」页会写回配置，且必须经由主类注入的
``settings_saver``（面板自己不碰 AstrBot 的配置对象，也就不需要知道它长什么样）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import platform
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from PIL import Image
from astrbot.api import logger

from ..domain.config import Settings
from ..domain.constants import (
    CENSOR_BLOCK_RANGE,
    CENSOR_PADDING_RANGE,
    CENSOR_STYLE_LABELS,
    CENSOR_STYLES,
    DEFAULT_CENSOR_STYLE,
    LLM_CATEGORIES,
    LLM_FAIL_ACTION_LABELS,
    LLM_FAIL_ACTIONS,
    DEFAULT_LLM_FAIL_ACTION,
    LLM_REVIEW_ACTION_LABELS,
    LLM_REVIEW_ACTIONS,
    MAX_CENSOR_BOXES,
    NSFW_MIN_MODEL_BYTES,
    NSFW_MODEL_PRESETS,
    NSFW_MODEL_PRESET_ORDER,
    NSFW_THRESHOLD_RANGE,
    PANEL_IMGSZ_CHOICES,
    PANEL_MAX_CENSORED_PER_IMAGE,
    PANEL_MAX_IMAGES,
    PANEL_MAX_UPLOAD_BYTES,
    PANEL_MODEL_UPLOAD_MAX_BYTES,
    PANEL_PREVIEW_MAX_BYTES,
    PANEL_TEMP_TTL,
    PLUGIN_NAME,
    SEND_GUARD_FAIL_MODE_LABELS,
    SEND_GUARD_FAIL_MODES,
)
from ..domain.errors import PanelError
from .channels import collect_channels
from .llm_review import LLMReviewer, decision_for, provider_meta
from .nsfw import ModelWeights, censor_cover, onnxruntime_installed

if TYPE_CHECKING:
    from ..domain.constants import NsfwModelPreset
    from .nsfw import Detector, NsfwScore
    from .send_guard import ImageSendGuard
    from .send_hooks import OutgoingSendHooks

# 面板只认这几种图片后缀：写回磁盘、给协议端或浏览器都得是它认识的名字
_IMAGE_SUFFIXES: Final = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
# 上传的文件名常常没有后缀或是 blob，按 PIL 认出来的真实格式兜底
_SUFFIX_BY_FORMAT: Final = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "MPO": ".jpg",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
}
# 可以直接当 data URL 的 MIME；其它格式（bmp 之类）一律重编码成 JPEG 再预览
_MIME_BY_SUFFIX: Final = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
# 权重下载进度靠盯 .part 文件大小估算（ModelWeights 只记日志，没有回调口子）
_DOWNLOAD_POLL_INTERVAL: Final = 0.5
# 上传权重的暂存名只允许 32 位小写十六进制，杜绝把 upload_id 拼成路径
_UPLOAD_ID_RE: Final = re.compile(r"[0-9a-f]{32}")
# HTTP 200 也可能返回错误页；ONNX 是 protobuf 没有通用魔数，只能看开头像不像 HTML
_HTML_HEADS: Final = (b"<!", b"<h", b"<?")

# 「这个键在配置里不存在」的哨兵：缺键才退回 schema 默认值，值本身是 None 时也算有值
_MISSING: Final = object()

_SCHEMA_PATH: Final = Path(__file__).resolve().parent.parent / "_conf_schema.json"


@dataclass(slots=True)
class PanelImage:
    """一张上传到面板的图：落成的临时文件 + 原始尺寸 + 打码产物历史。"""

    id: str
    path: Path
    width: int
    height: int
    size: int
    created: float
    # 每次打码都另存一份，最多留 PANEL_MAX_CENSORED_PER_IMAGE 份，队尾是最新的
    censored: list[Path] = field(default_factory=list)
    censored_style: str = ""
    # 单调递增的产物序号：文件名 <id>-c<n> 里的 n，删旧产物也不会撞名
    censor_count: int = 0


class PanelService:
    """把插件的检测器与打码函数包成面板能用的动作。

    Args:
        temp_root: 插件数据目录下的 ``temp/``，面板自己在里面开 ``panel/``。
        models_dir: 权重目录（与发送链路共用，插件数据目录下的 ``models/``）。
        weights: 当前生效的权重对象，只用来读「配置里现在是哪个档位」。
        guard: 运行时审核对象；关闭审核时为 ``None``，面板照样工作。
        hooks: 发送入口接管对象，只读 enabled/entries 一类的状态。
        settings_getter: 取当前配置快照（强类型，已收敛过脏值）。
        settings_saver: 把 ``{"组.键": 值}`` 落盘 + 热应用，返回 ``{"reloaded", "message"}``。
        detector_factory: ``(preset, threshold, imgsz) -> Detector``，每次评分都新建一个，
            这样页面才能在同一张图上切档位/阈值/输入尺寸。
        plugin_meta: 面板顶栏要展示的插件信息（name / display_name / version）。
        config_getter: 取插件配置原对象（读当前值用）；``settings_saver`` 的宿主对象读不到时
            退回 schema 默认值。
    """

    def __init__(
        self,
        temp_root: Path,
        models_dir: Path,
        *,
        weights: ModelWeights,
        guard: ImageSendGuard | None,
        hooks: OutgoingSendHooks | None,
        settings_getter: Callable[[], Settings],
        settings_saver: Callable[[dict[str, Any]], dict[str, Any]],
        detector_factory: Callable[[str, float, int], Detector],
        plugin_meta: Mapping[str, Any],
        config_getter: Callable[[], Mapping[str, Any]] | None = None,
        reviewer: LLMReviewer | None = None,
        providers_getter: Callable[[], Any] | None = None,
        platforms_getter: Callable[[], Any] | None = None,
        runtime_config_getter: Callable[[], Any] | None = None,
    ) -> None:
        self._temp_dir = Path(temp_root) / "panel"
        self._models_dir = Path(models_dir)
        self._weights = weights
        self._guard = guard
        self._hooks = hooks
        self._settings_getter = settings_getter
        self._settings_saver = settings_saver
        self._detector_factory = detector_factory
        self._plugin_meta = dict(plugin_meta or {})
        self._config_getter = config_getter
        # 模型审查：主类在 __init__ 末尾 set_reviewer 接上；表单里的提供商清单靠注入的 callable
        # （面板不 import context 类型，也不知道 provider 长什么样）
        self._reviewer = reviewer
        self._providers_getter = providers_getter
        # 「发送渠道」页要看当前加载的平台实例与 AstrBot 的流式开关；同样只注入 callable
        self._platforms_getter = platforms_getter
        self._runtime_config_getter = runtime_config_getter
        # 暂存表：OrderedDict 的头部就是「最久没用过」的那张，满了先淘汰它
        self._images: OrderedDict[str, PanelImage] = OrderedDict()
        self._images_lock = threading.Lock()
        # 拖滑块会连发多次打码请求：同一张图必须串行，否则两个请求抢同一个产物文件
        self._censor_locks: dict[str, asyncio.Lock] = {}
        # 权重下载：同一时刻只允许一个任务，进度靠页面轮询 model_status()
        self._download_task: asyncio.Task[None] | None = None
        self._progress: dict[str, Any] = _progress_snapshot(False, "", 0.0, "", 0.0)
        self._ensure_temp_dir()

    # ---- 属性 ----

    @property
    def models_dir(self) -> Path:
        """权重目录（面板只读展示）。"""
        return self._models_dir

    @property
    def temp_dir(self) -> Path:
        """面板暂存目录（状态页展示用）。"""
        return self._temp_dir

    def set_reviewer(self, reviewer: LLMReviewer | None) -> None:
        """接上模型审查对象（主类构造完面板后调；没有就是「这版没接上」）。"""
        self._reviewer = reviewer

    # ---- 首屏元信息 ----

    def describe(self) -> dict[str, Any]:
        """页面首屏需要的全部元信息：运行时、审核状态、模型与打码默认值、可选范围、上限。"""
        settings = self._settings_snapshot()
        preset = self._current_preset(settings)
        model_path = self._preset_path(preset)
        runtime = self._runtime_info(settings, preset, model_path)
        guard = self._guard_info(settings)
        return {
            "plugin": {
                "name": str(self._plugin_meta.get("name") or PLUGIN_NAME),
                "display_name": str(self._plugin_meta.get("display_name") or ""),
                "version": str(self._plugin_meta.get("version") or ""),
            },
            "runtime": {
                "ready": runtime["ready"],
                "error": runtime["error"],
                "onnxruntime": runtime["onnxruntime"],
                "python": runtime["python"],
            },
            "guard": {
                "enabled": guard["enabled"],
                "fail_mode": guard["fail_mode"],
                "entries": guard["entries"],
                "stats": guard["stats"],
            },
            "model": {
                "enabled": settings.model_enable,
                "preset": preset,
                "threshold": settings.model_threshold,
                "imgsz": settings.model_imgsz,
                "path": str(model_path) if model_path is not None else "",
                "installed": model_path is not None,
            },
            "censor": {
                "style": settings.censor_style,
                "block": settings.censor_block,
                "padding": settings.censor_padding,
                "full_area": settings.censor_full_area,
            },
            "llm": self._review_info(settings),
            "options": {
                "styles": [
                    {"value": value, "label": label} for value, label in CENSOR_STYLE_LABELS
                ],
                "presets": [
                    {
                        "value": key,
                        "label": spec.summary,
                        "installed": self._preset_path(key) is not None,
                        "filename": spec.filename,
                    }
                    for key in NSFW_MODEL_PRESET_ORDER
                    if (spec := NSFW_MODEL_PRESETS.get(key)) is not None
                ],
                "imgsz_choices": [int(item) for item in PANEL_IMGSZ_CHOICES],
                "threshold_range": list(NSFW_THRESHOLD_RANGE),
                "block_range": list(CENSOR_BLOCK_RANGE),
                "padding_range": list(CENSOR_PADDING_RANGE),
                "full_area_range": [0.0, 1.0],
                "fail_modes": [
                    {"value": value, "label": label}
                    for value, label in SEND_GUARD_FAIL_MODE_LABELS
                ],
            },
            "limits": {
                "max_upload_bytes": PANEL_MAX_UPLOAD_BYTES,
                "max_images": PANEL_MAX_IMAGES,
                "model_upload_max_bytes": PANEL_MODEL_UPLOAD_MAX_BYTES,
            },
        }

    # ---- 图片暂存 ----

    def add_image(self, raw: bytes, suffix: str = "") -> PanelImage:
        """把上传的字节落成临时文件并登记；超出上限时挤掉最久没用的那张。

        Args:
            raw: 原始文件字节。
            suffix: 原始文件名的后缀；不在白名单里就按 PIL 认出的真实格式兜底。

        Raises:
            PanelError: 空内容、超出体积上限、不是图片。
        """
        if not raw:
            raise PanelError("没有收到图片内容")
        if len(raw) > PANEL_MAX_UPLOAD_BYTES:
            limit_mb = PANEL_MAX_UPLOAD_BYTES // 1024 // 1024
            raise PanelError(f"图片超过 {limit_mb}MB 上限，换张小一点的")

        try:
            with Image.open(io.BytesIO(raw)) as probe:
                width, height = int(probe.size[0]), int(probe.size[1])
                detected = str(probe.format or "")
        except Exception as exc:  # PIL 对损坏文件抛的异常类型很杂
            raise PanelError(f"这不是能识别的图片：{exc}") from exc

        if width < 1 or height < 1:
            raise PanelError("这张图的尺寸不合法，换一张试试")

        wanted = str(suffix or "").strip().lower()
        if wanted not in _IMAGE_SUFFIXES:
            wanted = _SUFFIX_BY_FORMAT.get(detected.upper(), ".jpg")

        # 面板长时间不重载时，过期产物靠这里慢慢清掉
        self._sweep()

        image_id = uuid.uuid4().hex
        path = self._ensure_temp_dir() / f"{image_id}{wanted}"
        try:
            path.write_bytes(raw)
        except OSError as exc:
            raise PanelError(f"暂存图片失败：{exc}") from exc

        item = PanelImage(
            id=image_id,
            path=path,
            width=width,
            height=height,
            size=len(raw),
            created=time.time(),
        )
        with self._images_lock:
            self._images[image_id] = item
            while len(self._images) > PANEL_MAX_IMAGES:
                _, dropped = self._images.popitem(last=False)
                self._censor_locks.pop(dropped.id, None)
                _remove_files(dropped)
        logger.debug(
            f"[{PLUGIN_NAME}] 面板暂存一张图 {image_id[:8]}（{width}x{height}，{len(raw)} 字节）"
        )
        return item

    def remove_image(self, image_id: Any) -> bool:
        """释放一张暂存图（页面删掉那张时调）；没这张图就返回 False，不当错误。"""
        key = str(image_id or "").strip()
        if not key:
            return False
        with self._images_lock:
            item = self._images.pop(key, None)
        self._censor_locks.pop(key, None)
        if item is None:
            return False
        _remove_files(item)
        return True

    def clear(self) -> int:
        """清空图片暂存（保留目录本身），返回释放了几张图。"""
        with self._images_lock:
            dropped = list(self._images.values())
            self._images.clear()
        self._censor_locks.clear()
        for item in dropped:
            _remove_files(item)
        return len(dropped)

    def download_path(self, image_id: Any) -> tuple[Path, str]:
        """最近一次打码产物 + 下载用的文件名。

        Raises:
            PanelError: 没有这张图（已过期），或这张图还没打过码。
        """
        item = self._require_image(image_id)
        if not item.censored:
            raise PanelError("这张图还没有打码结果，先在测试页点一次「打码」")
        path = item.censored[-1]
        if not path.is_file():
            raise PanelError("打码产物已经不在了（暂存被清理），重新打一次码")
        style = item.censored_style or DEFAULT_CENSOR_STYLE
        return path, f"image_guard-{item.id[:8]}-{style}{path.suffix.lower()}"

    # ---- 评分 ----

    async def score(
        self,
        image_id: Any,
        *,
        preset: Any = "",
        threshold: Any = None,
        imgsz: Any = None,
    ) -> dict[str, Any]:
        """给一张图打分：返回 0-100 的露骨指数与逐处检出。

        检测没跑起来（无权重 / 缺 onnxruntime / 推理报错）时**不抛异常**，回
        ``failed=true`` + 中文 ``error``——页面据此提示，打码测试仍然可用。
        """
        item = self._require_image(image_id)
        settings = self._settings_snapshot()
        preset_key = self._coerce_preset(preset, settings)
        conf = _clamp_float(
            threshold,
            NSFW_THRESHOLD_RANGE[0],
            NSFW_THRESHOLD_RANGE[1],
            settings.model_threshold,
            "检测阈值",
        )
        size = _pick_imgsz(imgsz, settings.model_imgsz)

        started = time.perf_counter()
        score: NsfwScore | None = None
        error = ""
        try:
            score, error = await asyncio.to_thread(
                self._score_sync, item.path, preset_key, conf, size
            )
        except Exception as exc:  # 兜底：面板不能因为一次评分把接口打成 500
            logger.warning(f"[{PLUGIN_NAME}] 面板评分异常: {exc}")
            error = f"评分失败：{exc}"
        cost_ms = round((time.perf_counter() - started) * 1000, 1)

        if score is None:
            return {
                "image_id": item.id,
                "width": item.width,
                "height": item.height,
                "failed": True,
                "error": error or "检测没跑起来，详情看 AstrBot 日志",
                "value": 0.0,
                "coverage": 0.0,
                "preset": preset_key,
                "threshold": conf,
                "imgsz": size,
                "cost_ms": cost_ms,
                "detections": [],
                "boxes": [],
                "would_censor": False,
                "note": "",
            }

        boxes = [[round(float(value), 1) for value in box] for box in score.boxes]
        coverage = float(score.coverage)
        full_threshold = float(settings.censor_full_area)
        would_full = bool(boxes) and full_threshold > 0 and coverage >= full_threshold
        return {
            "image_id": item.id,
            "width": item.width,
            "height": item.height,
            "failed": False,
            "error": "",
            "value": float(score.value),
            "coverage": round(coverage, 4),
            "preset": preset_key,
            "threshold": conf,
            "imgsz": size,
            "cost_ms": cost_ms,
            "detections": [
                {
                    "label": detection.label,
                    "confidence": round(float(detection.confidence), 4),
                    "box": [round(float(value), 1) for value in detection.box],
                }
                for detection in score.detections
            ],
            "boxes": boxes,
            "would_censor": bool(boxes),
            "note": _score_note(len(boxes), coverage, would_full, full_threshold),
        }

    def _score_sync(
        self, path: Path, preset: str, threshold: float, imgsz: int
    ) -> tuple[NsfwScore | None, str]:
        """线程里跑：构造检测器 + 推理。构造失败或无权重时返回 (None, 中文原因)。"""
        detector = self._build_detector(preset, threshold, imgsz)
        if detector is None:
            return None, "检测器构造失败（缺 onnxruntime？），装好后重试"
        if detector.model_path is None:
            return None, (
                f"没有「{preset}」档位的权重文件；去「模型」页下载，"
                f"或把 .onnx 放进插件的 models/ 目录"
            )
        try:
            return detector.analyze(path), ""
        except Exception as exc:  # 推理异常一律当失败处理，页面还能继续试打码
            logger.warning(f"[{PLUGIN_NAME}] 面板推理失败: {exc}")
            return None, f"推理失败：{exc}"

    def _build_detector(
        self, preset: str, threshold: float, imgsz: int
    ) -> Detector | None:
        """按页面参数现场构造一个检测器；构造不出来返回 None（不抛异常）。"""
        try:
            return self._detector_factory(preset, threshold, imgsz)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 面板构造检测器失败（{preset}）: {exc}")
            return None

    # ---- 打码 ----

    async def censor(
        self,
        image_id: Any,
        *,
        boxes: Any = None,
        style: Any = None,
        block: Any = None,
        padding: Any = None,
        full_area: Any = None,
    ) -> dict[str, Any]:
        """按给定框与样式糊图：产物另存一份（**绝不改上传的原图**），返回 data URL 预览。

        Args:
            image_id: 上传时拿到的图 id。
            boxes: 原图像素坐标的框列表；空数组 = 不糊，脏框逐项丢掉。
            style: 打码样式（mosaic / blur / bar）；空值用插件当前配置。
            block: 马赛克块大小（模糊半径按它换算）。
            padding: 每个框向外扩的像素。
            full_area: 检出并集达到该比例就整张打码，``<= 0`` 关闭。
        """
        item = self._require_image(image_id)
        settings = self._settings_snapshot()
        style_value = _coerce_style(style, settings.censor_style)
        block_value = _clamp_int(
            block, CENSOR_BLOCK_RANGE[0], CENSOR_BLOCK_RANGE[1], settings.censor_block, "马赛克块大小"
        )
        padding_value = _clamp_int(
            padding,
            CENSOR_PADDING_RANGE[0],
            CENSOR_PADDING_RANGE[1],
            settings.censor_padding,
            "外扩像素",
        )
        full_area_value = _clamp_float(
            full_area, 0.0, 1.0, settings.censor_full_area, "整张打码阈值"
        )
        clean_boxes = _clean_boxes(boxes)

        lock = self._censor_locks.setdefault(item.id, asyncio.Lock())
        async with lock:
            started = time.perf_counter()
            try:
                changed, coverage, product = await asyncio.to_thread(
                    self._censor_sync,
                    item,
                    clean_boxes,
                    style_value,
                    block_value,
                    padding_value,
                    full_area_value,
                )
                preview, payload_bytes = await asyncio.to_thread(
                    _preview_data_url, product if changed and product is not None else item.path
                )
            except PanelError:
                raise
            except Exception as exc:  # 读图/写图失败：给用户一句能看懂的话，别抛 500
                logger.warning(f"[{PLUGIN_NAME}] 面板打码失败: {exc}")
                raise PanelError(f"打码失败：{exc}") from exc
            cost_ms = round((time.perf_counter() - started) * 1000, 1)

        full = bool(changed and full_area_value > 0 and coverage >= full_area_value)
        if changed:
            item.censored_style = style_value
        return {
            "image_id": item.id,
            "preview": preview,
            "changed": bool(changed),
            "full": full,
            "count": len(clean_boxes),
            "coverage": round(float(coverage), 4),
            "cost_ms": cost_ms,
            "bytes": payload_bytes,
            "style": style_value,
            "block": block_value,
            "padding": padding_value,
            "full_area": full_area_value,
            "note": _censor_note(changed, full, len(clean_boxes)),
        }

    def _censor_sync(
        self,
        item: PanelImage,
        boxes: list[tuple[float, float, float, float]],
        style: str,
        block: int,
        padding: int,
        full_area: float,
    ) -> tuple[bool, float, Path | None]:
        """线程里跑：复制一份再就地打码，原图一个字节都不动。"""
        if not boxes:
            return False, 0.0, None

        suffix = _product_suffix(item.path.suffix.lower())
        item.censor_count += 1
        target = self._ensure_temp_dir() / f"{item.id}-c{item.censor_count}{suffix}"
        try:
            shutil.copyfile(item.path, target)
            changed, coverage = censor_cover(
                target,
                boxes,
                style=style,
                block=block,
                padding=padding,
                full_area=full_area,
            )
        except Exception:
            target.unlink(missing_ok=True)
            raise

        if not changed:
            target.unlink(missing_ok=True)
            return False, coverage, None

        item.censored.append(target)
        while len(item.censored) > PANEL_MAX_CENSORED_PER_IMAGE:
            stale = item.censored.pop(0)
            stale.unlink(missing_ok=True)
        return True, coverage, target

    # ---- 模型审查 ----

    async def review(self, image_id: Any) -> dict[str, Any]:
        """对一张暂存图跑一次模型审查，并给出「按当前策略会怎么处理」。

        面板是测试工具：``switches.llm=false`` 也允许试跑（页面要能在打开开关前先验模型能不能
        看图）；只有**一个 provider 都拿不到**时才 ``skipped=true``，因为那种情况下不是「策略
        关着」而是「根本没法审」。审查失败（超时/报错/解析不出来）按 ``llm.fail_action``
        换算成面板要展示的动作，``local`` 显示为 ``pass``（照本地结论走）。
        """
        item = self._require_image(image_id)
        settings = self._settings_snapshot()
        reviewer = self._reviewer
        policy = reviewer.policy if reviewer is not None else _llm_policy(settings)
        fail_action = (
            reviewer.fail_action
            if reviewer is not None
            else _coerce_fail_action(settings.llm_fail_action)
        )
        payload: dict[str, Any] = {
            "image_id": item.id,
            "skipped": False,
            "reason_if_skipped": "",
            "violation": False,
            "categories": [],
            "severity": "",
            "reason": "",
            "confidence": 0.0,
            "failed": False,
            "error": "",
            "cached": False,
            "cost_ms": 0,
            "policy": policy,
            "action": "pass",
            "action_label": _action_label("pass"),
            "fail_action_label": _fail_action_text(fail_action),
            "provider": str(settings.llm_provider_id or ""),
            "model": str(settings.llm_model or ""),
        }

        if reviewer is None:
            skipped_reason = "模型审查未就绪（重载插件后再试）"
            # skipped 表达「根本没跑」，不要同时置 failed（两者语义不同，页面据此二选一展示）
            payload.update(
                skipped=True,
                reason_if_skipped=skipped_reason,
                error=skipped_reason,
            )
            return payload

        if await reviewer.resolve_provider() is None:
            skipped_reason = "没有可用的多模态模型（检查「模型审查」页选择的提供商）"
            action = _fail_action_equivalent(fail_action)
            payload.update(
                skipped=True,
                reason_if_skipped=skipped_reason,
                error=skipped_reason,
                reason=f"{skipped_reason}；真发出去时按「{_fail_action_text(fail_action)}」处理",
                action=action,
                action_label=_action_label(action),
            )
            return payload

        verdict = await reviewer.review(item.path)
        used = reviewer.last_provider
        payload.update(
            violation=bool(verdict.violation),
            categories=list(verdict.categories),
            severity=verdict.severity,
            reason=verdict.reason,
            confidence=round(float(verdict.confidence), 3),
            failed=bool(verdict.failed),
            error=verdict.error,
            cached=bool(verdict.cached),
            cost_ms=int(verdict.cost_ms),
            provider=used.get("id") or payload["provider"],
            model=used.get("model") or payload["model"],
        )
        if verdict.failed:
            action = _fail_action_equivalent(fail_action)
            payload["reason"] = (
                f"{verdict.error or '审查没跑成'}；真发出去时按"
                f"「{_fail_action_text(fail_action)}」处理"
            )
        else:
            action = decision_for(verdict, policy)
        payload["action"] = action
        payload["action_label"] = _action_label(action)
        return payload

    def _review_info(self, settings: Settings) -> dict[str, Any]:
        """「模型审查」组的只读快照：开关、提供商、可选提供商、失败策略、策略表。"""
        reviewer = self._reviewer
        policy = reviewer.policy if reviewer is not None else _llm_policy(settings)
        fail_action = (
            reviewer.fail_action
            if reviewer is not None
            else _coerce_fail_action(settings.llm_fail_action)
        )
        return {
            "enabled": bool(settings.llm_enable),
            "provider_id": str(settings.llm_provider_id or ""),
            "providers": self._provider_options(),
            "fail_action": fail_action,
            "fail_action_label": _fail_action_text(fail_action),
            "stats": _review_stats(reviewer),
            "policy": policy,
            "categories": [
                {"key": key, "label": label, "action": policy.get(key, action)}
                for key, label, action in LLM_CATEGORIES
            ],
        }

    def _provider_options(self) -> list[dict[str, str]]:
        """可选提供商清单（页面用它填下拉框）；拿不到就空表，不抛异常。"""
        getter = self._providers_getter
        if getter is None:
            return []
        try:
            providers = list(getter() or [])
        except Exception as exc:  # provider_manager 还没就绪时可能抛
            logger.warning(f"[{PLUGIN_NAME}] 面板列提供商失败: {exc}")
            return []
        options: list[dict[str, str]] = []
        for provider in providers[:20]:
            info = provider_meta(provider)
            if info.get("id"):
                options.append(info)
        return options

    # ---- 模型 ----

    def models(self) -> dict[str, Any]:
        """全部档位 + 安装状态 + 当前档位标记 + 下载进度（「模型」页用）。"""
        settings = self._settings_snapshot()
        current = self._current_preset(settings)
        items: list[dict[str, Any]] = []
        for preset, spec in NSFW_MODEL_PRESETS.items():
            path = self._preset_path(preset)
            items.append(
                {
                    "preset": preset,
                    "label": spec.summary,
                    "filename": spec.filename,
                    "installed": path is not None,
                    "bytes": _file_size(path),
                    "approx_bytes": spec.approx_bytes,
                    "family": spec.family,
                    "license": spec.license,
                    "upstream": spec.upstream,
                    "note": spec.note,
                    "task": spec.task,
                    "current": preset == current,
                }
            )
        return {
            "models_dir": str(self._models_dir),
            "models": items,
            "download": dict(self._progress),
        }

    def model_status(self) -> dict[str, Any]:
        """下载进度 + 各档位的安装情况（「模型」页按秒轮询）。"""
        settings = self._settings_snapshot()
        current = self._current_preset(settings)
        rows: list[dict[str, Any]] = []
        for preset, spec in NSFW_MODEL_PRESETS.items():
            path = self._preset_path(preset)
            rows.append(
                {
                    "preset": preset,
                    "installed": path is not None,
                    "bytes": _file_size(path),
                    "current": preset == current,
                }
            )
        snapshot = dict(self._progress)
        snapshot["models"] = rows
        return snapshot

    async def download_model(self, preset: Any) -> dict[str, Any]:
        """后台下载某个档位的权重；同一时刻只允许一个下载任务。

        Returns:
            dict: ``{preset, started, message}``；已经在下载或本地已有时 ``started=false``。
        """
        settings = self._settings_snapshot()
        key = self._coerce_preset(preset, settings)
        spec = NSFW_MODEL_PRESETS[key]

        if self._download_task is not None and not self._download_task.done():
            busy = str(self._progress.get("preset") or "其它档位")
            return {
                "preset": key,
                "started": False,
                "message": f"已经在下载 {busy}，等它下完再换档位",
            }

        if self._preset_path(key) is not None:
            self._progress = _progress_snapshot(
                False, key, 1.0, f"{spec.filename} 已经在本地了，不用再下", 0.0
            )
            return {
                "preset": key,
                "started": False,
                "message": f"{spec.filename} 已经在本地了，不用再下",
            }

        self._progress = _progress_snapshot(
            True, key, 0.0, f"正在下载 {spec.filename}", time.time()
        )
        self._download_task = asyncio.create_task(self._download_model(key))
        size_mb = spec.approx_bytes / 1048576 if spec.approx_bytes else 0
        return {
            "preset": key,
            "started": True,
            "message": (
                f"已开始下载 {spec.filename}"
                + (f"（约 {size_mb:.0f}MB）" if size_mb else "")
                + "，进度看「模型」页"
            ),
        }

    async def _download_model(self, preset: str) -> None:
        """后台任务：真正下载权重，结果写回 ``self._progress``（成功失败都写 message）。"""
        spec: NsfwModelPreset = NSFW_MODEL_PRESETS[preset]
        started_at = float(self._progress.get("started_at") or time.time())
        weights = ModelWeights(self._models_dir, preset=preset, auto_download=True)
        task = asyncio.create_task(weights.ensure(require_preset=True))
        try:
            while not task.done():
                self._note_ratio(spec)
                await asyncio.sleep(_DOWNLOAD_POLL_INTERVAL)
            path, downloaded = await task
        except asyncio.CancelledError:
            task.cancel()
            self._progress = _progress_snapshot(False, preset, 0.0, "下载已取消", started_at)
            raise
        except Exception as exc:  # aiohttp / OSError 的异常类型很杂，这里统一收口
            logger.warning(f"[{PLUGIN_NAME}] 面板下载权重失败 {preset}: {exc}")
            self._progress = _progress_snapshot(
                False, preset, 0.0, f"下载失败：{exc}", started_at
            )
            return

        if path is None:
            self._progress = _progress_snapshot(
                False,
                preset,
                0.0,
                "所有下载源都失败了：换网络后重试，或用「上传权重」手动装一份 .onnx",
                started_at,
            )
            return

        size = _file_size(path)
        self._progress = _progress_snapshot(
            False,
            preset,
            1.0,
            f"权重已就绪：{path.name}（{size / 1048576:.1f}MB）"
            + ("，本次自动下载" if downloaded else ""),
            started_at,
        )
        logger.info(f"[{PLUGIN_NAME}] 面板权重就绪：{path.name}")

    def _note_ratio(self, spec: NsfwModelPreset) -> None:
        """用 .part 文件大小估下载进度（拿不到就保持不动）。"""
        expected = int(spec.approx_bytes or 0)
        if expected <= 0:
            return
        part = self._models_dir / f"{spec.filename}.part"
        try:
            written = part.stat().st_size
        except OSError:
            return
        ratio = min(0.99, written / expected)
        if ratio > float(self._progress.get("ratio") or 0.0):
            self._progress["ratio"] = round(ratio, 3)

    def stash_uploaded_model(self, raw: bytes, filename: str = "") -> dict[str, Any]:
        """收一个用户手动上传的权重，先落进暂存位，等他挑好档位再装。

        Raises:
            PanelError: 不是 .onnx、体积超上限/太小、内容像 HTML 错误页。
        """
        name = str(filename or "").strip()
        if not raw:
            raise PanelError("没有收到权重文件")
        if name and Path(name).suffix.lower() != ".onnx":
            raise PanelError("只收 .onnx 权重文件；压缩包请先解压再传")
        if len(raw) > PANEL_MODEL_UPLOAD_MAX_BYTES:
            limit_mb = PANEL_MODEL_UPLOAD_MAX_BYTES // 1024 // 1024
            raise PanelError(f"权重超过 {limit_mb}MB 上限，确认一下传的是不是 .onnx")
        if len(raw) < NSFW_MIN_MODEL_BYTES:
            raise PanelError("这个文件太小，基本可以断定不是 ONNX 权重")
        if raw[:2] in _HTML_HEADS:
            raise PanelError("这个文件开头是 HTML，多半是下到的错误页，不是权重")

        upload_id = uuid.uuid4().hex
        path = self._uploads_dir() / f"{upload_id}.onnx"
        try:
            path.write_bytes(raw)
        except OSError as exc:
            raise PanelError(f"暂存上传文件失败：{exc}") from exc

        logger.info(
            f"[{PLUGIN_NAME}] 面板收到上传权重 {name or '(未命名)'} "
            f"{len(raw) / 1048576:.1f}MB"
        )
        return {"upload_id": upload_id, "filename": name, "bytes": len(raw)}

    def install_uploaded_model(self, upload_id: Any, preset: Any) -> dict[str, Any]:
        """把暂存的权重装成某个档位：文件名换成该档位的名字，检测器才认得出类别。"""
        settings = self._settings_snapshot()
        key = self._coerce_preset(preset, settings)
        token = str(upload_id or "").strip().lower()
        if not _UPLOAD_ID_RE.fullmatch(token):
            raise PanelError("上传的文件已经不在了（面板暂存会定期清理），重新传一次")
        source = self._uploads_dir() / f"{token}.onnx"
        if not source.is_file():
            raise PanelError("上传的文件已经不在了（面板暂存会定期清理），重新传一次")

        spec = NSFW_MODEL_PRESETS[key]
        target = self._models_dir / spec.filename
        try:
            self._models_dir.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
            size = target.stat().st_size
        except OSError as exc:
            raise PanelError(f"安装失败：{exc}") from exc

        logger.info(f"[{PLUGIN_NAME}] 面板安装上传权重 {spec.filename}")
        return {"preset": key, "path": str(target), "bytes": size}

    def delete_model(self, preset: Any) -> dict[str, Any]:
        """删掉某个档位已下载的权重（删当前档位也允许，删完页面会显示未安装）。"""
        settings = self._settings_snapshot()
        key = self._coerce_preset(preset, settings)
        spec = NSFW_MODEL_PRESETS[key]
        removed = False
        for path in (self._models_dir / spec.filename, self._models_dir / f"{spec.filename}.part"):
            try:
                if path.is_file():
                    path.unlink()
                    removed = True
            except OSError as exc:
                raise PanelError(f"删不掉 {path.name}：{exc}") from exc
        logger.info(
            f"[{PLUGIN_NAME}] 面板删除权重 {spec.filename}（{'已删' if removed else '本来就没有'}）"
        )
        return {"preset": key, "removed": removed}

    # ---- 状态 ----

    def status(self) -> dict[str, Any]:
        """「状态」页的一份全景：运行时、审核、模型、打码参数、暂存占用、发送侧配置。"""
        settings = self._settings_snapshot()
        preset = self._current_preset(settings)
        model_path = self._preset_path(preset)
        runtime = self._runtime_info(settings, preset, model_path)
        guard = self._guard_info(settings)
        images = list(self._images.values())
        total_bytes = sum(item.size for item in images)
        for item in images:
            for product in item.censored:
                total_bytes += _file_size(product)
        return {
            "plugin": {"version": str(self._plugin_meta.get("version") or "")},
            "runtime": {
                "ready": runtime["ready"],
                "error": runtime["error"],
                "onnxruntime": runtime["onnxruntime"],
            },
            "guard": guard,
            "model": {
                "enabled": settings.model_enable,
                "preset": preset,
                "path": str(model_path) if model_path is not None else "",
                "installed": model_path is not None,
                "threshold": settings.model_threshold,
                "imgsz": settings.model_imgsz,
            },
            "censor": {
                "style": settings.censor_style,
                "block": settings.censor_block,
                "padding": settings.censor_padding,
                "full_area": settings.censor_full_area,
            },
            "cache": {
                "images": len(images),
                "max": PANEL_MAX_IMAGES,
                "bytes": total_bytes,
                "temp_dir": str(self._temp_dir),
            },
            "disk": _disk_info(self._temp_dir),
            "send_guard": {
                "fail_modes": list(SEND_GUARD_FAIL_MODES),
                "timeout": settings.timeout,
                "max_images": settings.max_images,
                "notice": settings.notice,
            },
        }

    def channels(self) -> dict[str, Any]:
        """「发送渠道」页：每个出图入口当前是否真的接管成功、对应平台是否支持。"""
        settings = self._settings_snapshot()
        guard = self._guard
        hooks = self._hooks
        enabled = (
            bool(getattr(guard, "enabled", settings.enable)) if guard else bool(settings.enable)
        )
        stats: Mapping[str, Mapping[str, Any]] = {}
        snapshot = getattr(guard, "channel_snapshot", None)
        if callable(snapshot):
            try:
                stats = snapshot() or {}
            except Exception as exc:  # 面板读状态不能把自己读崩
                logger.warning(f"[{PLUGIN_NAME}] 面板读渠道计数失败: {exc}")
        platform_insts: list[Any] = []
        if self._platforms_getter is not None:
            try:
                platform_insts = list(self._platforms_getter() or [])
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 面板读平台实例失败: {exc}")
        streaming_enabled: bool | None = None
        if self._runtime_config_getter is not None:
            try:
                runtime_config = self._runtime_config_getter() or {}
                provider_settings = (
                    runtime_config.get("provider_settings")
                    if hasattr(runtime_config, "get")
                    else None
                )
                if isinstance(provider_settings, Mapping):
                    streaming_enabled = bool(provider_settings.get("streaming_response", False))
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 面板读流式回复开关失败: {exc}")
        return collect_channels(
            hooks=hooks,
            enabled=enabled,
            channel_stats=stats,
            platform_insts=platform_insts,
            streaming_enabled=streaming_enabled,
        )

    def _guard_info(self, settings: Settings) -> dict[str, Any]:
        """审核侧的只读快照：开关、失败策略、接管入口数、统计、被接管的类名清单。"""
        guard = self._guard
        hooks = self._hooks
        enabled = (
            bool(getattr(guard, "enabled", settings.enable)) if guard else bool(settings.enable)
        )
        fail_mode = (
            str(getattr(guard, "fail_mode", "") or settings.fail_mode)
            if guard
            else settings.fail_mode
        )
        stats = getattr(guard, "stats", None) if guard else None

        entries = 0
        names: list[str] = []
        context_hook = False
        if hooks is not None:
            try:
                entries = int(getattr(hooks, "wrapped_count", 0) or 0)
                names = [str(name) for name in (getattr(hooks, "wrapped_names", ()) or ())]
                context_hook = bool(getattr(hooks, "context_hooked", False))
            except Exception as exc:  # 面板读状态不能把自己读崩
                logger.warning(f"[{PLUGIN_NAME}] 面板读发送入口状态失败: {exc}")

        return {
            "enabled": enabled,
            "fail_mode": fail_mode,
            "entries": entries,
            "stats": {
                "passed": int(getattr(stats, "passed", 0) or 0),
                "censored": int(getattr(stats, "censored", 0) or 0),
                "failed": int(getattr(stats, "failed", 0) or 0),
                "dropped": int(getattr(stats, "dropped", 0) or 0),
                "reviewed": int(getattr(stats, "reviewed", 0) or 0),
                "blocked": int(getattr(stats, "blocked", 0) or 0),
            },
            # 契约要求最多列 20 条：接管面可能很大，状态页不需要全量
            "classes": [{"name": name, "on": True} for name in names[:20]],
            "context_hook": context_hook,
        }

    def _runtime_info(
        self, settings: Settings, preset: str, model_path: Path | None
    ) -> dict[str, Any]:
        """检测运行时是否可用：缺 onnxruntime / 缺权重时给一句中文原因。"""
        ready = onnxruntime_installed()
        version = ""
        error = ""
        if ready:
            try:
                import onnxruntime

                version = str(getattr(onnxruntime, "__version__", ""))
            except Exception as exc:  # 装上了但导入失败（缺系统库等）
                ready = False
                error = f"onnxruntime 导入失败：{exc}"
        else:
            error = "未安装 onnxruntime（打开出图审核后插件会自动补装，也可手动 pip install）"

        if ready and model_path is None:
            ready = False
            error = (
                f"没有「{preset}」档位的权重文件；去「模型」页下载，"
                f"或把 .onnx 放进 {self._models_dir}"
            )
        return {
            "ready": ready,
            "error": error,
            "onnxruntime": version,
            "python": platform.python_version(),
        }

    # ---- 设置 ----

    def settings(self) -> dict[str, Any]:
        """``_conf_schema.json`` 摊平后的表单 + 当前值。

        ``object`` 节点的 ``items`` 逐项展开成 ``"censor.style"`` 这种键，``group`` 填父级 key
        （顶层的留空串）；值取插件配置的当前值，缺键时退回 schema 的 ``default``。
        """
        entries = _flatten_schema(self._load_schema())
        values = self._config_values()
        for entry in entries:
            found = _lookup(values, entry["path"])
            entry["value"] = entry["default"] if found is _MISSING else found
            if entry["path"] == "llm.provider_id":
                # 提供商只能是运行时才知道的清单：schema 里没有 options，这里现填，
                # 免得用户手打 id 打错（空值 = 用当前会话的模型）
                providers = self._provider_options()
                if providers:
                    entry["options"] = [""] + [item["id"] for item in providers]
                    entry["labels"] = ["当前会话默认"] + [
                        item.get("model") or item["id"] for item in providers
                    ]
        return {"schema": entries, "applied": False}

    def save_settings(self, values: Any) -> dict[str, Any]:
        """把页面提交的 ``{"组.键": 值}`` 写回插件配置并热应用。

        Raises:
            PanelError: 没收到值，或没有一个键通过校验。
        """
        if not isinstance(values, Mapping) or not values:
            raise PanelError("没有收到要保存的配置")

        entries = {entry["path"]: entry for entry in _flatten_schema(self._load_schema())}
        cleaned: dict[str, Any] = {}
        rejected: list[str] = []
        for raw_path, raw_value in values.items():
            path = str(raw_path)
            entry = entries.get(path)
            if entry is None:
                rejected.append(path)
                continue
            try:
                cleaned[path] = _coerce_value(entry, raw_value)
            except ValueError:
                rejected.append(path)
        if not cleaned:
            raise PanelError("没有一个配置项通过校验，检查一下填的值")

        brief = self._settings_saver(cleaned)
        if not isinstance(brief, Mapping):
            brief = {}
        logger.info(
            f"[{PLUGIN_NAME}] 面板保存配置 {len(cleaned)} 项"
            + (f"，忽略 {len(rejected)} 项" if rejected else "")
        )
        payload = self.settings()
        payload["applied"] = True
        payload["message"] = str(brief.get("message") or "")
        payload["reloaded"] = bool(brief.get("reloaded"))
        payload["rejected"] = rejected
        return payload

    def _load_schema(self) -> dict[str, Any]:
        """读插件自带的 ``_conf_schema.json``（读不到就当空表，设置页显示为空而不是报错）。"""
        try:
            raw = _SCHEMA_PATH.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError) as exc:
            logger.warning(f"[{PLUGIN_NAME}] 面板读配置 schema 失败: {exc}")
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _config_values(self) -> Mapping[str, Any]:
        """插件配置原对象（``{"组.键": 值}`` 从这里按路径取值）。"""
        if self._config_getter is None:
            return {}
        try:
            config = self._config_getter()
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 面板读插件配置失败: {exc}")
            return {}
        return config if isinstance(config, Mapping) else {}

    # ---- 生命周期 ----

    def close(self) -> None:
        """插件重载/卸载：停掉下载任务，清空 temp/panel 下的全部文件。"""
        task = self._download_task
        self._download_task = None
        if task is not None and not task.done():
            task.cancel()
        self._progress = _progress_snapshot(False, "", 0.0, "", 0.0)
        self.clear()

        directory = self._temp_dir
        if not directory.is_dir():
            return
        removed = 0
        for path in list(directory.rglob("*")):
            try:
                if path.is_file():
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        # 子目录（uploads/ 等）从最深的开始删，删空了才好 rmdir
        for path in sorted(
            (item for item in directory.rglob("*") if item.is_dir()),
            key=lambda item: len(item.parts),
            reverse=True,
        ):
            try:
                path.rmdir()
            except OSError:
                continue
        if removed:
            logger.info(f"[{PLUGIN_NAME}] 面板暂存已清理（{removed} 个文件）")

    # ---- 内部 ----

    def _settings_snapshot(self) -> Settings:
        """当前配置快照；取不到就按默认值来（面板不能因为配置读崩而整页不可用）。"""
        try:
            return self._settings_getter()
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 面板读配置快照失败，按默认值展示: {exc}")
            return Settings()

    def _current_preset(self, settings: Settings) -> str:
        """当前档位：以配置为准，配置取不到时退回注入的权重对象。"""
        preset = str(settings.model_preset or "").strip().lower()
        if preset in NSFW_MODEL_PRESETS:
            return preset
        return str(getattr(self._weights, "preset", "") or "").strip().lower()

    def _coerce_preset(self, preset: Any, settings: Settings) -> str:
        """档位校验：空值退回当前配置，未知档位直接 400（夹不动）。"""
        key = str(preset or "").strip().lower()
        if not key:
            return self._current_preset(settings)
        if key not in NSFW_MODEL_PRESETS:
            raise PanelError(f"没有这个模型档位：{preset}")
        return key

    def _preset_path(self, preset: str) -> Path | None:
        """某档位权重文件的实际路径；不存在或体积不像权重时返回 None（严格按档位，不顶替）。"""
        spec = NSFW_MODEL_PRESETS.get(preset)
        if spec is None:
            return None
        path = self._models_dir / spec.filename
        try:
            if path.is_file() and path.stat().st_size >= NSFW_MIN_MODEL_BYTES:
                return path
        except OSError:
            return None
        return None

    def _require_image(self, image_id: Any) -> PanelImage:
        """取暂存图；没有这张图时抛 :class:`PanelError`（接口转 400/404）。"""
        key = str(image_id or "").strip()
        if not key:
            raise PanelError("没有指定图片，先上传一张")
        with self._images_lock:
            item = self._images.get(key)
        if item is None:
            raise PanelError("这张图已经过期（插件重载或暂存被挤掉了），重新上传一张")
        return item

    def _ensure_temp_dir(self) -> Path:
        """每次写之前确认目录在：旧实例的 ``close()`` 可能顺手删掉新实例手里的目录。"""
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        return self._temp_dir

    def _uploads_dir(self) -> Path:
        """手动上传权重的暂存目录。"""
        directory = self._temp_dir / "uploads"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _sweep(self) -> None:
        """先清过期：超过 :data:`PANEL_TEMP_TTL` 的暂存图与孤儿产物一起删掉。"""
        now = time.time()
        expired: list[str] = []
        with self._images_lock:
            for image_id, item in self._images.items():
                if now - item.created > PANEL_TEMP_TTL:
                    expired.append(image_id)
            dropped = [self._images.pop(image_id) for image_id in expired]
        for item in dropped:
            self._censor_locks.pop(item.id, None)
            _remove_files(item)

        directory = self._temp_dir
        if not directory.is_dir():
            return
        for path in list(directory.iterdir()):
            try:
                if path.is_file() and now - path.stat().st_mtime > PANEL_TEMP_TTL:
                    path.unlink(missing_ok=True)
            except OSError:
                continue


# ---- 模块级工具 ----


def _review_stats(reviewer: Any) -> dict[str, int]:
    """模型审查自身的六个计数；没有审查对象时全 0。"""
    stats = getattr(reviewer, "stats", None)
    return {
        name: int(getattr(stats, name, 0) or 0)
        for name in ("reviewed", "blocked", "blurred", "passed", "failed", "cached")
    }


def _llm_policy(settings: Settings) -> dict[str, str]:
    """配置快照里的策略表收敛成完整形状（10 个事项各有一个合法动作）。"""
    policy = {key: action for key, _label, action in LLM_CATEGORIES}
    for key, action in dict(settings.llm_policy or {}).items():
        if key in policy and action in LLM_REVIEW_ACTIONS:
            policy[key] = action
    return policy


def _coerce_fail_action(value: Any) -> str:
    """失败策略只认 LLM_FAIL_ACTIONS 里的值，别的值一律当默认（漏过）。"""
    text = str(value or "").strip().lower()
    if text in LLM_FAIL_ACTIONS:
        return text
    return DEFAULT_LLM_FAIL_ACTION


def _fail_action_equivalent(action: str) -> str:
    """把 ``llm.fail_action`` 换算成面板要展示的动作。

    ``pass``（漏过）与 ``local``（照本地结论）都表现为「这张会发出去」，所以都显示成 pass；
    真正会不会被糊，取决于本地检测——面板的 reason 里会写清是哪一种。
    """
    if action == "blur":
        return "blur"
    if action == "drop":
        return "block"
    return "pass"


def _fail_action_text(action: str) -> str:
    """失败策略的中文说明（与设置页下拉同源），拼进面板的 reason 里。"""
    for value, label in LLM_FAIL_ACTION_LABELS:
        if value == action:
            return label
    return LLM_FAIL_ACTION_LABELS[0][1]


def _action_label(action: str) -> str:
    """动作的中文名（与配置页下拉的文案保持一致）。"""
    for value, label in LLM_REVIEW_ACTION_LABELS:
        if value == action:
            return label
    return action


def _progress_snapshot(
    active: bool, preset: str, ratio: float, message: str, started_at: float
) -> dict[str, Any]:
    """权重下载进度快照（契约里的 download / modelsStatus 共用这一个形状）。"""
    return {
        "active": bool(active),
        "preset": str(preset),
        "ratio": max(0.0, min(1.0, float(ratio))),
        "message": str(message),
        "started_at": float(started_at),
    }


def _flatten_schema(
    items: Mapping[str, Any], prefix: str = "", group: str = ""
) -> list[dict[str, Any]]:
    """递归摊平 schema：``object`` 节点展开成 ``"censor.style"``，其余节点各占一行。"""
    entries: list[dict[str, Any]] = []
    for key, node in items.items():
        if not isinstance(node, Mapping):
            continue
        path = f"{prefix}{key}"
        field_type = str(node.get("type") or "string")
        if field_type == "object" and isinstance(node.get("items"), Mapping):
            entries.extend(_flatten_schema(node["items"], f"{path}.", path))
            continue
        entries.append(
            {
                "path": path,
                "type": field_type,
                "description": str(node.get("description") or key),
                "hint": str(node.get("hint") or ""),
                "default": node.get("default"),
                "options": list(node.get("options") or []),
                "labels": list(node.get("labels") or []),
                "slider": node.get("slider") or None,
                "group": group,
            }
        )
    return entries


def _lookup(values: Mapping[str, Any], path: str) -> Any:
    """按 ``组.键`` 路径取值；任何一层缺失都返回 :data:`_MISSING`。"""
    node: Any = values
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _coerce_value(entry: Mapping[str, Any], raw: Any) -> Any:
    """按 schema 的类型把页面传来的值收敛成插件配置能接受的样子。"""
    field_type = str(entry.get("type") or "string")
    if field_type == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "on", "yes", "是")

    if field_type in ("int", "float"):
        try:
            number = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"不是数字: {raw!r}") from exc
        if not math.isfinite(number):
            raise ValueError(f"不是有限数字: {raw!r}")
        slider = entry.get("slider") or {}
        low = slider.get("min") if isinstance(slider, Mapping) else None
        high = slider.get("max") if isinstance(slider, Mapping) else None
        if isinstance(low, (int, float)):
            number = max(float(low), number)
        if isinstance(high, (int, float)):
            number = min(float(high), number)
        return int(round(number)) if field_type == "int" else float(number)

    if field_type == "list":
        if isinstance(raw, list):
            return [str(item).strip() for item in raw if str(item).strip()]
        text = str(raw if raw is not None else "").replace("，", ",")
        return [part.strip() for part in text.split(",") if part.strip()]

    text = str(raw if raw is not None else "").strip()
    options = entry.get("options") or []
    if isinstance(options, list) and options and text not in options:
        raise ValueError(f"不在可选范围: {text}")
    return text


def _clamp_int(value: Any, low: int, high: int, fallback: int, label: str) -> int:
    """整数参数：空值用当前配置，非数字 400，其余夹到范围内。"""
    if value is None or value == "":
        return max(low, min(high, int(fallback)))
    try:
        number = int(float(value))
    except (TypeError, ValueError) as exc:
        raise PanelError(f"{label}要是数字") from exc
    return max(low, min(high, number))


def _clamp_float(
    value: Any, low: float, high: float, fallback: float, label: str
) -> float:
    """浮点参数：空值用当前配置，非数字/NaN 400，其余夹到范围内。"""
    if value is None or value == "":
        return max(low, min(high, float(fallback)))
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PanelError(f"{label}要是数字") from exc
    if not math.isfinite(number):
        raise PanelError(f"{label}不是合法数字")
    return max(low, min(high, number))


def _pick_imgsz(value: Any, fallback: int) -> int:
    """输入尺寸只允许 :data:`PANEL_IMGSZ_CHOICES` 里的几档；别的值取最近的一档。"""
    choices = tuple(int(item) for item in PANEL_IMGSZ_CHOICES)
    if value is None or value == "":
        target = int(fallback)
    else:
        try:
            target = int(float(value))
        except (TypeError, ValueError) as exc:
            allowed = "/".join(str(item) for item in choices)
            raise PanelError(f"推理输入尺寸只能是 {allowed}") from exc
    if target in choices:
        return target
    return min(choices, key=lambda item: abs(item - target))


def _coerce_style(value: Any, fallback: str) -> str:
    """样式：空值用当前配置，未知样式 400（渲染不出来的值不往下传）。"""
    text = str(value or "").strip().lower()
    if not text:
        return fallback if fallback in CENSOR_STYLES else DEFAULT_CENSOR_STYLE
    if text not in CENSOR_STYLES:
        raise PanelError(f"没有这个打码样式：{value}（可选 {'/'.join(CENSOR_STYLES)}）")
    return text


def _clean_boxes(boxes: Any) -> list[tuple[float, float, float, float]]:
    """把页面传来的框收敛成合法框：非数组、缺维度、NaN、0 面积的一律丢掉。"""
    if boxes is None or boxes == "":
        return []
    if isinstance(boxes, Mapping) or not isinstance(boxes, (list, tuple)):
        raise PanelError("框必须是一个数组，形如 [[x1, y1, x2, y2], …]")

    clean: list[tuple[float, float, float, float]] = []
    for candidate in list(boxes)[:MAX_CENSOR_BOXES]:
        if not isinstance(candidate, (list, tuple)) or len(candidate) < 4:
            continue
        try:
            values = [float(value) for value in candidate[:4]]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in values):
            continue
        x1, y1, x2, y2 = values
        if abs(x2 - x1) < 1 or abs(y2 - y1) < 1:
            continue
        clean.append((x1, y1, x2, y2))
    return clean


def _product_suffix(source_suffix: str) -> str:
    """打码产物后缀：jpg/png 照旧，其它（webp/gif/bmp）统一按 JPEG 存，浏览器都认。"""
    return source_suffix if source_suffix in (".jpg", ".jpeg", ".png") else ".jpg"


def _preview_data_url(path: Path) -> tuple[str, int]:
    """把成品图读成 data URL；超过 :data:`PANEL_PREVIEW_MAX_BYTES` 就退 JPEG 85 再编码。

    Returns:
        tuple[str, int]: (data URL, 实际编码后的字节数)。
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PanelError(f"读取预览图失败：{exc}") from exc

    mime = _MIME_BY_SUFFIX.get(path.suffix.lower(), "")
    if mime:
        encoded = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        if len(encoded) <= PANEL_PREVIEW_MAX_BYTES:
            return encoded, len(raw)

    try:
        with Image.open(io.BytesIO(raw)) as image:
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format="JPEG", quality=85)
    except Exception as exc:  # 打码产物读不出来时给页面一句人话，而不是 500
        raise PanelError(f"生成预览失败：{exc}") from exc

    payload = buffer.getvalue()
    return f"data:image/jpeg;base64,{base64.b64encode(payload).decode('ascii')}", len(payload)


def _file_size(path: Path | None) -> int:
    """文件大小；路径为空或读不到时返回 0。"""
    if path is None:
        return 0
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _disk_info(path: Path) -> dict[str, int]:
    """``path`` 所在分区的总量与可用空间；读不到时两个值都是 0（页面显示「读不到」）。

    面板的暂存目录可能还没建出来（插件刚装上、还没上传过图），所以往上找到第一个存在的
    父目录再问——直接对不存在的路径调 ``disk_usage`` 会抛 ``FileNotFoundError``。
    """
    probe = Path(path)
    for _ in range(8):
        try:
            usage = shutil.disk_usage(probe)
        except OSError:
            if probe.parent == probe:
                break
            probe = probe.parent
            continue
        return {"total": int(usage.total), "free": int(usage.free)}
    return {"total": 0, "free": 0}


def _remove_files(item: PanelImage) -> None:
    """删掉一张图的原始暂存与全部打码产物。"""
    item.path.unlink(missing_ok=True)
    for path in item.censored:
        path.unlink(missing_ok=True)
    item.censored.clear()


def _score_note(count: int, coverage: float, would_full: bool, full_area: float) -> str:
    """评分结果的一句话说明（页面直接展示）。"""
    if not count:
        return "没有检出露骨部位，这张图按原样发"
    percent = coverage * 100
    if would_full:
        return (
            f"检出 {count} 处，覆盖 {percent:.1f}%，"
            f"已超过整张打码阈值 {full_area:.2f}，会整张糊"
        )
    return f"检出 {count} 处，按当前外扩会糊这些位置（覆盖 {percent:.1f}%）"


def _censor_note(changed: bool, full: bool, count: int) -> str:
    """打码结果的一句话说明。"""
    if not changed:
        return "没有框或框全都无效，原图未改动"
    if full:
        return f"覆盖面积超过整张阈值，已整张打码（{count} 个框）"
    return f"已糊 {count} 处（含外扩）"


__all__ = ["PanelImage", "PanelService"]
