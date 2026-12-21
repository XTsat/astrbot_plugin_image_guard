"""出图审核：所有要发出的图片先过本地模型，按检出结果打码后再交给协议端。

接管点在「发送」这一层（见 :mod:`core.send_hooks`），这里只做一件事：把一条消息链里的每张图
变成「已经审核过的图」——解码 → 检测 → 打码 → 换回组件。

几条硬约束（都是踩过的坑）：

- 只读不改：别的插件给的可能是它自己数据目录里的文件，打码必须在临时目录的副本上做；
- 产物留够时间：协议端取图是异步的，发完就删会让适配器拿到 404；
- 失败有策略：检测跑不起来时按 ``fail_mode`` 处理，绝不默默把未审核的图放出去；
- 同步推理扔线程：一条消息有几张图就要跑几次推理，串行 + 超时，别把发送链路拖死。

除了本地检测，这里还接了一道**可选的**模型审查（:mod:`core.llm_review`）：读完原图字节、
算完内容哈希之后先问模型「这张图违不违规」，按判定口径模板里的动作决定整张拦下 / 整张糊 /
继续走本地检测。两条路径互不替代——模型判 pass 的图照旧过本地检测，模型没开的时候
整条链路与没有这个功能完全一致（同样的日志、同样的缓存、同样的耗时）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from astrbot.api import logger
from astrbot.api.message_components import Image as ImageComp
from astrbot.api.message_components import Node, Nodes, Plain

from ..domain.constants import (
    LLM_FAIL_ACTION_LABELS,
    DEFAULT_CENSOR_BLOCK,
    DEFAULT_CENSOR_PADDING,
    DEFAULT_CENSOR_STYLE,
    DEFAULT_FULL_CENSOR_AREA,
    DEFAULT_SEND_GUARD_FAIL_MODE,
    DEFAULT_SEND_GUARD_MAX_IMAGES,
    DEFAULT_SEND_GUARD_NOTICE,
    DEFAULT_SEND_GUARD_TIMEOUT,
    IMAGE_DOWNLOAD_UA,
    IMAGE_MAX_BYTES,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    SEND_GUARD_CACHE_SIZE,
    SEND_GUARD_CLEANUP_INTERVAL,
    SEND_GUARD_FAIL_MODES,
    SEND_GUARD_FILE_TTL,
    SEND_GUARD_MAX_NODE_DEPTH,
    SEND_GUARD_TRUSTED_LIMIT,
)
from .llm_review import LLMReviewer, decision_for
from .nsfw import Detector, censor_cover, censor_full_image

if TYPE_CHECKING:
    from ..domain.config import Settings

# 常见图片格式的魔数 → 落盘后缀。审核产物用原图后缀命名，协议端才会按图片处理。
_SUFFIX_BY_MAGIC = (
    (b"\xff\xd8", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"BM", ".bmp"),
)
_IMAGE_MAGICS = (b"\x89PNG", b"GIF8", b"RIFF", b"BM")

# 模型审查「漏过」的标记：表示这张图原样发出，且不再跑本地检测（与「继续本地检测」区分开）
_PASS_ORIGINAL = object()


def _fail_action_text(action: str) -> str:
    """失败策略的中文名（与设置页下拉同源），只用于日志。"""
    for value, label in LLM_FAIL_ACTION_LABELS:
        if value == action:
            return label
    return action
# 模型给的理由进日志前截断：理由可能很长，也可能带换行
_LOG_REASON_LIMIT = 80


def _suffix_for(data: bytes) -> str:
    for magic, suffix in _SUFFIX_BY_MAGIC:
        if data.startswith(magic):
            return suffix
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def _decode_base64(value: str) -> bytes | None:
    """把 base64 文本解成图片二进制；不是图片就返回 None。"""
    text = "".join((value or "").split())
    if len(text) < 64 or len(text) % 4 == 1:
        return None
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        return None
    if data[:2] == b"\xff\xd8" or data[:4] in _IMAGE_MAGICS:
        return data
    return None


async def resolve_image_bytes(ref: str, *, timeout: float) -> bytes | None:
    """把单个图片引用（URL / 本地路径 / ``file://`` / ``base64://``）解成二进制。

    解析不了返回 ``None``，由调用方换下一个候选或按失败策略处理——这里不抛异常，
    因为「取不到图」是发送链路上的常规情形（协议端只给哈希文件名、图床已过期等）。
    """
    cand = (ref or "").strip()
    if not cand:
        return None
    if cand.startswith("base64://"):
        return _decode_base64(cand[len("base64://") :])
    if cand.startswith("file:///"):
        cand = cand[len("file://") :]
    if cand.startswith(("http://", "https://")):
        try:
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=True, trust_env=False
            ) as client:
                response = await client.get(cand, headers={"User-Agent": IMAGE_DOWNLOAD_UA})
                response.raise_for_status()
                if len(response.content) > IMAGE_MAX_BYTES:
                    logger.warning(
                        f"[{PLUGIN_NAME}] 待审核图片超过 "
                        f"{IMAGE_MAX_BYTES // 1048576}MB，按取不到图处理: {cand[:80]}"
                    )
                    return None
                return response.content
        except (httpx.HTTPError, OSError) as exc:
            logger.debug(f"[{PLUGIN_NAME}] 下载待审核图片失败 {cand[:80]}: {exc}")
            return None
    if os.path.isfile(cand):
        # 本地文件不限体积：超大图也要能审核（下载才需要卡上限，避免把远端大文件拉进内存）
        try:
            with open(cand, "rb") as handle:
                return handle.read()
        except OSError as exc:
            logger.debug(f"[{PLUGIN_NAME}] 读取本地待审核图片失败 {cand[:80]}: {exc}")
            return None
    return _decode_base64(cand)


@dataclass(slots=True)
class _Cached:
    """一张图的审核结论：干净（原图照发）、已打码（换成产物）、失败（交策略处理）。"""

    censored: bool = False
    path: Path | None = None
    failed: bool = False


@dataclass(slots=True)
class GuardStats:
    """审核计数器，给状态命令看：一共过了多少张、糊了多少张、失败几次。"""

    passed: int = 0
    censored: int = 0
    failed: int = 0
    dropped: int = 0
    # 模型审查：送审了几张、被它拦下几张（``censored`` 只统计本地局部打码）
    reviewed: int = 0
    blocked: int = 0


@dataclass(slots=True)
class ChannelStats:
    """按发送渠道分的计数：面板「发送渠道」页据此确认这个入口实际有没有在用。"""

    calls: int = 0
    passed: int = 0
    censored: int = 0
    failed: int = 0
    dropped: int = 0
    last_at: float = 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "passed": self.passed,
            "censored": self.censored,
            "failed": self.failed,
            "dropped": self.dropped,
            "last_at": self.last_at,
        }


def _umo_of(event: Any) -> str:
    """取会话来源，只给日志用（事件对象可能不完整，取不到就当空）。"""
    try:
        return str(getattr(event, "unified_msg_origin", "") or "")
    except Exception:
        return ""


def _platform_of(event: Any) -> str:
    try:
        return str(event.get_platform_name() or "")
    except Exception:  # 事件对象可能是不完整的第三方实现，取不到就当空
        return ""


class ImageSendGuard:
    """消息链级别的出图审核。线程安全点：推理与打码都在线程池里串行执行。"""

    def __init__(
        self,
        detector: Detector,
        temp_root: Path,
        *,
        enabled: bool = False,
        model_enabled: bool = True,
        fail_mode: str = DEFAULT_SEND_GUARD_FAIL_MODE,
        max_images: int = DEFAULT_SEND_GUARD_MAX_IMAGES,
        timeout: int = DEFAULT_SEND_GUARD_TIMEOUT,
        notice: bool = DEFAULT_SEND_GUARD_NOTICE,
        style: str = DEFAULT_CENSOR_STYLE,
        block: int = DEFAULT_CENSOR_BLOCK,
        padding: int = DEFAULT_CENSOR_PADDING,
        full_area: float = DEFAULT_FULL_CENSOR_AREA,
        reviewer: LLMReviewer | None = None,
    ) -> None:
        self._detector = detector
        self._dir = Path(temp_root) / "guard"
        self._enabled = enabled
        self._model_enabled = bool(model_enabled)
        self._fail_mode = fail_mode if fail_mode in SEND_GUARD_FAIL_MODES else DEFAULT_SEND_GUARD_FAIL_MODE
        self._max_images = max(0, int(max_images))
        self._timeout = max(1, int(timeout))
        self._notice = notice
        self._style = style
        self._block = block
        self._padding = padding
        self._full_area = full_area
        self._semaphore = asyncio.Semaphore(1)  # 推理串行：并发抢同一个 ONNX session 会互相拖慢
        self._inflight: dict[str, asyncio.Future[_Cached]] = {}
        self._cache: OrderedDict[str, _Cached] = OrderedDict()
        self._trusted: set[str] = set()  # 已处理/已审核过的图，免二次打码
        self._fail_logged = False
        # 模型审查：可选依赖，None / 未启用时整条链路与没有这个功能完全一致
        self._reviewer = reviewer
        self._review_failed_logged = False
        self._last_cleanup = 0.0
        self.stats = GuardStats()
        # 渠道 key → 该入口的审核计数；只记录带 channel 标记的调用（包装层传进来）
        self.channels: dict[str, ChannelStats] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def fail_mode(self) -> str:
        return self._fail_mode

    def set_detector(self, detector: Detector) -> None:
        """运行时依赖或权重刚就绪时换上新检测器（旧的是「不可用」占位器）。"""
        self._detector = detector
        self._fail_logged = False

    def set_reviewer(self, reviewer: LLMReviewer | None) -> None:
        """接上模型审查对象；传 ``None`` 就是关掉这道闸（配置关 / 这版没接上）。"""
        self._reviewer = reviewer
        self._review_failed_logged = False
        if reviewer is not None:
            logger.info(
                f"[{PLUGIN_NAME}] 模型审查已接入：{'开' if reviewer.enabled else '关'}｜"
                f"失败策略 {reviewer.fail_action}"
            )

    def apply_settings(self, settings: Settings) -> None:
        """把新的配置快照热套到这个实例上（面板「设置」页保存后不必重载插件）。

        只替换参数，不动缓存、信任表与统计：同一批图的审核结论不会因为改了个样式就重跑，
        但下一次处理用的确实是新参数。

        Args:
            settings: 已经过 :meth:`Settings.from_config` 收敛的配置快照。
        """
        self._enabled = bool(settings.enable)
        self._model_enabled = bool(settings.model_enable)
        self._fail_mode = (
            settings.fail_mode
            if settings.fail_mode in SEND_GUARD_FAIL_MODES
            else DEFAULT_SEND_GUARD_FAIL_MODE
        )
        self._max_images = max(0, int(settings.max_images))
        self._timeout = max(1, int(settings.timeout))
        self._notice = bool(settings.notice)
        self._style = settings.censor_style
        self._block = int(settings.censor_block)
        self._padding = int(settings.censor_padding)
        self._full_area = float(settings.censor_full_area)
        # 配置换过一轮，下次失败要重新提示一遍
        self._fail_logged = False
        self._review_failed_logged = False
        logger.info(
            f"[{PLUGIN_NAME}] 配置热更新：{'开' if self._enabled else '关'}｜"
            f"失败策略 {self._fail_mode}｜样式 {self._style}"
        )

    def mark_trusted(self, path: Path | str | None) -> None:
        """登记「这张图已经有审核结论」，别的地方（其它插件）已知处理过时调用。

        传图片路径或内容哈希（sha256 十六进制）都行：路径会同时登记原样与绝对路径两种写法，
        哈希原样登记（发送链路读图后用它跳过重复审核）。
        """
        if not path:
            return
        text = str(path).strip()
        if not text:
            return
        self._trusted.add(text)
        try:
            self._trusted.add(str(Path(text).resolve(strict=False)))
        except (OSError, ValueError):
            pass
        if len(self._trusted) > SEND_GUARD_TRUSTED_LIMIT:
            self._trusted.clear()

    async def guard_message(
        self, message: Any, *, event: Any = None, channel: str = ""
    ) -> Any | None:
        """审核一条将要发出的消息；图全被拦下、没有可发内容时返回 ``None``。

        Args:
            message: 待发送的消息链（``.chain`` 里可能有 Image 组件）。
            event: 触发这次发送的事件，只用来取平台名与会话来源写日志。
            channel: 发送渠道 key（见 ``CHANNEL_*`` 常量）；非空时按渠道记一份计数，
                面板据此显示每个入口实际有没有在用。
        """
        if not self._enabled:
            return message
        chain = getattr(message, "chain", None)
        if not isinstance(chain, list) or not chain:
            return message
        self._maybe_cleanup()
        before = (
            self.stats.passed,
            self.stats.censored,
            self.stats.failed,
            self.stats.dropped,
        )
        try:
            new_chain = await self._walk(
                chain, platform=_platform_of(event), umo=_umo_of(event)
            )
        except Exception as exc:
            # 审核内部出错不能把别人的正常消息吞掉：这次按原样发出，但必须留痕
            logger.warning(f"[{PLUGIN_NAME}] 出图审核异常，这条消息按原样发送: {exc}")
            self._note_channel(channel, before)
            return message
        self._note_channel(channel, before)
        if not new_chain:
            return None
        message.chain = new_chain
        return message

    def _note_channel(self, channel: str, before: tuple[int, int, int, int]) -> None:
        """把这次调用带来的计数增量记到对应渠道上（增量取自全局计数器）。"""
        if not channel:
            return
        entry = self.channels.get(channel)
        if entry is None:
            entry = ChannelStats()
            self.channels[channel] = entry
        entry.calls += 1
        entry.passed += self.stats.passed - before[0]
        entry.censored += self.stats.censored - before[1]
        entry.failed += self.stats.failed - before[2]
        entry.dropped += self.stats.dropped - before[3]
        entry.last_at = time.time()

    def channel_snapshot(self) -> dict[str, dict[str, Any]]:
        """各发送渠道的计数快照（给面板「发送渠道」页）。"""
        return {key: value.snapshot() for key, value in self.channels.items()}

    async def _walk(
        self, components: list[Any], *, platform: str, umo: str = "", depth: int = 0
    ) -> list[Any]:
        out: list[Any] = []
        index = 0
        dropped = 0
        review_blocked = 0
        for comp in components:
            if isinstance(comp, Nodes):
                node_chain = await self._walk(
                    comp.nodes, platform=platform, umo=umo, depth=depth + 1
                )
                comp.nodes = [node for node in node_chain if isinstance(node, Node)]
                out.append(comp)
                continue
            if isinstance(comp, Node):
                content = getattr(comp, "content", None)
                if isinstance(content, list) and depth < SEND_GUARD_MAX_NODE_DEPTH:
                    comp.content = await self._walk(
                        content, platform=platform, umo=umo, depth=depth + 1
                    )
                out.append(comp)
                continue
            if not isinstance(comp, ImageComp):
                out.append(comp)
                continue
            index += 1
            # 合并转发里也可能塞 Node，Nodes.nodes 的元素类型在个别实现里不严格
            kept, drop_kind = await self._process_image(
                comp, index=index, platform=platform, umo=umo
            )
            if kept is None:
                if drop_kind == "review":
                    review_blocked += 1
                else:
                    dropped += 1
                continue
            out.append(kept)
        if dropped and self._notice:
            out.append(Plain(f"⚠️ 有 {dropped} 张图片未通过审核，已拦下"))
        # 模型审查的提示是独立开关（llm.notice），不带类别细节，避免教人绕过
        if review_blocked and self._reviewer is not None and self._reviewer.notice:
            out.append(Plain(f"⚠️ 有 {review_blocked} 张图片未通过模型审查，已拦下"))
        return out

    async def _process_image(
        self, comp: ImageComp, *, index: int, platform: str, umo: str = ""
    ) -> tuple[Any | None, str]:
        """审核一张图。

        Returns:
            tuple: ``(结果, 丢弃来源)``。结果为 ``None`` 表示这张图不再发出，丢弃来源是
            ``""``（没丢）/ ``"local"``（本地审核拦下）/ ``"review"``（模型审查拦下）——
            两种拦下在提示语上是分开的开关，所以要能区分。
        """
        path = str(getattr(comp, "path", "") or "")
        if path and self._is_trusted(path):
            return comp, ""

        data = await self._read_bytes(comp)
        if not data:
            return (
                await self._on_failure(comp, "取不到图片内容", platform=platform),
                "local",
            )

        key = hashlib.sha256(data).hexdigest()
        if self._is_trusted(key):
            return comp, ""

        # 第二道闸：模型审查。必须在看本地检测缓存之前——审查结论按图缓存，与本地缓存各自独立。
        handled, reviewed = await self._review_image(
            data=data, key=key, index=index, platform=platform, umo=umo
        )
        if handled:
            if reviewed is _PASS_ORIGINAL:
                # 漏过：审查没跑成但配置要求放行，原图直接发，也不再跑本地检测
                self.stats.passed += 1
                return comp, ""
            return reviewed, "review" if reviewed is None else ""

        entry = self._cache.get(key)
        if entry is None:
            if self._max_images and index > self._max_images:
                return (
                    await self._on_failure(
                        comp, "单条消息图片数超过上限", platform=platform, data=data, key=key
                    ),
                    "local",
                )
            entry = await self._guard_once(key, data)
            self._remember(key, entry)

        if entry.failed:
            self.stats.failed += 1
            return (
                await self._on_failure(
                    comp, "检测没跑成", platform=platform, data=data, key=key
                ),
                "local",
            )
        if entry.censored and entry.path is not None:
            self.stats.censored += 1
            self._trusted.add(str(entry.path))  # 上层再次 send 同一条链时不再糊第二遍
            logger.info(
                f"[{PLUGIN_NAME}] 出图审核：糊掉 1 张图"
                f"{f'（平台 {platform}）' if platform else ''}，产物 {entry.path.name}"
            )
            return ImageComp.fromFileSystem(str(entry.path)), ""
        self.stats.passed += 1
        logger.debug(f"[{PLUGIN_NAME}] 出图审核：这张图没有检出裸露部位，原图发送")
        return comp, ""

    # ---- 第二道闸：模型审查 ----

    async def _review_image(
        self,
        *,
        data: bytes,
        key: str,
        index: int,
        platform: str,
        umo: str = "",
    ) -> tuple[bool, Any | None]:
        """先问一次多模态模型。返回 ``(是否已有结论, 结论组件)``。

        ``(False, None)`` 表示「继续走本地检测」——包括没启用、超出送审上限、模型判 pass、
        以及失败后按 ``local`` 兜底这四种情形；失败后按 ``pass`` 兜底返回 ``(True, _PASS_ORIGINAL)``。
        """
        reviewer = self._reviewer
        if reviewer is None or not reviewer.enabled:
            return False, None
        limit = reviewer.max_images
        if limit and index > limit:
            logger.debug(
                f"[{PLUGIN_NAME}] 模型审查：单条消息第 {index} 张超过送审上限 {limit}，"
                "这张只走本地检测"
            )
            return False, None

        source = self._write_review_source(key, data)
        if source is None:
            return False, None
        try:
            # text_chat 本身是 async，直接在这个事件循环里 await，不需要 to_thread
            verdict = await reviewer.review(source, umo=umo or None)
        except Exception as exc:  # review() 承诺不抛，这里只是双保险
            logger.warning(f"[{PLUGIN_NAME}] 模型审查异常，这张只走本地检测: {exc}")
            return False, None
        finally:
            source.unlink(missing_ok=True)

        self.stats.reviewed += 1
        where = f"，平台 {platform}" if platform else ""
        if verdict.failed:
            return await self._on_review_failure(
                reviewer, verdict.error, data=data, key=key, where=where
            )

        action = decision_for(verdict, reviewer.policy)
        if action == "block":
            self.stats.blocked += 1
            logger.warning(
                f"[{PLUGIN_NAME}] 模型审查拦下一张图片（"
                f"{'、'.join(verdict.categories) or '未分类'}｜{verdict.severity}{where}）："
                f"{verdict.reason[:_LOG_REASON_LIMIT]}"
            )
            return True, None
        if action == "blur":
            return True, await self._blur_whole(
                key, data, reason="模型审查判违规，整张打码后发出"
            )
        logger.debug(
            f"[{PLUGIN_NAME}] 模型审查放行（{'、'.join(verdict.categories) or '无命中'}），"
            "继续本地检测"
        )
        return False, None

    async def _on_review_failure(
        self,
        reviewer: LLMReviewer,
        error: str,
        *,
        data: bytes,
        key: str,
        where: str = "",
    ) -> tuple[bool, Any | None]:
        """模型审查没跑成：大模型检测只管自己，默认把决定权交回本地检测。

        ``local``（默认）：返回 ``(False, None)`` 继续走本地检测——本地检测开着就照常审，
        没开自然放行；大模型失败不替本地做决定。``blur`` / ``drop`` / ``pass`` 是调用方
        在插件配置里显式选的处理方式。
        """
        fail_action = reviewer.fail_action
        if not self._review_failed_logged:
            self._review_failed_logged = True
            logger.warning(
                f"[{PLUGIN_NAME}] ⚠️ 模型审查没跑成（{error or '未知原因'}），"
                f"按「{_fail_action_text(fail_action)}」处理；检查「模型审查 → 提供商」"
                "是否支持图像输入，或调大超时"
            )
        if fail_action == "drop":
            self.stats.blocked += 1
            logger.warning(f"[{PLUGIN_NAME}] 模型审查失败，这张图片按配置拦下{where}")
            return True, None
        if fail_action == "blur":
            return True, await self._blur_whole(
                key, data, reason=f"模型审查没跑成（{error}），整张打码后发出"
            )
        if fail_action == "pass":
            logger.debug(f"[{PLUGIN_NAME}] 模型审查没跑成（{error}），这张按配置漏过（原图照发）")
            return True, _PASS_ORIGINAL
        logger.debug(f"[{PLUGIN_NAME}] 模型审查没跑成（{error}），交给本地检测决定")
        return False, None

    async def _blur_whole(self, key: str, data: bytes, *, reason: str) -> Any | None:
        """整张糊一张图（模型审查的 blur 结论用它，糊完不再跑本地检测）。"""
        entry = await asyncio.to_thread(self._blur_sync, key, data)
        if entry is None or entry.path is None:
            self.stats.blocked += 1
            logger.warning(f"[{PLUGIN_NAME}] {reason}，但整张打码失败，这张拦下")
            return None
        self._trusted.add(str(entry.path))
        logger.info(f"[{PLUGIN_NAME}] {reason}（产物 {entry.path.name}）")
        return ImageComp.fromFileSystem(str(entry.path))

    def _write_review_source(self, key: str, data: bytes) -> Path | None:
        """把**打码前**的原始字节落到临时文件：``text_chat`` 只吃路径/URI，不吃 bytes。"""
        try:
            self._prepare_dir()
            path = self._dir / f"{key[:16]}-review{_suffix_for(data)}"
            path.write_bytes(data)
            return path
        except OSError as exc:
            logger.debug(f"[{PLUGIN_NAME}] 模型审查：写临时图失败，这张只走本地检测: {exc}")
            return None

    async def _guard_once(self, key: str, data: bytes) -> _Cached:
        """同一张图在同一时刻只跑一次推理：并发来的调用共享同一个 future。"""
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._run_guard(key, data))
            self._inflight[key] = task
            task.add_done_callback(lambda _task, _key=key: self._inflight.pop(_key, None))
        return await asyncio.shield(task)

    async def _run_guard(self, key: str, data: bytes) -> _Cached:
        async with self._semaphore:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._guard_sync, key, data),
                    timeout=float(self._timeout),
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[{PLUGIN_NAME}] 出图审核超时（>{self._timeout} 秒），按失败策略处理"
                )
                return _Cached(failed=True)
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 出图审核失败: {exc}")
                return _Cached(failed=True)

    def _guard_sync(self, key: str, data: bytes) -> _Cached:
        if not self._model_enabled:
            # 本地模型检测开关关了：交给「大模型检测」的结论（没有就原图通过）
            return _Cached()
        if self._detector.model_path is None:
            return _Cached(failed=True)

        self._prepare_dir()
        suffix = _suffix_for(data)
        source = self._dir / f"{key[:16]}-src{suffix}"
        target = self._dir / f"{key[:16]}{suffix}"
        try:
            source.write_bytes(data)
            score = self._detector.analyze(source)
            if score.failed:
                return _Cached(failed=True)
            boxes = score.boxes
            if not boxes:
                return _Cached()
            shutil.copyfile(source, target)
            changed, _coverage = censor_cover(
                target,
                boxes,
                style=self._style,
                block=self._block,
                padding=self._padding,
                full_area=self._full_area,
            )
            if not changed:
                target.unlink(missing_ok=True)
                return _Cached()
            return _Cached(censored=True, path=target)
        finally:
            source.unlink(missing_ok=True)

    def _blur_sync(self, key: str, data: bytes) -> _Cached | None:
        """整张糊：检测不可用时的兜底，只需要 Pillow，不需要模型。"""
        self._prepare_dir()
        suffix = _suffix_for(data)
        source = self._dir / f"{key[:16]}-raw{suffix}"
        target = self._dir / f"{key[:16]}{suffix}"
        try:
            source.write_bytes(data)
            shutil.copyfile(source, target)
            censor_full_image(
                target, style=self._style, block=max(self._block, DEFAULT_CENSOR_BLOCK)
            )
            return _Cached(censored=True, path=target)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 整张打码失败，这张图将被拦下: {exc}")
            target.unlink(missing_ok=True)
            return None
        finally:
            source.unlink(missing_ok=True)

    async def _on_failure(
        self,
        comp: ImageComp,
        reason: str,
        *,
        platform: str = "",
        data: bytes | None = None,
        key: str = "",
    ) -> Any | None:
        where = f"，平台 {platform}" if platform else ""
        if self._fail_mode == "pass":
            if not self._fail_logged:
                self._fail_logged = True
                logger.warning(
                    f"[{PLUGIN_NAME}] ⚠️ 出图审核失败（{reason}），按「原图放行」处理；"
                    "检查权重与 onnxruntime 后重载插件"
                )
            return comp
        if self._fail_mode == "blur" and data:
            entry = await asyncio.to_thread(
                self._blur_sync, key or hashlib.sha256(data).hexdigest(), data
            )
            if entry is not None and entry.path is not None:
                logger.info(f"[{PLUGIN_NAME}] 出图审核未完成（{reason}），已整张打码后发出")
                self._trusted.add(str(entry.path))
                return ImageComp.fromFileSystem(str(entry.path))
        self.stats.dropped += 1
        logger.warning(f"[{PLUGIN_NAME}] 出图审核拦下一张图片（{reason}{where}）")
        return None

    async def _read_bytes(self, comp: ImageComp) -> bytes | None:
        refs: list[str] = []
        for attr in ("url", "path", "file"):
            value = str(getattr(comp, attr, "") or "").strip()
            if value and value not in refs:
                refs.append(value)
        for ref in refs:
            try:
                data = await resolve_image_bytes(ref, timeout=float(self._timeout))
            except Exception as exc:
                logger.debug(f"[{PLUGIN_NAME}] 出图审核取图失败 {ref[:80]}: {exc}")
                continue
            if data:
                return data
        return None

    def _is_trusted(self, value: str) -> bool:
        return bool(value) and value in self._trusted

    def _remember(self, key: str, entry: _Cached) -> None:
        self._cache[key] = entry
        while len(self._cache) > SEND_GUARD_CACHE_SIZE:
            self._cache.popitem(last=False)

    def _maybe_cleanup(self) -> None:
        """定期清掉过期的审核产物：协议端取图是异步的，留不够时间会 404。"""
        now = time.time()
        if now - self._last_cleanup < SEND_GUARD_CLEANUP_INTERVAL:
            return
        self._last_cleanup = now
        if not self._dir.is_dir():
            return
        for path in self._dir.iterdir():
            try:
                if path.is_file() and now - path.stat().st_mtime > SEND_GUARD_FILE_TTL:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def _prepare_dir(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)

    def describe(self) -> str:
        """给状态命令用的一行摘要。"""
        parts = [
            f"{PLUGIN_DISPLAY_NAME}：{'开' if self._enabled else '关'}",
            f"失败策略 {self._fail_mode}",
            f"本次已通过 {self.stats.passed} / 打码 {self.stats.censored} / "
            f"失败 {self.stats.failed} / 拦下 {self.stats.dropped}",
            f"模型审查 {self.stats.reviewed} 张（拦下 {self.stats.blocked}）",
        ]
        return "，".join(parts)


__all__ = ["GuardStats", "ImageSendGuard", "resolve_image_bytes"]
