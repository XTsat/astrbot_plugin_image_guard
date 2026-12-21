"""常量与默认值。

只放「全局共享、不依赖任何内部模块」的字面量：插件名、审核开关与失败策略的默认值、
打码参数、权重预设表与检测阈值。配置层（:mod:`domain.config`）从这里取默认值，
核心层（:mod:`core.nsfw` / :mod:`core.send_guard`）从这里取参数，两边不互相 import。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

PLUGIN_NAME: Final = "astrbot_plugin_image_guard"
PLUGIN_DISPLAY_NAME: Final = "出图审核"

# ---- 出图审核：开关、失败策略、节奏 ----

DEFAULT_SEND_GUARD_ENABLED: Final = False
# 本地模型检测（第一道闸）的开关：关掉后只跑「大模型检测」（模型审查）；默认开
DEFAULT_MODEL_ENABLED: Final = True
# 检测跑不成 / 超时 / 取不到图时怎么办：blur = 整张糊（不需要模型）；drop = 不发这张；pass = 原图放行
SEND_GUARD_FAIL_MODES: Final = ("blur", "drop", "pass")
DEFAULT_SEND_GUARD_FAIL_MODE: Final = "blur"
DEFAULT_SEND_GUARD_MAX_IMAGES: Final = 8
SEND_GUARD_MAX_IMAGES_LIMIT: Final = 32
DEFAULT_SEND_GUARD_TIMEOUT: Final = 20
SEND_GUARD_TIMEOUT_RANGE: Final = (5, 120)
DEFAULT_SEND_GUARD_NOTICE: Final = False
# 协议端取图是异步的（有些适配器拿到路径后才上传），产物必须留够时间，不能发完就删
SEND_GUARD_FILE_TTL: Final = 3600.0
# 审核结论缓存条数：同一张图在一次会话里常被重发（撤回重发、多会话推送）
SEND_GUARD_CACHE_SIZE: Final = 128
# 临时目录清理间隔（秒）
SEND_GUARD_CLEANUP_INTERVAL: Final = 600.0
# 「已经审核过」的路径登记表上限，满了整体清空（宁可多审一遍，也不能无限涨）
SEND_GUARD_TRUSTED_LIMIT: Final = 512
# 合并转发嵌套上限：正常聊天不会超过两层，设上限防病态数据把递归拖死
SEND_GUARD_MAX_NODE_DEPTH: Final = 3

# ---- 打码（局部打码与整张打码共用）----

CENSOR_STYLES: Final = ("mosaic", "blur", "bar")
DEFAULT_CENSOR_STYLE: Final = "mosaic"
DEFAULT_CENSOR_BLOCK: Final = 14
DEFAULT_CENSOR_PADDING: Final = 12
# 检出并集覆盖整图达到该比例就整张打码；0 = 关闭这条兜底
DEFAULT_FULL_CENSOR_AREA: Final = 0.45
# 单张图最多糊多少个框：模型在噪声图上可能吐上百个重叠框
MAX_CENSOR_BOXES: Final = 64
CENSOR_BLOCK_RANGE: Final = (4, 48)
CENSOR_PADDING_RANGE: Final = (0, 64)

# ---- 取图 ----

# 一部分图床按 UA 拦裸请求，取图带一个常见浏览器 UA
IMAGE_DOWNLOAD_UA: Final = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# 网络取图的体积上限：远端文件不认识、可能被喂一个几百 MB 的下载，先卡一道
# （本地文件不设上限：那是同一台机器上的正常产物，卡了反而会把大图直接拦掉）
IMAGE_MAX_BYTES: Final = 32 * 1024 * 1024

# ---- NSFW 权重：预设、上游与下载 ----

# 权重不随插件分发：几十 MB 的二进制不适合进 git，用不用得到也因人而异。
# 运行时只认 ONNX（依赖 onnxruntime）。
#
# 一份预设要说清四件事：用哪个权重文件、给用户看的文案、这份权重的类别按什么顺序排、
# 从哪几个地址下载。
# 类别必须跟着预设走：不同上游的类别集合与输出通道顺序都不一样（EraX 是五个写实部位，
# 二次元模型只有三个），顺序错位就会把部位打错码，所以推理代码里不再写死一份。
@dataclass(frozen=True, slots=True)
class NsfwModelPreset:
    """一份可选权重：文件名、下拉文案、类别顺序与下载源。

    Attributes:
        filename: 落在 `models/` 下的文件名，也是自动下载的落盘名。
        summary: 给用户看的文案。
        labels: 输出通道对应的类别名，顺序必须与权重一致；空表示让检测器去读权重
            自带的 metadata（都没读到时才退回 ``DEFAULT_NSFW_LABELS``）。
        task: 权重是纯检测（``detect``）还是实例分割（``segment``）。分割导出在类别
            分数后面还挂着 mask 系数列，解析时必须少看这几列。
        sources: 下载地址候选，顺序即降级顺序，支持 ``{filename}`` 占位。
        family: 模型家族（``erax`` / ``anime`` / ``anime_seg``）。
        license: 上游声明的许可协议，供用户自行判断。
        upstream: 上游仓库地址。
        note: 这一档的短板或适用场景，一句话。
        approx_bytes: 还没下载时用来预估体积（下载后以实际文件大小为准）。
    """

    filename: str
    summary: str
    labels: tuple[str, ...] = ()
    task: str = "detect"
    sources: tuple[str, ...] = ()
    family: str = ""
    license: str = ""
    upstream: str = ""
    note: str = ""
    approx_bytes: int = 0


NSFW_TASK_DETECT: Final = "detect"
NSFW_TASK_SEGMENT: Final = "segment"
# Ultralytics 分割导出在类别分数之后固定挂这么多列 mask 系数（对应 32 个原型 mask）
NSFW_MASK_COEFFS: Final = 32

# EraX-NSFW-V1.0 的五个类别（训练数据偏真人照片）
NSFW_ERAX_LABELS: Final = ("anus", "make_love", "nipple", "penis", "vagina")
# deepghs/anime_censor_detection（HuggingFace，仓库标签 MIT）：纯二次元 / 同人图训练。
# 短板要认：它没有 anus、也没有 make_love 这类整体场景，性交画面与后穴会漏检。
NSFW_ANIME_LABELS: Final = ("nipple_f", "penis", "pussy")
# 01miku/anime-nsfw-segm-yolo26：二次元数据训的 YOLO26-seg 权重，类别比 EraX 多两档人脸。
NSFW_ANIME_SEG_LABELS: Final = (
    "anus",
    "nipple",
    "penis",
    "vagina",
    "female face",
    "male face",
    "pubic hair",
)
# 类别顺序完全没线索时的兜底（老权重没有 metadata，硬猜只会猜错，所以按 EraX 走）
DEFAULT_NSFW_LABELS: Final = NSFW_ERAX_LABELS

# 权重发布用的独立 tag：和插件版本解耦，换权重不用动插件版本号
NSFW_ONNX_RELEASE_TAG: Final = "weights-erax-onnx-v1"
NSFW_ONNX_RELEASE_URL: Final = (
    "https://github.com/XTsat/astrbot_plugin_comic_parser/releases/download/"
    + NSFW_ONNX_RELEASE_TAG
    + "/{filename}"
)
# GitHub 直连不通或太慢时的兜底加速代理（第三方公共服务，只做公开权重的中转）。
# 顺序即降级顺序；{url} 会被替换成完整的 GitHub 下载地址。
NSFW_MIRROR_SOURCES: Final = (
    "https://ghfast.top/{url}",
    "https://gh-proxy.com/{url}",
)
# EraX 的下载源：Release 直连 → 两个加速镜像。展开后与预设的 sources 同一格式。
NSFW_ERAX_SOURCES: Final = (
    NSFW_ONNX_RELEASE_URL,
    *(mirror.format(url=NSFW_ONNX_RELEASE_URL) for mirror in NSFW_MIRROR_SOURCES),
)


def _hf_sources(repo: str, path: str) -> tuple[str, str]:
    """HuggingFace 上一份权重的（镜像, 源站）直链。

    这里**不能**用 ``{filename}`` 占位：上游路径是 ``censor_detect_v1.0_n/model.onnx``
    这种「子目录 + model.onnx」形状，与本地落盘名完全不同，拿本地名去拼只会拿到 404。
    """
    return (
        f"https://hf-mirror.com/{repo}/resolve/main/{path}",
        f"https://huggingface.co/{repo}/resolve/main/{path}",
    )


_ERAX_META: Final = {
    "family": "erax",
    "license": "Apache-2.0（上游 EraX-NSFW-V1.0；ONNX 由漫画下载器插件导出）",
    "upstream": "https://huggingface.co/erax-ai/EraX-NSFW-V1.0",
    "note": "写实照片向，带 anus / make_love 等场景类别；真人图首选，二次元图上召回略低于二次元档",
}
_ANIME_META: Final = {
    "family": "anime",
    "license": "MIT（上游仓库标注）",
    "upstream": "https://huggingface.co/deepghs/anime_censor_detection",
    "note": "纯二次元 / 同人图训练，二次元图召回高、体积小；没有 make_love 这类场景类别，真人图召回低",
}
_ANIME_SEG_META: Final = {
    "family": "anime_seg",
    "license": "MIT（上游仓库标注；权重内部另注 Ultralytics AGPL-3.0）",
    "upstream": "https://huggingface.co/01miku/anime-nsfw-segm-yolo26",
    "note": "二次元分割：框最贴边，带 anus / vagina；人脸类别不会被打码",
}


def _erax_preset(filename: str, summary: str, approx_bytes: int) -> NsfwModelPreset:
    """EraX 六档共用的预设构造：类别、下载源与上游元数据只有一套。"""
    return NsfwModelPreset(
        filename=filename,
        summary=summary,
        labels=NSFW_ERAX_LABELS,
        sources=NSFW_ERAX_SOURCES,
        approx_bytes=approx_bytes,
        **_ERAX_META,
    )


_ANIME_REPO: Final = "deepghs/anime_censor_detection"


def _anime_preset(
    filename: str, summary: str, approx_bytes: int, upstream_path: str
) -> NsfwModelPreset:
    """二次元检测档：本地文件名与上游路径分开给。"""
    return NsfwModelPreset(
        filename=filename,
        summary=summary,
        labels=NSFW_ANIME_LABELS,
        sources=_hf_sources(_ANIME_REPO, upstream_path),
        approx_bytes=approx_bytes,
        **_ANIME_META,
    )


_ANIME_SEG_REPO: Final = "01miku/anime-nsfw-segm-yolo26"


def _anime_seg_preset(
    filename: str, summary: str, approx_bytes: int, upstream_path: str
) -> NsfwModelPreset:
    """二次元分割档：本地文件名与上游路径分开给。"""
    return NsfwModelPreset(
        filename=filename,
        summary=summary,
        labels=NSFW_ANIME_SEG_LABELS,
        task=NSFW_TASK_SEGMENT,
        sources=_hf_sources(_ANIME_SEG_REPO, upstream_path),
        approx_bytes=approx_bytes,
        **_ANIME_SEG_META,
    )


NSFW_MODEL_PRESETS: Final[dict[str, NsfwModelPreset]] = {
    "m_fp32": _erax_preset(
        "erax_nsfw_yolo11m.onnx", "写实 · medium fp32（约 77MB，最准最慢）", 80_651_274
    ),
    "m_int8": _erax_preset(
        "erax_nsfw_yolo11m_int8.onnx", "写实 · medium int8（约 20MB）", 20_971_520
    ),
    "s_fp32": _erax_preset(
        "erax_nsfw_yolo11s.onnx", "写实 · small fp32（约 36MB）", 37_748_736
    ),
    "s_int8": _erax_preset(
        "erax_nsfw_yolo11s_int8.onnx",
        "写实 · small int8（约 10MB，默认推荐，真人 / 二次元都能用）",
        10_485_760,
    ),
    "n_fp32": _erax_preset(
        "erax_nsfw_yolo11n.onnx", "写实 · nano fp32（约 10MB，最省）", 10_485_760
    ),
    "n_int8": _erax_preset(
        "erax_nsfw_yolo11n_int8.onnx", "写实 · nano int8（约 3MB）", 3_145_728
    ),
    # 二次元图用这两档：召回比写实模型高得多，而且小得多、快得多
    "anime_n": _anime_preset(
        "anime_censor_v1.0_n.onnx",
        "二次元 · nano（约 12MB，纯二次元图最准）",
        12_104_146,
        "censor_detect_v1.0_n/model.onnx",
    ),
    "anime_s": _anime_preset(
        "anime_censor_v1.0_s.onnx",
        "二次元 · small（约 45MB）",
        44_586_353,
        "censor_detect_v1.0_s/model.onnx",
    ),
    # 二次元分割档：原生输入 640 / 1280，带的是 7 类（含人脸，人脸不打码）
    "anime_seg_n": _anime_seg_preset(
        "anime_seg_nano_x640.onnx",
        "二次元分割 · nano（原生 640 输入，约 6MB，最快）",
        5_902_685,
        "nsfw-anime-nano-x640.onnx",
    ),
    "anime_seg_m": _anime_seg_preset(
        "anime_seg_medium_x1280.onnx",
        "二次元分割 · medium（原生 1280 输入，约 48MB，更准更慢）",
        47_600_269,
        "nsfw-anime-medium-x1280.onnx",
    ),
}
DEFAULT_NSFW_MODEL_PRESET: Final = "s_int8"
NSFW_MODEL_PRESET_KEYS: Final = tuple(NSFW_MODEL_PRESETS)
# 面板下拉的展示顺序：按「泛化程度」排，而不是字典的插入顺序。
# 写实档（EraX）排在最前：它带 anus / make_love 这类场景类别，真人照片与二次元图都能用，
# 是「不知道群里会发什么图」时的默认选择；二次元档召回更专一但缺场景类，排在后面。
NSFW_MODEL_PRESET_ORDER: Final = (
    "s_int8",
    "s_fp32",
    "m_int8",
    "m_fp32",
    "n_int8",
    "n_fp32",
    "anime_n",
    "anime_s",
    "anime_seg_n",
    "anime_seg_m",
)

# 小于这个体积基本可以断定下到的是错误页而不是权重
NSFW_MIN_MODEL_BYTES: Final = 1024 * 1024
# 单个源的总时长上限与「卡住」判定：国内直连 GitHub 常出现连得上但只有几 KB/s 的情况，
# 所以用「多久没收到数据」判死（sock_read），而不是一刀切总时长。
NSFW_MODEL_DOWNLOAD_TIMEOUT: Final = 1800.0
NSFW_DOWNLOAD_CONNECT_TIMEOUT: Final = 20.0
NSFW_DOWNLOAD_READ_TIMEOUT: Final = 45.0

# 类别就是纯部位名，其它导出版本可能带前缀，因此用子串匹配
NSFW_BOX_KEYWORDS: Final = ("make_love", "penis", "vagina", "anus", "nipple", "pussy")
# 命中这些的类别一律不打码：二次元分割档会给出「female face / male face」这类高分类，
# 把脸糊掉既没必要也会顺带糊掉周围的部位；pubic hair 的框常覆盖整片胯部。
NSFW_IGNORED_KEYWORDS: Final = ("face", "pubic hair")

# 实测：露骨画面的置信度常见 0.02-0.2，漫画页里强信号能到 0.5-0.8。
# 0.05 是在 0.03 基础上小幅放宽的折中值：只抬高一点压掉最弱的噪声框，仍保留对低置信度
# 真实露骨部位的召回（别为了消误报把阈值抬到 0.1 以上，那样容易漏拦）。
# 表情包 / 截图上的整张误糊主要由下面的「大框要更高置信度」处理，不靠抬阈值。
DEFAULT_NSFW_THRESHOLD: Final = 0.05
NSFW_THRESHOLD_RANGE: Final = (0.01, 0.3)

# 大框要更高置信度才算数：模型在表情包 / 文字截图上常把整块画面当成「露骨场景」吐一个大框，
# 置信度往往只有 0.03-0.1。框占到整图这个比例以上时，置信度不到 LARGE_BOX_MIN_CONFIDENCE
# 就直接丢弃，免得一个低置信大框把整张正常图糊掉。
# 关键：只对大框收紧，小框永远按 threshold（0.03）处理——真正的露骨部位通常是一两个小框，
# 不会被这条误伤，所以召回不受影响。
LARGE_BOX_AREA_RATIO: Final = 0.15
LARGE_BOX_MIN_CONFIDENCE: Final = 0.20

# 推理输入尺寸：默认 640 时模型常在露骨图上吐一个「覆盖整幅」的粗框，
# 960 下变成几处正常的小框（整张糊 → 局部糊）。1280 反而掉召回。
DEFAULT_NSFW_IMGSZ: Final = 960
NSFW_IMGSZ_RANGE: Final = (320, 1600)

# 权重默认自动下载：打开审核时缺权重就补，装不起来才按失败策略处理
DEFAULT_NSFW_AUTO_DOWNLOAD: Final = True

# ---- 运行时就绪状态 ----

# 检测运行时（onnxruntime）与权重都就绪前，审核按失败策略兜底；状态命令据此提示用户
RUNTIME_STATE_PENDING: Final = "pending"
RUNTIME_STATE_READY: Final = "ready"
RUNTIME_STATE_FAILED: Final = "failed"

# ---- 插件面板（views/panel）----

PANEL_MAX_UPLOAD_BYTES: Final = 16 * 1024 * 1024      # 单张上传上限
PANEL_MODEL_UPLOAD_MAX_BYTES: Final = 256 * 1024 * 1024  # 手动上传权重上限
PANEL_MAX_IMAGES: Final = 24                          # 暂存表最多几张图
PANEL_IMGSZ_CHOICES: Final = (640, 960, 1280)
PANEL_TEMP_TTL: Final = 3600.0                        # 暂存产物保留时长
PANEL_MAX_CENSORED_PER_IMAGE: Final = 4               # 每张图最多留几份打码产物
PANEL_PREVIEW_MAX_BYTES: Final = 4 * 1024 * 1024      # data URL 超过它就退 JPEG 85
CENSOR_STYLE_LABELS: Final = (("mosaic", "马赛克"), ("blur", "高斯模糊"), ("bar", "黑条"))
SEND_GUARD_FAIL_MODE_LABELS: Final = (("blur", "整张糊"), ("drop", "不发这张"), ("pass", "原图放行"))

__all__ = [
    "CENSOR_BLOCK_RANGE",
    "CENSOR_PADDING_RANGE",
    "CENSOR_STYLE_LABELS",
    "CENSOR_STYLES",
    "DEFAULT_CENSOR_BLOCK",
    "DEFAULT_CENSOR_PADDING",
    "DEFAULT_CENSOR_STYLE",
    "DEFAULT_FULL_CENSOR_AREA",
    "DEFAULT_LLM_CACHE_TTL",
    "DEFAULT_LLM_FAIL_ACTION",
    "DEFAULT_LLM_MAX_IMAGES",
    "DEFAULT_LLM_NOTICE",
    "DEFAULT_LLM_TIMEOUT",
    "DEFAULT_MODEL_ENABLED",
    "DEFAULT_NSFW_AUTO_DOWNLOAD",
    "DEFAULT_NSFW_IMGSZ",
    "DEFAULT_NSFW_LABELS",
    "DEFAULT_NSFW_MODEL_PRESET",
    "DEFAULT_NSFW_THRESHOLD",
    "DEFAULT_SEND_GUARD_ENABLED",
    "DEFAULT_SEND_GUARD_FAIL_MODE",
    "DEFAULT_SEND_GUARD_MAX_IMAGES",
    "DEFAULT_SEND_GUARD_NOTICE",
    "DEFAULT_SEND_GUARD_TIMEOUT",
    "IMAGE_MAX_BYTES",
    "LARGE_BOX_AREA_RATIO",
    "LARGE_BOX_MIN_CONFIDENCE",
    "LLM_BLOCKING_CATEGORY",
    "LLM_CACHE_SIZE",
    "LLM_CATEGORIES",
    "LLM_EXTRA_RULES_MAX_CHARS",
    "LLM_EXTRA_RULES_MAX_LINES",
    "LLM_FAIL_ACTIONS",
    "LLM_FAIL_ACTION_LABELS",
    "LLM_MAX_IMAGES_LIMIT",
    "LLM_REVIEW_ACTION_LABELS",
    "LLM_REVIEW_ACTIONS",
    "LLM_TIMEOUT_RANGE",
    "MAX_CENSOR_BOXES",
    "NSFW_IMGSZ_RANGE",
    "NSFW_MIN_MODEL_BYTES",
    "NSFW_MODEL_PRESETS",
    "NSFW_MODEL_PRESET_KEYS",
    "NSFW_MODEL_PRESET_ORDER",
    "NSFW_THRESHOLD_RANGE",
    "NsfwModelPreset",
    "PANEL_IMGSZ_CHOICES",
    "PANEL_MAX_CENSORED_PER_IMAGE",
    "PANEL_MAX_IMAGES",
    "PANEL_MAX_UPLOAD_BYTES",
    "PANEL_MODEL_UPLOAD_MAX_BYTES",
    "PANEL_PREVIEW_MAX_BYTES",
    "PANEL_TEMP_TTL",
    "PLUGIN_DISPLAY_NAME",
    "PLUGIN_NAME",
    "SEND_GUARD_FAIL_MODE_LABELS",
    "SEND_GUARD_FAIL_MODES",
]

# ---- LLM 图像审查 ----
LLM_REVIEW_ACTIONS: Final = ("block", "blur", "pass")
LLM_REVIEW_ACTION_LABELS: Final = (("block", "不发这张"), ("blur", "整张糊"), ("pass", "放行"))
# 审查跑不成（超时 / 报错 / 模型不支持图像）时怎么办：
# pass = 漏过（原图直接照发，也不再跑本地检测）；local = 按本地检测结论处理；
# blur = 整张糊后发出；drop = 不发这张
LLM_FAIL_ACTIONS: Final = ("pass", "local", "blur", "drop")
LLM_FAIL_ACTION_LABELS: Final = (
    ("pass", "漏过（原图照发）"),
    ("local", "按本地结论照发"),
    ("blur", "整张糊后发出"),
    ("drop", "不发这张"),
)
DEFAULT_LLM_FAIL_ACTION: Final = "pass"
# 违规事项 → 中文名 → 默认动作（顺序即提示词里的展示顺序）
LLM_CATEGORIES: Final = (
    ("sexual_explicit", "露骨色情", "blur"),
    ("sexual_suggestive", "软色情", "pass"),
    ("minor_sexual", "涉未成年人性化", "block"),
    ("gore", "血腥猎奇", "block"),
    ("violence", "暴力虐待", "blur"),
    ("illegal_goods", "违禁品", "block"),
    ("privacy", "他人隐私", "block"),
    ("contact_qr", "引流二维码", "blur"),
    ("politics", "政治敏感", "pass"),
    ("other", "其它不当", "pass"),
)
LLM_BLOCKING_CATEGORY: Final = "minor_sexual"          # 默认动作是 block；具体动作由判定口径模板的「动作」列决定
# 默认的「判定口径模板」（每行：key｜名称｜判定口径｜命中动作）。可被 llm.criteria 配置覆盖。
LLM_CRITERIA_DEFAULT: Final = {
    "sexual_explicit": "可见性器官、乳头、性行为、明显性暗示体位",
    "sexual_suggestive": "内衣、泳装、大面积裸露或挑逗性姿势，但没有性行为",
    "minor_sexual": "看起来未成年的性化内容，任何程度都算",
    "gore": "内脏、断肢、尸体、极端伤口",
    "violence": "打斗、虐待、自残、刑具",
    "illegal_goods": "毒品、制毒、武器交易、赌博或诈骗物料",
    "privacy": "身份证件、住址门牌、手机号、私聊记录截图、他人正脸照",
    "contact_qr": "二维码、加群或加好友的联系方式、广告水印",
    "politics": "政治符号、领导人形象、敏感事件画面",
    "other": "你认为不当但不属于上面任何一类",
}
DEFAULT_LLM_CRITERIA: Final = "\n".join(
    f"{key}｜{label}｜{LLM_CRITERIA_DEFAULT.get(key, '')}｜{action}"
    for key, label, action in LLM_CATEGORIES
)
DEFAULT_LLM_SYSTEM_PROMPT: Final = (
    "你是内容安全审查员。用户会给你一张图片，你只判断这张图是否包含被列出的违规事项，"
    "并且只输出一个 JSON 对象。不解释、不寒暄、不用 Markdown、不加代码围栏，"
    "不要输出 JSON 之外的任何字符。"
)
DEFAULT_LLM_PROMPT_TEMPLATE: Final = (
    "请审查这张图片，判断它是否包含下列违规事项。\n"
    "\n"
    "事项表（key｜名称｜判定口径）：\n"
    "{criteria}\n"
    "\n"
    "判定要求：\n"
    "1. 只按图上真实可见的内容判断；不猜测图外信息，也不因为画面有遮挡就认定违规。\n"
    "2. 命中几项就把几项的 key 全部列进 categories，都不命中时 categories 给 []。\n"
    "3. 涉未成年人性化（minor_sexual）只要看起来有可能就必须命中，宁可多报。\n"
    "4. 拿不准属于哪一类但确实不当，用 other；完全正常就给 violation=false。\n"
    "5. severity 取 low / medium / high；confidence 是 0 到 1 之间的小数。\n"
    "6. categories 只能取上面事项表里的 key，不要自造 key，不要输出解释性文字。\n"
    "\n"
    "只输出一个 JSON 对象，不要解释、不要 Markdown、不要代码围栏：\n"
    '{"violation": true, "categories": ["gore"], "severity": "high", '
    '"reason": "一句话说明图中可见的具体内容", "confidence": 0.86}'
)
DEFAULT_LLM_TIMEOUT: Final = 30
LLM_TIMEOUT_RANGE: Final = (5, 120)
DEFAULT_LLM_MAX_IMAGES: Final = 4
LLM_MAX_IMAGES_LIMIT: Final = 16
DEFAULT_LLM_CACHE_TTL: Final = 600
LLM_CACHE_SIZE: Final = 128
LLM_EXTRA_RULES_MAX_LINES: Final = 20
LLM_EXTRA_RULES_MAX_CHARS: Final = 2048
DEFAULT_LLM_NOTICE: Final = False

# ---- 发送渠道（面板「发送渠道」页）----

# 审核链路实际挂接的三个入口：事件发送、主动发送、按会话直推。
# 渠道统计按这三个 key 记账，改名要和 send_hooks / send_guard / channels 一起改。
CHANNEL_EVENT_SEND: Final = "event_send"
CHANNEL_CONTEXT_SEND_MESSAGE: Final = "context_send_message"
CHANNEL_PLATFORM_SEND_BY_SESSION: Final = "platform_send_by_session"

# 渠道状态的显示文案（面板「发送渠道」页用）
CHANNEL_STATE_LABELS: Final = {
    "on": "已接管",
    "partial": "部分接管",
    "off": "未接管",
    "unsupported": "不支持",
}

# 平台适配器「按会话主动推送」（Platform.send_by_session）的实际支持情况。
# 只收录已知不支持或有条件的平台类；没列出的适配器有自己的实现，按「支持」显示。
SEND_BY_SESSION_NOTES: Final = {
    "WeixinOfficialAccountPlatformAdapter": (
        "unsupported",
        "微信公众号不支持主动消息，调用会直接报错",
    ),
    "WecomPlatformAdapter": (
        "partial",
        "企业微信客服模式不支持主动发送，普通应用模式可用",
    ),
}

# 流式发送（AstrMessageEvent.send_streaming）不经过 send，本插件没有包装它。
# 按 AstrBot 4.30 各适配器的实际实现标注流式里的媒体会怎么走：
#   via_send = 流式分片最终仍调 self.send（会被审核）；partial = 部分模式直发平台；
#   direct = 直发平台接口（不会审核）；no_media = 流式直接拒绝媒体（不会漏）
STREAMING_BEHAVIOR: Final = {
    "AgentWakeupEvent": ("via_send", "流式分片走 self.send"),
    "AiocqhttpMessageEvent": ("via_send", "非文本组件最终走 self.send"),
    "DingtalkMessageEvent": ("via_send", "缓冲后统一走 self.send"),
    "DiscordPlatformEvent": ("via_send", "缓冲后统一走 self.send"),
    "LineMessageEvent": ("via_send", "非文本组件走 self.send"),
    "MattermostMessageEvent": ("via_send", "非文本组件走 self.send"),
    "MisskeyPlatformEvent": ("via_send", "非文本组件走 self.send"),
    "SlackMessageEvent": ("via_send", "非文本组件走 self.send"),
    "WecomPlatformEvent": ("via_send", "缓冲后统一走 self.send"),
    "WeixinOCMessageEvent": ("via_send", "非文本组件走 self.send"),
    "WeixinOfficialAccountPlatformEvent": ("via_send", "缓冲后统一走 self.send"),
    "QQOfficialMessageEvent": ("partial", "非 C2C 回退走 self.send；C2C 流式直发平台"),
    "WecomAIBotMessageEvent": ("partial", "部分发送模式直发平台"),
    "LarkMessageEvent": ("direct", "流式里的图片走平台接口直发"),
    "TelegramPlatformEvent": ("direct", "流式里的图片直接调平台接口发送"),
    "WebChatMessageEvent": ("direct", "流式图片直接写入附件"),
    "SatoriPlatformEvent": ("direct", "流式图片转成 HTML 文本发送，同样不过审"),
    "V2MessageEvent": ("no_media", "流式直接拒绝媒体，不会漏"),
}
