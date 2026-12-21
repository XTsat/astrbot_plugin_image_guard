"""ONNX 后端：用 onnxruntime 跑 YOLO 检测，不引入深度学习框架。

只依赖 ``onnxruntime``（约 200M）：实测 960 输入下 CPU 单张约 0.9 秒，够用且装得少。

预处理与后处理必须和 ultralytics 对齐，否则框会整体偏移。几个坑记在这里：

- 缩放要用「半像素中心 + 落回 uint8」的最近邻双线性（等价 ``cv2.INTER_LINEAR``）；
  PIL 的 BILINEAR 会在缩小时抗锯齿，置信度能差 27%（实测 0.385 vs 0.304）。
- 输出前四列永远是 ``cx, cy, w, h``（输入尺寸下的像素坐标），但排布有两种：
  ultralytics 导出是 ``(4 + 类别数, 候选数)``，deepghs 的导出是 ``(候选数, 4 + 类别数)``，
  所以 :meth:`OnnxDetector.decode` 自己判方向，不假设调用方知道用的是哪家权重。
- **分割导出**（``task=segment``）在类别分数后面还挂着 :data:`NSFW_MASK_COEFFS` 列 mask
  系数（可正可负、量级能到 5），另有一条 protos 输出。整行 argmax 会解出上百个「置信度
  大于 4」的假框，所以类别分数只取 ``[4 : 4+类别数]`` 这一段。
  解 mask 再收紧框这条路实测没有收益（分割模型的框本来就是从 mask 回归出来的，
  收紧 0-7% 面积、单图多花约 40% 时间），因此这里只用检测头给的框。
"""

from __future__ import annotations

import ast
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image
from astrbot.api import logger

from ...domain.constants import (
    DEFAULT_NSFW_IMGSZ,
    DEFAULT_NSFW_LABELS,
    DEFAULT_NSFW_THRESHOLD,
    NSFW_MASK_COEFFS,
    NSFW_TASK_DETECT,
    NSFW_TASK_SEGMENT,
    PLUGIN_NAME,
)
from .coverage import union_coverage
from .detector import Detection, NsfwScore, drop_weak_large_boxes, is_nsfw_label
from .weights import ModelWeights

# NMS 的 IoU 门限与单图保留上限，与模型训练时的默认后处理一致
_NMS_IOU = 0.45
_MAX_DETECTIONS = 300
_PAD_VALUE = 114


class _OnnxSession(Protocol):
    """onnxruntime 会话只需要这几件事。"""

    def run(self, output_names: object, input_feed: dict[str, np.ndarray]) -> list[np.ndarray]: ...

    def get_inputs(self) -> list[object]: ...

    def get_modelmeta(self) -> object: ...


