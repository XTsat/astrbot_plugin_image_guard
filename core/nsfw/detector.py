"""NSFW 检测的公共类型与后端工厂。

检测走 **ONNX Runtime**（权重 ``.onnx``，依赖约 100MB）：装得少、CPU 推理也够快
（实测 960 输入单张约 0.9 秒）。依赖不随插件安装，开启审核后由插件自行补上；
缺失时退化成「不可用」检测器，发图链路照旧，由上层按失败策略兜底。

这里只放与后端无关的契约：检测结果、评分结论、检测器协议。具体推理在
:mod:`core.nsfw.onnx_detector`。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from astrbot.api import logger

from ...domain.constants import (
    DEFAULT_NSFW_IMGSZ,
    DEFAULT_NSFW_THRESHOLD,
    LARGE_BOX_AREA_RATIO,
    LARGE_BOX_MIN_CONFIDENCE,
    NSFW_BOX_KEYWORDS,
    NSFW_IGNORED_KEYWORDS,
    PLUGIN_NAME,
)
from .weights import ModelWeights


@dataclass(frozen=True, slots=True)
class Detection:
    """一个被判定为露骨的部位。"""

    label: str
    confidence: float
    box: tuple[float, float, float, float]

    @property
    def area(self) -> float:
        return max(0.0, self.box[2] - self.box[0]) * max(0.0, self.box[3] - self.box[1])


@dataclass(frozen=True, slots=True)
class NsfwScore:
    """一次评分的结论：0-100 的露骨指数（按检出的露骨面积占比算）。"""

    value: float = 0.0
    coverage: float = 0.0
    detections: tuple[Detection, ...] = ()
    # 检测压根没跑起来（没模型 / 推理报错）。区别于 failed=False 且 detections 为空
    # 的「跑了但图上没检出」——后者是干净的，前者不能当「干净」处理。
    failed: bool = False

    @property
    def boxes(self) -> list[tuple[float, float, float, float]]:
        """给打码用的框列表。"""
        return [item.box for item in self.detections]

    @property
    def labels(self) -> list[str]:
        return sorted({item.label for item in self.detections})

    @classmethod
    def empty(cls) -> NsfwScore:
        """跑过检测，图上没有露骨部位。"""
        return cls()

    @classmethod
    def unavailable(cls) -> NsfwScore:
        """检测没能执行（无模型或推理失败），结论未知。"""
        return cls(failed=True)


class Detector(Protocol):
    """检测器对外只需要这四件事，打码与评分都只依赖它。"""

    @property
    def model_path(self) -> Path | None: ...

    @property
    def input_size(self) -> int | None: ...

    def analyze(self, image_path: Path, *, threshold: float | None = None) -> NsfwScore: ...

    def reset(self) -> None: ...


class NullDetector:
    """运行时依赖缺失时的占位检测器。

    ``onnxruntime``（连同 numpy）是按需安装的，插件刚装上、依赖还没装好时不能因此
    加载失败：这里一律按「没有模型」回答，上层按失败策略处理，不会当干净图放行。
    """

    @property
    def model_path(self) -> Path | None:
        return None

    @property
    def input_size(self) -> int | None:
        return None

    def analyze(self, image_path: Path, *, threshold: float | None = None) -> NsfwScore:
        return NsfwScore.unavailable()

    def reset(self) -> None:
        return None


def create_detector(
    weights: ModelWeights,
    *,
    threshold: float = DEFAULT_NSFW_THRESHOLD,
    imgsz: int = DEFAULT_NSFW_IMGSZ,
    labels: tuple[str, ...] = (),
    task: str = "",
) -> Detector:
    """构造检测器（当前只有 ONNX 实现，保留工厂是为了上层不必知道具体类）。

    Args:
        weights: 权重管理对象，负责「用哪份权重」与「从哪下」。
        threshold: 置信度下限。
        imgsz: 推理输入尺寸。
        labels: 类别顺序覆盖；留空则交给检测器按权重文件名与权重自带 metadata 解析
            （不同上游的类别集合不同，不能在上层写死一份）。
        task: 任务类型覆盖（detect / segment）；留空时取权重预设里的值，再由权重
            metadata 校正——分割导出必须知道这件事，否则会多解出 mask 系数列。
    """
    try:
        from .onnx_detector import OnnxDetector  # 局部 import：避免循环依赖
    except ImportError as exc:  # numpy / onnxruntime 还没装好
        logger.warning(
            f"[{PLUGIN_NAME}] ⚠️ 检测运行时未就绪（{exc}），本次加载不做 NSFW 检测；"
            "开启审核时插件会自动安装依赖，装好后重载即可"
        )
        return NullDetector()

    return OnnxDetector(
        weights=weights,
        threshold=threshold,
        imgsz=imgsz,
        labels=labels or tuple(getattr(weights, "labels", ())),
        task=task or str(getattr(weights, "task", "")),
    )


def is_nsfw_label(label: str) -> bool:
    """模型类别是否属于需要处理的露骨部位。

    用子串匹配，所以 ``nipple``、``nipple_f``、``female_nipple`` 这类带前后缀的写法都认；
    先过一遍 ``NSFW_IGNORED_KEYWORDS`` 否定表：二次元分割档会给出分数高达 0.9 的
    ``female face`` / ``male face``，把脸糊掉既没必要，也会在类无关 NMS 里挤掉重叠的部位框。
    """
    lowered = label.lower()
    if any(keyword in lowered for keyword in NSFW_IGNORED_KEYWORDS):
        return False
    return any(keyword in lowered for keyword in NSFW_BOX_KEYWORDS)


def drop_weak_large_boxes(
    detections: Sequence[Detection],
    width: int,
    height: int,
    *,
    area_ratio: float = LARGE_BOX_AREA_RATIO,
    min_confidence: float = LARGE_BOX_MIN_CONFIDENCE,
) -> list[Detection]:
    """丢掉「框很大但置信度很低」的检出——它们是整张误糊的主要来源。

    模型在表情包、文字截图、纯色画面上常把整块区域当成露骨场景，吐出占半张图的大框，
    置信度却只有 0.03-0.1。这种框一进 :func:`~core.nsfw.coverage.union_coverage` 就能
    轻松把覆盖率顶到整张打码阈值以上，于是一张正常图被整张糊掉。

    真正的露骨部位通常是一两个较小的框；所以这里只对大框收紧：面积占比达到 ``area_ratio``
    且置信度低于 ``min_confidence`` 的框丢弃，其余（小框、以及高置信的大框）原样保留。
    小框不设置信度门槛，仍按检测阈值处理，因此不会漏掉低置信度的真实露骨部位。

    Args:
        detections: 一次推理的检出结果。
        width: 原图宽。
        height: 原图高。
        area_ratio: 多大的框算「大框」，取框面积占整图的比例；``<= 0`` 关闭这条过滤。
        min_confidence: 大框要留下的最低置信度。

    Returns:
        list[Detection]: 过滤后的检出，顺序保持不变。
    """
    if area_ratio <= 0 or width <= 0 or height <= 0:
        return list(detections)

    total = float(width) * float(height)
    kept: list[Detection] = []
    for item in detections:
        x1, y1, x2, y2 = item.box
        ratio = max(0.0, x2 - x1) * max(0.0, y2 - y1) / total
        if ratio >= area_ratio and item.confidence < min_confidence:
            continue
        kept.append(item)
    return kept


__all__ = [
    "Detection",
    "Detector",
    "NsfwScore",
    "NullDetector",
    "create_detector",
    "drop_weak_large_boxes",
    "is_nsfw_label",
]
