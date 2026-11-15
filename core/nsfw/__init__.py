"""本地 NSFW 检测 + 打码：权重管理、YOLO 检测器、局部与整张打码。

这是一个「发送前审一遍、只糊检出部位」的审核插件用的能力层，各子模块互相独立：

- :mod:`weights` 只负责「权重在哪、要不要下载」；
- :mod:`detector` 只负责「这张图里有没有露骨部位、有多露骨」；
- :mod:`censor` 只负责「把给定区域糊掉」；
- :mod:`coverage` 负责「多个框合起来盖了多少」的并集计算；
- :mod:`onnx_detector` 是检测逻辑的 ONNX 实现（不需要 torch）；
- :mod:`deps` 负责按需安装运行时的 onnxruntime。

上层（发送链路）把它们串成「取图 → 检测 → 局部打码 → 放行或按失败策略兜底」。
"""

from .censor import censor_cover, censor_full_image, coverage_ratio
from .coverage import union_coverage
from .detector import (
    Detection,
    Detector,
    NsfwScore,
    NullDetector,
    create_detector,
    is_nsfw_label,
)
from .deps import ensure_onnxruntime, onnxruntime_installed
from .weights import (
    ModelWeights,
    find_model_files,
    labels_for_filename,
    pick_model,
    preset_filename,
    preset_key,
    preset_spec,
)

__all__ = [
    "Detection",
    "Detector",
    "ModelWeights",
    "NsfwScore",
    "NullDetector",
    "censor_cover",
    "censor_full_image",
    "coverage_ratio",
    "create_detector",
    "ensure_onnxruntime",
    "find_model_files",
    "is_nsfw_label",
    "labels_for_filename",
    "onnxruntime_installed",
    "pick_model",
    "preset_filename",
    "preset_key",
    "preset_spec",
    "union_coverage",
]