@dataclass(slots=True)
class OnnxDetector:
    """:class:`~core.nsfw.detector.Detector` 协议的 ONNX 实现。"""

    weights: ModelWeights
    threshold: float = DEFAULT_NSFW_THRESHOLD
    imgsz: int = DEFAULT_NSFW_IMGSZ
    # 显式指定的类别顺序（预设给的）；留空则加载权重时按「metadata → 预设 → 默认」解析
    labels: tuple[str, ...] = ()
    # 任务类型（detect / segment）；同样允许权重 metadata 校正
    task: str = ""
    _session: _OnnxSession | None = field(default=None, init=False, repr=False)
    _load_failed: bool = field(default=False, init=False, repr=False)
    _imgsz_notice: bool = field(default=False, init=False, repr=False)
    _labels: tuple[str, ...] = field(default=(), init=False, repr=False)
    _task: str = field(default="", init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ---- 可用性 ----

    @property
    def model_path(self) -> Path | None:
        """当前能找到的 ONNX 权重（不加载会话）。"""
        path = self.weights.local_model()
        if path is None or path.suffix.lower() != ".onnx":
            return None
        return path

    @property
    def input_size(self) -> int | None:
        """权重声明的输入边长。

        导出的 ONNX 往往是**固定尺寸**（如 ``[1, 3, 960, 960]``），此时除了这个边长之外
        的任何 ``imgsz`` 都会在推理时报 shape 不匹配，所以上层要么按它给，要么干脆不暴露
        调节；动态尺寸的导出件返回 ``None``。
        """
        session = self._ensure_session()
        if session is None:
            return None
        try:
            shape = session.get_inputs()[0].shape
        except (IndexError, AttributeError):
            return None
        height, width = (shape[2], shape[3]) if len(shape) >= 4 else (None, None)
        if isinstance(height, int) and isinstance(width, int) and height == width:
            return height
        return None

    def reset(self) -> None:
        with self._lock:
            self._session = None
            self._load_failed = False
            self._labels = ()
            self._task = ""

    # ---- 类别 ----

    def _active_labels(self) -> tuple[str, ...]:
        """当前生效的类别顺序，给 ``decode`` 兜底用。"""
        if self._labels:
            return self._labels
        preset_labels = getattr(self.weights, "labels", ())
        return tuple(self.labels) or tuple(preset_labels) or DEFAULT_NSFW_LABELS

    def _resolve_task(self, session: _OnnxSession) -> str:
        """定下任务类型：显式传入 → 权重 metadata → 预设 → 按纯检测处理。"""
        if self.task:
            return self.task
        meta_task = _metadata_task(session)
        if meta_task:
            return meta_task
        return str(getattr(self.weights, "task", "")) or NSFW_TASK_DETECT

    def _resolve_labels(self, session: _OnnxSession) -> tuple[str, ...]:
        """定下类别顺序：显式传入 → 权重 metadata → 预设（按实际权重文件查）→ 默认。

        metadata 排在最前：它是导出时写进权重里的，和这份权重的输出通道天然对齐；
        预设只是「按文件名认」，用户手动换过同名文件时会认错。两者都拿不到才退回默认。
        """
        if self.labels:
            return tuple(self.labels)
        return (
            _metadata_labels(session)
            or tuple(getattr(self.weights, "labels", ()))
            or DEFAULT_NSFW_LABELS
        )

    # ---- 推理 ----

    def analyze(self, image_path: Path, *, threshold: float | None = None) -> NsfwScore:
        """给单张出图打分，返回 :class:`NsfwScore`。"""
        session = self._ensure_session()
        if session is None:
            return NsfwScore.unavailable()

        conf = self.threshold if threshold is None else threshold
        try:
            blob, size, scale, pad = self._preprocess(image_path)
            outputs = session.run(None, {self._input_name(session): blob})
            if not outputs:
                return NsfwScore.empty()
            raw = outputs[0]
        except Exception as exc:
            # onnxruntime 的异常类型注册在它自己的运行时里（不是 RuntimeError 子类），
            # 静态无法列全；这里必须兜住全部，否则单张图的推理异常会打断整轮出图
            logger.warning(f"[{PLUGIN_NAME}] ONNX 推理失败 {Path(image_path).name}: {exc}")
            return NsfwScore.unavailable()

        detections = self.decode(raw, size, scale, pad, conf)
        if not detections:
            return NsfwScore.empty()

        # 低置信大框先在打分前丢掉：否则它们会把覆盖率顶到整张打码阈值，
        # 让表情包 / 截图这类正常图被整张糊（见 drop_weak_large_boxes 的说明）。
        width, height = size
        kept = drop_weak_large_boxes(detections, width, height)
        if not kept:
            return NsfwScore.empty()

        coverage = union_coverage([item.box for item in kept], *size)
        return NsfwScore(
            value=round(coverage * 100, 1),
            coverage=coverage,
            detections=tuple(kept),
        )

    # ---- 预处理 / 后处理（可单测） ----

    def _effective_imgsz(self) -> int:
        """真正要喂给网络的边长。

        固定尺寸的权重（``[1, 3, 960, 960]``）把配置里的尺寸填成别的值会让 session 直接
        报 shape 不匹配、整张图按「检测失败」处理——所以固定尺寸的权重一律按它自己声明的
        边长来，配置值只在动态尺寸的导出件上才作数。
        """
        fixed = self.input_size
        if fixed is not None and fixed != self.imgsz:
            if not self._imgsz_notice:
                self._imgsz_notice = True
                logger.warning(
                    f"[{PLUGIN_NAME}] 权重固定 {fixed} 输入，已忽略配置的推理尺寸 {self.imgsz}；"
                    "这项配置只对动态尺寸的权重有效"
                )
            return fixed
        return self.imgsz

    def _preprocess(
        self, image_path: Path
    ) -> tuple[np.ndarray, tuple[int, int], float, tuple[int, int]]:
        """letterbox 到 imgsz×imgsz，返回 (NCHW blob, 原图尺寸, 缩放比, 左上填充)。"""
        with Image.open(image_path) as image:
            rgb = np.asarray(image.convert("RGB"))

        height, width = rgb.shape[:2]
        if width < 2 or height < 2:
            raise ValueError(f"图片尺寸异常: {width}x{height}")

        imgsz = self._effective_imgsz()
        scale = min(imgsz / width, imgsz / height)
        new_w, new_h = int(round(width * scale)), int(round(height * scale))
        canvas = np.full((imgsz, imgsz, 3), _PAD_VALUE, dtype=np.uint8)
        pad_x, pad_y = (imgsz - new_w) // 2, (imgsz - new_h) // 2
        canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = self._resize_bilinear(
            rgb, new_w, new_h
        )

        blob = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        return blob, (width, height), scale, (pad_x, pad_y)

    @staticmethod
    def _resize_bilinear(image: np.ndarray, new_w: int, new_h: int) -> np.ndarray:
        """复刻 cv2.INTER_LINEAR：半像素中心、无抗锯齿、结果落回 uint8。"""
        src_h, src_w = image.shape[:2]
        ys = np.clip(
            (np.arange(new_h, dtype=np.float32) + 0.5) * (src_h / new_h) - 0.5,
            0,
            src_h - 1,
        )
        xs = np.clip(
            (np.arange(new_w, dtype=np.float32) + 0.5) * (src_w / new_w) - 0.5,
            0,
            src_w - 1,
        )
        y0 = np.floor(ys).astype(np.int32)
        x0 = np.floor(xs).astype(np.int32)
        y1 = np.minimum(y0 + 1, src_h - 1)
        x1 = np.minimum(x0 + 1, src_w - 1)
        wy = (ys - y0)[:, None, None]
        wx = (xs - x0)[None, :, None]

        top = image[y0][:, x0] * (1 - wx) + image[y0][:, x1] * wx
        bottom = image[y1][:, x0] * (1 - wx) + image[y1][:, x1] * wx
        merged = top * (1 - wy) + bottom * wy
        return np.clip(np.rint(merged), 0, 255).astype(np.uint8)

    def decode(
        self,
        raw: np.ndarray,
        size: tuple[int, int],
        scale: float,
        pad: tuple[int, int],
        conf: float,
        labels: tuple[str, ...] = (),
    ) -> list[Detection]:
        """把网络输出解成原图坐标下的露骨部位框（含置信度过滤与 NMS）。

        Args:
            raw: 网络输出（只喂检测那一份），(4+类别数, 候选数) 或 (候选数, 4+类别数) 都认。
            size: 原图尺寸。
            scale: letterbox 缩放比。
            pad: letterbox 左上填充。
            conf: 置信度下限。
            labels: 覆盖类别顺序；留空用本检测器解析出的那份（见 :meth:`_resolve_labels`）。
        """
        names = labels or self._active_labels()
        width, height = size
        pad_x, pad_y = pad

        pred = np.asarray(raw)[0] if np.asarray(raw).ndim == 3 else np.asarray(raw)
        # 统一成 (候选数, 4+类别数)：通道维永远比候选数小得多，候选数极少的极端情况单独兜住
        if pred.shape[0] < pred.shape[1] or pred.shape[1] < 5:
            pred = pred.T

        if pred.shape[1] < 5:
            return []

        class_ids, confidences = self._class_scores(pred, names)
        above = confidences > conf
        if not above.any():
            return []

        rows = pred[above]
        confs = confidences[above]
        ids = class_ids[above]

        # 先剔掉不打码的类别再 NMS：分割模型在人脸上能给到 0.9 分，类无关 NMS 会让这些
        # 高分人脸框把重叠的部位框挤掉，等于自己丢召回
        wanted = np.array(
            [is_nsfw_label(_label_at(int(index), names)) for index in ids], dtype=bool
        )
        rows, confs, ids = rows[wanted], confs[wanted], ids[wanted]
        if not len(rows):
            return []

        cx, cy, bw, bh = rows[:, 0], rows[:, 1], rows[:, 2], rows[:, 3]
        x1 = (cx - bw / 2 - pad_x) / scale
        y1 = (cy - bh / 2 - pad_y) / scale
        x2 = (cx + bw / 2 - pad_x) / scale
        y2 = (cy + bh / 2 - pad_y) / scale
        boxes = np.stack(
            [
                np.clip(x1, 0, width),
                np.clip(y1, 0, height),
                np.clip(x2, 0, width),
                np.clip(y2, 0, height),
            ],
            axis=1,
        )

        keep = self._nms(boxes, confs)[:_MAX_DETECTIONS]
        return [
            Detection(
                label=_label_at(int(ids[index]), names),
                confidence=float(confs[index]),
                box=tuple(float(value) for value in boxes[index]),
            )
            for index in keep
        ]

    def _class_scores(
        self, pred: np.ndarray, names: tuple[str, ...]
    ) -> tuple[np.ndarray, np.ndarray]:
        """每个候选的 (类别下标, 该类分数)。

        分割导出在类别分数后面挂着 ``NSFW_MASK_COEFFS`` 列 mask 系数，把它们一起
        argmax 会解出一堆分数大于 4 的假框，所以按类别数截断。
        """
        columns = pred.shape[1]
        count = len(names) or columns - 4
        # decode 可能在会话加载前被单独调用（评测/单测），所以任务类型现取而不是只看缓存
        task = self._task or self.task or str(getattr(self.weights, "task", ""))
        if task == NSFW_TASK_SEGMENT:
            count = min(count, columns - 4 - NSFW_MASK_COEFFS)
        count = max(1, min(count, columns - 4))

        scores = pred[:, 4 : 4 + count]
        ids = scores.argmax(axis=1)
        return ids, scores[np.arange(len(ids)), ids]

    @staticmethod
    def _nms(
        boxes: np.ndarray, scores: np.ndarray, iou_thr: float = _NMS_IOU
    ) -> list[int]:
        """标准贪心 NMS（类别无关）：同一处被重复检出的框只留最高分的那个。"""
        order = scores.argsort()[::-1]
        keep: list[int] = []
        while order.size:
            current = int(order[0])
            keep.append(current)
            if order.size == 1:
                break

            rest = order[1:]
            xx1 = np.maximum(boxes[current, 0], boxes[rest, 0])
            yy1 = np.maximum(boxes[current, 1], boxes[rest, 1])
            xx2 = np.minimum(boxes[current, 2], boxes[rest, 2])
            yy2 = np.minimum(boxes[current, 3], boxes[rest, 3])
            inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)

            area_current = (boxes[current, 2] - boxes[current, 0]) * (
                boxes[current, 3] - boxes[current, 1]
            )
            area_rest = (boxes[rest, 2] - boxes[rest, 0]) * (
                boxes[rest, 3] - boxes[rest, 1]
            )
            union = np.maximum(area_current + area_rest - inter, 1e-9)
            order = rest[inter / union <= iou_thr]
        return keep

    # ---- 会话 ----

    def _ensure_session(self) -> _OnnxSession | None:
        if self._session is not None:
            return self._session
        if self._load_failed:
            return None

        with self._lock:
            if self._session is not None:
                return self._session
            if self._load_failed:
                return None

            model_path = self.model_path
            if model_path is None:
                logger.info(f"[{PLUGIN_NAME}] 没有可用的 ONNX 权重，本次跳过检测")
                self._load_failed = True
                return None

            try:
                import onnxruntime

                session = onnxruntime.InferenceSession(
                    str(model_path), providers=["CPUExecutionProvider"]
                )
            except ImportError as exc:
                logger.warning(
                    f"[{PLUGIN_NAME}] 未安装 onnxruntime，无法做 NSFW 检测（{exc}）；"
                    "请先 pip install onnxruntime"
                )
                self._load_failed = True
                return None
            except Exception as exc:
                # 权重文件损坏 / 版本不兼容时 onnxruntime 抛的是它自己的异常类，
                # 兜住全部才能让「这份权重坏了」只影响检测，而不是让插件加载失败
                logger.error(f"[{PLUGIN_NAME}] 加载 ONNX 权重失败 {model_path}: {exc}")
                self._load_failed = True
                return None

            self._session = session
            self._task = self._resolve_task(session)
            self._labels = self._resolve_labels(session)
            kind = "分割" if self._task == NSFW_TASK_SEGMENT else "检测"
            logger.info(
                f"[{PLUGIN_NAME}] ONNX {kind}模型已加载: {model_path.name}"
                f"（类别 {'/'.join(self._labels) or '未知'}）"
            )
            return session

    @staticmethod
    def _input_name(session: _OnnxSession) -> str:
        inputs = session.get_inputs()
        return str(getattr(inputs[0], "name", "images"))


def _custom_metadata(session: _OnnxSession) -> dict[str, str]:
    """权重自带的 metadata 表（读不到就是空表）。"""
    try:
        meta = session.get_modelmeta().custom_metadata_map
    except (AttributeError, TypeError, ValueError):
        return {}
    return {str(key): str(value) for key, value in dict(meta).items()}


def _metadata_labels(session: _OnnxSession) -> tuple[str, ...]:
    """读权重自带的类别表。

    Ultralytics 与 deepghs 的导出都会把类别写进 ``metadata_props["names"]``，值是
    Python 字典字面量（``{0: 'nipple_f', ...}``）。读不到就返回空，交给调用方兜底——
    老权重没有这段 metadata，硬猜只会猜错。
    """
    raw = _custom_metadata(session).get("names", "")
    if not raw:
        return ()
    try:
        parsed = ast.literal_eval(raw)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return ()
    if not isinstance(parsed, dict) or not parsed:
        return ()
    try:
        ordered = sorted((int(key), str(value)) for key, value in parsed.items())
    except (TypeError, ValueError):
        return ()
    return tuple(value for _, value in ordered)


def _metadata_task(session: _OnnxSession) -> str:
    """读权重声明的任务类型（``detect`` / ``segment``）；读不到或值不认识时返回空。"""
    task = _custom_metadata(session).get("task", "").strip().lower()
    return task if task in (NSFW_TASK_DETECT, NSFW_TASK_SEGMENT) else ""


def _label_at(index: int, names: tuple[str, ...]) -> str:
    """类别下标 → 类别名；越界返回空串（宁可当作类别不明，也不要 IndexError 打断整张图）。"""
    return names[index] if 0 <= index < len(names) else ""


__all__ = ["OnnxDetector"]
