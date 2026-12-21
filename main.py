"""出图审核 —— 机器人要发出的每一张图片，先过本地 NSFW 检测，只糊检出部位再发。

这个插件不产出任何图片，它接管 AstrBot 的**发送层**：插件回复、LLM 回复、LLM 主动发图、
``context.send_message`` 主动推送（含定时任务与跨会话）都在这里被拦一次。命令层只有一条
管理指令，真正的审核在 `core/send_guard.py`，包装与还原在 `core/send_hooks.py`。

第二道闸（可选）是模型审查：``core/llm_review.py`` 把整张图交给能看图的模型，按「违规事项」
决定不发 / 整张糊 / 放行。它默认关闭，关着的时候发送链路与没有这个功能完全一致。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools, register

try:  # 插件视图 Web API 是可选能力：老版本 AstrBot 没有这个模块时只跳过面板
    from astrbot.api import web as plugin_web
except ImportError:  # pragma: no cover - 只在老版本 AstrBot 上走到
    plugin_web = None

from .core.llm_review import LLMReviewer
from .core.nsfw import ModelWeights, create_detector, ensure_onnxruntime, onnxruntime_installed
from .core.panel import PanelService
from .core.service import ImageGuardServiceImpl
from .core.send_guard import ImageSendGuard
from .core.send_hooks import OutgoingSendHooks
from .service_protocol import ImageGuardService
from .domain.config import Settings
from .domain.constants import (
    LLM_FAIL_ACTION_LABELS,
    NSFW_MODEL_PRESETS,
    PANEL_MAX_UPLOAD_BYTES,
    PANEL_MODEL_UPLOAD_MAX_BYTES,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    RUNTIME_STATE_FAILED,
    RUNTIME_STATE_PENDING,
    RUNTIME_STATE_READY,
)
from .domain.errors import PanelError

PLUGIN_AUTHOR = "XTsat"
PLUGIN_DESC = "让机器人发出的每一张图片都先过本地 NSFW 检测，只糊检出部位再发；检测不可用时不静默放行"
PLUGIN_VERSION = "v0.2.1"
PLUGIN_REPO = "https://github.com/XTsat/astrbot_plugin_image_guard"


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESC, PLUGIN_VERSION, PLUGIN_REPO)
class ImageGuardPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: AstrBotConfig | dict = config or {}
        self.settings = Settings.from_config(self.config)
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.models_dir = data_dir / "models"
        self.temp_root = data_dir / "temp"
        self.model_weights = ModelWeights(
            self.models_dir,
            preset=self.settings.model_preset,
            auto_download=self.settings.model_auto_download,
        )
        self.detector = self._build_detector()
        # 第二道闸：模型审查。构造好就套一遍配置，保证「没启用」时状态命令/面板读到的也是真值
        self.reviewer = LLMReviewer(
            provider_resolver=self._resolve_review_provider,
            settings_getter=lambda: self.settings,
            cache_ttl=lambda: int(self.settings.llm_cache_ttl),
        )
        self.reviewer.apply_settings(self.settings)
        self.send_guard = ImageSendGuard(
            self.detector,
            self.temp_root,
            enabled=self.settings.enable,
            model_enabled=self.settings.model_enable,
            fail_mode=self.settings.fail_mode,
            max_images=self.settings.max_images,
            timeout=self.settings.timeout,
            notice=self.settings.notice,
            style=self.settings.censor_style,
            block=self.settings.censor_block,
            padding=self.settings.censor_padding,
            full_area=self.settings.censor_full_area,
            reviewer=self.reviewer,
        )
        self.send_hooks = OutgoingSendHooks(self.send_guard)
        # 运行时状态：权重与 onnxruntime 都是后台准备的，状态命令据此提示用户
        self.runtime_state = RUNTIME_STATE_PENDING if self.settings.enable else RUNTIME_STATE_FAILED
        self.model_path: Path | None = None
        self._prepare_task: asyncio.Task[None] | None = None
        # 插件视图 views/panel：复用同一套检测器与打码实现，参数由页面自带；与审核开关无关
        self.panel = PanelService(
            self.temp_root,
            self.models_dir,
            weights=self.model_weights,
            guard=self.send_guard,
            hooks=self.send_hooks,
            settings_getter=lambda: self.settings,
            settings_saver=self._apply_settings,
            detector_factory=self._panel_detector_factory,
            plugin_meta={
                "name": PLUGIN_NAME,
                "display_name": PLUGIN_DISPLAY_NAME,
                "version": PLUGIN_VERSION,
            },
            config_getter=lambda: self.config,
            providers_getter=self._review_provider_options,
            platforms_getter=self._platform_instances,
            runtime_config_getter=self._runtime_config,
        )
        self.panel.set_reviewer(self.reviewer)
        # 插件间服务（AstrBot 4.30.4+）：检测 / 打码 / 模型审查对外暴露，见 service_protocol.py
        self.image_service = ImageGuardServiceImpl(
            settings_getter=lambda: self.settings,
            detector_getter=lambda: self.detector,
            reviewer=self.reviewer,
            temp_root=self.temp_root,
            trust=self.send_guard.mark_trusted,
        )

    async def _resolve_review_provider(self, provider_id: str | None = None) -> Any | None:
        """模型审查用哪个 provider：配置指定了就用它，留空就用当前会话的对话模型。

        拿不到就返回 ``None``（审查会按 ``llm.fail_action`` 兜底），绝不在这里抛异常。
        """
        try:
            if provider_id:
                return self.context.get_provider_by_id(str(provider_id))
            return await self.context.get_using_provider_async()
        except Exception as exc:  # 提供商被删/类型不对/管理器未就绪
            logger.warning(f"[{PLUGIN_NAME}] 取模型审查用的提供商失败: {exc}")
            return None

    def _review_provider_options(self) -> list[Any]:
        """面板「模型审查」页的提供商下拉数据源（只读清单，不做能力判断）。"""
        try:
            return list(self.context.get_all_providers() or [])
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 取提供商清单失败: {exc}")
            return []

    def _platform_instances(self) -> list[Any]:
        """面板「发送渠道」页用的平台实例清单（读不到就当没有，页面照实显示）。"""
        try:
            return list(self.context.platform_manager.platform_insts or [])
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 取平台实例清单失败: {exc}")
            return []

    def _runtime_config(self) -> Any:
        """AstrBot 运行时配置（面板只读流式回复开关，读不到就不显示这一条）。"""
        try:
            return self.context.get_config()
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 取 AstrBot 运行时配置失败: {exc}")
            return {}

    def _build_detector(self):
        return create_detector(
            self.model_weights,
            threshold=self.settings.model_threshold,
            imgsz=self.settings.model_imgsz,
        )

    def _provide_service(self) -> None:
        """把图片审核 / 打码能力注册为插件服务（AstrBot 4.30.4+ 才有的接口）。

        与出图审核开关无关：这是其它插件显式调用的能力，不是自动拦截。注册失败只记日志，
        不能让插件加载失败（老版本 AstrBot 没有 ``context.service``）。
        """
        registry = getattr(self.context, "service", None)
        if registry is None:
            logger.warning(
                f"[{PLUGIN_NAME}] 当前 AstrBot 没有插件服务接口（需要 4.30.4+），不对外提供审核服务"
            )
            return
        try:
            registry.provide((ImageGuardService, self.image_service))
        except Exception as exc:  # 重复注册 / 契约不合法等：只告警，不影响其它功能
            logger.warning(f"[{PLUGIN_NAME}] 注册插件服务 image-guard 失败: {exc}")
            return
        logger.info(
            f"[{PLUGIN_NAME}] 已注册插件服务 image-guard（image-guard 四个方法：detect / censor / review / moderate）"
        )

    async def initialize(self) -> None:
        """插件加载：先注册插件面板接口（与审核开关无关），再接管发送链路并准备运行时。"""
        # 面板是测试工具：审核关着也要能用，所以注册不能挂在 enable 判断后面
        self._register_panel_apis()
        self._provide_service()

        if not self.settings.enable:
            logger.info(
                f"[{PLUGIN_NAME}] 出图审核默认关闭；在面板「设置 → 开关」里打开「总开关」后重载即可生效"
            )
            return

        self._install_hooks()
        self._prepare_task = asyncio.create_task(self._prepare_runtime())

    async def terminate(self) -> None:
        """卸载/重载必须还原发送入口，否则旧包装一直引用旧实例，重新加载会叠第二层。

        面板的暂存与在跑的权重下载也一并收掉：它们只服务于这次加载。
        """
        task = self._prepare_task
        self._prepare_task = None
        if task is not None and not task.done():
            task.cancel()
        self.panel.close()
        self.send_hooks.uninstall()
        logger.info(f"[{PLUGIN_NAME}] 已还原发送入口，出图审核停止")

    # ---- 接管 ----

    def _install_hooks(self) -> None:
        if self.send_hooks.active:
            return
        try:
            installed = self.send_hooks.install()
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] ❌ 接管发送入口失败: {exc}")
            return
        if installed <= 0:
            logger.error(
                f"[{PLUGIN_NAME}] ❌ 没有找到任何可接管的发送入口，出图审核不会生效"
            )
            return
        logger.info(
            f"[{PLUGIN_NAME}] 已接管 {installed} 个发送入口；失败策略：{self.settings.fail_mode}"
        )

    def _refresh_hooks(self) -> None:
        if not self.send_hooks.active:
            return
        try:
            total = self.send_hooks.refresh()
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 复检发送入口失败: {exc}")
            return
        logger.info(f"[{PLUGIN_NAME}] 复检完成：共接管 {total} 个发送入口")

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        """AstrBot 启动完成后才加载的适配器，靠这里补扫。"""
        self._refresh_hooks()
        if self.settings.enable and self._prepare_task is None:
            self._prepare_task = asyncio.create_task(self._prepare_runtime())

    @filter.on_platform_loaded()
    async def on_platform_loaded(self) -> None:
        """新平台实例上线时补扫一次，覆盖后加载的第三方适配器。"""
        self._refresh_hooks()

    # ---- 运行时准备 ----

    async def _prepare_runtime(self) -> None:
        """按需安装 onnxruntime → 下载权重 → 换上新检测器；失败只降级，不影响加载。"""
        try:
            if not await ensure_onnxruntime():
                self.runtime_state = RUNTIME_STATE_FAILED
                logger.warning(
                    f"[{PLUGIN_NAME}] ⚠️ 检测运行时不可用，出图审核将按"
                    f"「{self.settings.fail_mode}」处理；装好依赖后重载插件即可"
                )
                return

            path, downloaded = await self.model_weights.ensure()
            self.model_path = path
            if path is None:
                self.runtime_state = RUNTIME_STATE_FAILED
                logger.warning(
                    f"[{PLUGIN_NAME}] ⚠️ 没有可用权重（自动下载："
                    f"{'开' if self.settings.model_auto_download else '关'}），出图审核将按"
                    f"「{self.settings.fail_mode}」处理；把 .onnx 放进 {self.models_dir} 后重载插件"
                )
                return

            self.detector = self._build_detector()
            self.send_guard.set_detector(self.detector)
            self.runtime_state = RUNTIME_STATE_READY
            logger.info(
                f"[{PLUGIN_NAME}] 检测就绪：{path.name}"
                f"{'（本次自动下载）' if downloaded else ''}，"
                f"档位 {self.settings.model_preset}，阈值 {self.settings.model_threshold}，"
                f"输入 {self.settings.model_imgsz}"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.runtime_state = RUNTIME_STATE_FAILED
            logger.error(f"[{PLUGIN_NAME}] ❌ 准备检测运行时失败: {exc}")

    # ---- 插件面板（views/panel）----

    def _panel_detector_factory(self, preset: str, threshold: float, imgsz: int):
        """面板每次评分都新构造一个检测器：页面才能在同一张图上切档位/阈值/输入尺寸。

        ``auto_download=False``：测试页不该在背后替用户下几十 MB 权重，缺权重就照实回
        ``failed=true``，让用户去「模型」页自己决定。
        """
        return create_detector(
            ModelWeights(self.models_dir, preset=preset, auto_download=False),
            threshold=threshold,
            imgsz=imgsz,
        )

    def _apply_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        """面板「设置」页的落盘 + 热应用：写配置 → save_config → 重建快照 → 换发送入口。

        Returns:
            dict: ``{"reloaded": bool, "message": str}``，页面据此提示「要不要等后台准备」。
        """
        previous = self.settings
        for path, value in dict(values or {}).items():
            parts = [part for part in str(path).split(".") if part]
            if not parts:
                continue
            node: Any = self.config
            for part in parts[:-1]:
                child = node.get(part) if isinstance(node, dict) else None
                if not isinstance(child, dict):  # 老配置可能还没有这个分组
                    child = {}
                    node[part] = child
                node = child
            node[parts[-1]] = value

        save = getattr(self.config, "save_config", None)
        if callable(save):
            try:
                save()
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 保存插件配置失败: {exc}")

        self.settings = Settings.from_config(self.config)
        # 先换审核参数：即使后面重建检测器失败，样式/开关这些也已经生效
        self.send_guard.apply_settings(self.settings)
        self.reviewer.apply_settings(self.settings)

        model_changed = (
            self.settings.model_preset,
            self.settings.model_threshold,
            self.settings.model_imgsz,
            self.settings.model_auto_download,
        ) != (
            previous.model_preset,
            previous.model_threshold,
            previous.model_imgsz,
            previous.model_auto_download,
        )

        if self.settings.enable:
            self._install_hooks()
        else:
            self.send_hooks.uninstall()
            logger.info(f"[{PLUGIN_NAME}] 面板关闭了出图审核，已还原发送入口")

        # 档位/阈值/输入尺寸变了，旧检测器带的还是老参数，必须重建
        if model_changed:
            self.model_weights = ModelWeights(
                self.models_dir,
                preset=self.settings.model_preset,
                auto_download=self.settings.model_auto_download,
            )
            self.detector = self._build_detector()
            self.send_guard.set_detector(self.detector)

        reloaded = False
        needs_prepare = self.settings.enable and (
            model_changed or self._prepare_task is None or self._prepare_task.done()
        )
        if needs_prepare:
            # 换了档位就该丢掉上一轮还在跑的准备任务，否则它会把旧权重的结论写回状态
            stale = self._prepare_task
            if stale is not None and not stale.done():
                stale.cancel()
            self.runtime_state = RUNTIME_STATE_PENDING
            self._prepare_task = asyncio.create_task(self._prepare_runtime())
            reloaded = True

        if not self.settings.enable:
            message = "已保存并生效：出图审核已关闭，发送入口已还原"
        elif model_changed:
            message = "已保存：模型档位/阈值/输入尺寸变了，正在后台重建检测器"
        else:
            message = "已保存并热应用：审核参数已按新配置生效"
        logger.info(f"[{PLUGIN_NAME}] 面板保存配置：{message}")
        return {"reloaded": reloaded, "message": message}

    def _register_panel_apis(self) -> None:
        """注册 views/panel 需要的接口；老版本 AstrBot 没有这套能力时只跳过面板。"""
        if plugin_web is None:
            logger.info(f"[{PLUGIN_NAME}] 当前 AstrBot 没有 astrbot.api.web，插件面板不可用")
            return
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            logger.info(f"[{PLUGIN_NAME}] 当前 AstrBot 不支持插件视图 Web API，插件面板不可用")
            return

        routes: list[tuple[str, Callable[[], Any], list[str], str]] = [
            (
                f"/{PLUGIN_NAME}/panel/describe",
                self.api_panel_describe,
                ["GET"],
                "插件面板：首屏元信息（运行时、档位、打码默认值与上限）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/upload",
                self.api_panel_upload,
                ["POST"],
                "插件面板：上传一张待测图片",
            ),
            (
                f"/{PLUGIN_NAME}/panel/score",
                self.api_panel_score,
                ["POST"],
                "插件面板：按档位/阈值/输入尺寸给图打分",
            ),
            (
                f"/{PLUGIN_NAME}/panel/censor",
                self.api_panel_censor,
                ["POST"],
                "插件面板：按框打码并返回 data URL 预览",
            ),
            (
                f"/{PLUGIN_NAME}/panel/review",
                self.api_panel_review,
                ["POST"],
                "插件面板：对这张图跑一次模型审查",
            ),
            (
                f"/{PLUGIN_NAME}/panel/download",
                self.api_panel_download,
                ["GET"],
                "插件面板：下载最近一次打码产物",
            ),
            (
                f"/{PLUGIN_NAME}/panel/images/delete",
                self.api_panel_image_delete,
                ["POST"],
                "插件面板：释放一张暂存图片",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models",
                self.api_panel_models,
                ["GET"],
                "插件面板：权重档位清单与下载进度",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/download",
                self.api_panel_model_download,
                ["POST"],
                "插件面板：后台下载指定档位的权重",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/status",
                self.api_panel_model_status,
                ["GET"],
                "插件面板：权重下载进度与安装情况",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/upload",
                self.api_panel_model_upload,
                ["POST"],
                "插件面板：手动上传 .onnx 权重（先暂存）",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/install",
                self.api_panel_model_install,
                ["POST"],
                "插件面板：把上传的权重装成指定档位",
            ),
            (
                f"/{PLUGIN_NAME}/panel/models/delete",
                self.api_panel_model_delete,
                ["POST"],
                "插件面板：删除指定档位已安装的权重",
            ),
            (
                f"/{PLUGIN_NAME}/panel/status",
                self.api_panel_status,
                ["GET"],
                "插件面板：运行时、审核、模型与暂存状态",
            ),
            (
                f"/{PLUGIN_NAME}/panel/channels",
                self.api_panel_channels,
                ["GET"],
                "插件面板：出图发送渠道与实际接管状态",
            ),
            (
                f"/{PLUGIN_NAME}/panel/settings",
                self.api_panel_settings,
                ["GET", "POST"],
                "插件面板：读取 / 保存插件配置（保存后热应用）",
            ),
        ]
        registered = 0
        for route, handler, methods, desc in routes:
            try:
                register_api(route, handler, methods, desc)
                registered += 1
            except Exception as exc:  # 单个路由注册失败不该拖垮插件加载
                logger.warning(f"[{PLUGIN_NAME}] 注册面板接口 {route} 失败: {exc}")
        logger.info(f"[{PLUGIN_NAME}] 已注册 {registered}/{len(routes)} 个插件面板接口")

    # ---- 插件面板：接口层 ----

    async def _panel_guard(self, action: Callable[[], Any], *, status: int = 400) -> Any:
        """统一的响应收口：PanelError → 4xx，未预期异常记日志后 500，细节不进响应体。"""
        if plugin_web is None:
            logger.error(f"[{PLUGIN_NAME}] 插件面板接口被调用，但当前 AstrBot 没有 web 能力")
            return {"status": "error", "message": "当前 AstrBot 不支持插件面板"}
        try:
            result = action()
            if inspect.isawaitable(result):
                result = await result
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=status)
        except Exception as exc:
            logger.exception(f"[{PLUGIN_NAME}] 插件面板接口异常: {exc}")
            return plugin_web.error_response("面板操作失败，详情看 AstrBot 日志", status_code=500)
        return plugin_web.json_response({"status": "ok", "data": result})

    async def _panel_payload(self) -> dict[str, Any]:
        """读 JSON 请求体；不是对象就按 400 处理（入参一律不可信）。"""
        if plugin_web is None:
            raise PanelError("当前 AstrBot 不支持插件面板")
        payload = await plugin_web.request.json(default={})
        if not isinstance(payload, dict):
            raise PanelError("请求体必须是 JSON 对象")
        return payload

    async def api_panel_describe(self) -> Any:
        """首屏：能选哪些档位、各项默认值是多少、有哪些上限。"""
        return await self._panel_guard(self.panel.describe)

    async def api_panel_upload(self) -> Any:
        """收一张图进暂存表，返回 id 与原始尺寸（体积自己卡：扩展路由没有统一上限）。"""

        async def run() -> dict[str, Any]:
            files = await plugin_web.request.files()
            upload = files.get("file")
            if upload is None:
                raise PanelError("没有收到图片（表单字段名固定为 file）")
            raw = await upload.read(PANEL_MAX_UPLOAD_BYTES + 1)
            # 落盘 + 读尺寸都要解整张图，丢线程里，别卡事件循环
            image = await asyncio.to_thread(
                self.panel.add_image, raw, Path(upload.filename or "").suffix.lower()
            )
            return {
                "image_id": image.id,
                "width": image.width,
                "height": image.height,
                "bytes": image.size,
            }

        return await self._panel_guard(run)

    async def api_panel_score(self) -> Any:
        """按页面给的档位/阈值/输入尺寸评分（检测跑不起来时回 failed 而不是 500）。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await self.panel.score(
                payload.get("image_id"),
                preset=payload.get("preset"),
                threshold=payload.get("threshold"),
                imgsz=payload.get("imgsz"),
            )

        return await self._panel_guard(run)

    async def api_panel_censor(self) -> Any:
        """按页面给的框与样式打码，返回可直接塞进 <img src> 的 data URL。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await self.panel.censor(
                payload.get("image_id"),
                boxes=payload.get("boxes"),
                style=payload.get("style"),
                block=payload.get("block"),
                padding=payload.get("padding"),
                full_area=payload.get("full_area"),
            )

        return await self._panel_guard(run)

    async def api_panel_review(self) -> Any:
        """对暂存图跑一次模型审查（测试工具：开关关着也能试跑）。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await self.panel.review(payload.get("image_id"))

        return await self._panel_guard(run)

    async def api_panel_download(self) -> Any:
        """把该图最近一次打码产物当文件发出去（页面走 bridge.download）。"""
        if plugin_web is None:
            return {"status": "error", "message": "当前 AstrBot 不支持插件面板"}
        image_id = str(plugin_web.request.query.get("image_id") or "")
        try:
            path, filename = await asyncio.to_thread(self.panel.download_path, image_id)
        except PanelError as exc:
            return plugin_web.error_response(str(exc), status_code=404)
        except Exception as exc:
            logger.exception(f"[{PLUGIN_NAME}] 面板下载产物异常: {exc}")
            return plugin_web.error_response("下载失败，详情看 AstrBot 日志", status_code=500)
        content_type = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
        return plugin_web.file_response(path, filename=filename, content_type=content_type)

    async def api_panel_image_delete(self) -> Any:
        """页面删掉一张图时，把后端暂存的那份也释放掉（本来就不在也不算错）。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            removed = await asyncio.to_thread(self.panel.remove_image, payload.get("image_id"))
            return {"removed": bool(removed)}

        return await self._panel_guard(run)

    async def api_panel_models(self) -> Any:
        """「模型」页清单：全部档位 + 安装状态 + 下载进度。"""
        return await self._panel_guard(self.panel.models)

    async def api_panel_model_download(self) -> Any:
        """下载页面选中的档位；下载在后台跑，进度靠 models/status 轮询。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await self.panel.download_model(payload.get("preset"))

        return await self._panel_guard(run)

    async def api_panel_model_status(self) -> Any:
        """当前下载进度 + 各档位安装情况。"""
        return await self._panel_guard(self.panel.model_status)

    async def api_panel_model_upload(self) -> Any:
        """收一个手动上传的 .onnx：先暂存，再由页面挑档位安装。"""

        async def run() -> dict[str, Any]:
            files = await plugin_web.request.files()
            upload = files.get("file")
            if upload is None:
                raise PanelError("没有收到权重文件（表单字段名固定为 file）")
            raw = await upload.read(PANEL_MODEL_UPLOAD_MAX_BYTES + 1)
            return await asyncio.to_thread(
                self.panel.stash_uploaded_model, raw, upload.filename or ""
            )

        return await self._panel_guard(run)

    async def api_panel_model_install(self) -> Any:
        """把暂存的上传权重装成某个档位。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await asyncio.to_thread(
                self.panel.install_uploaded_model,
                payload.get("upload_id"),
                payload.get("preset"),
            )

        return await self._panel_guard(run)

    async def api_panel_model_delete(self) -> Any:
        """删掉某个档位已安装的权重（删当前档位也允许，页面会显示未安装）。"""

        async def run() -> dict[str, Any]:
            payload = await self._panel_payload()
            return await asyncio.to_thread(self.panel.delete_model, payload.get("preset"))

        return await self._panel_guard(run)

    async def api_panel_status(self) -> Any:
        """「状态」页的全景快照。"""
        return await self._panel_guard(self.panel.status)

    async def api_panel_channels(self) -> Any:
        """「发送渠道」页：每个出图入口当前是否真的接管成功、平台是否支持。"""
        return await self._panel_guard(self.panel.channels)

    async def api_panel_settings(self) -> Any:
        """「设置」页：GET 读表单，POST 落盘并热应用。

        POST 必须留在事件循环里跑：写配置后的热应用要 ``asyncio.create_task`` 重建运行时，
        扔线程里会没有事件循环可用。
        """

        async def run() -> dict[str, Any]:
            if plugin_web.request.method.upper() == "POST":
                payload = await self._panel_payload()
                return self.panel.save_settings(payload.get("values"))
            return self.panel.settings()

        return await self._panel_guard(run)

    # ---- 命令 ----

    @filter.command("图审状态", alias={"出图审核状态"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """查看出图审核是否生效、接管了多少个发送入口、权重与运行时是否就位。"""
        preset = NSFW_MODEL_PRESETS.get(self.settings.model_preset)
        preset_text = (
            f"{self.settings.model_preset}（{preset.summary}）" if preset else self.settings.model_preset
        )
        state_text = {
            RUNTIME_STATE_READY: "就绪",
            RUNTIME_STATE_PENDING: "准备中（后台装依赖 / 下权重）",
            RUNTIME_STATE_FAILED: "不可用，按失败策略处理",
        }.get(self.runtime_state, self.runtime_state)

        if not self.settings.enable:
            state_text = "未开启（在面板「设置 → 开关」里打开「总开关」后重载）"
        elif not self.send_hooks.active:
            state_text = "未接管发送入口，请重载插件并查看日志"

        lines = [
            f"🛡️ {PLUGIN_DISPLAY_NAME}",
            f"审核：{'开' if self.settings.enable else '关'}｜"
            f"模型检测：{'开' if self.settings.model_enable else '关'}｜"
            f"接管入口：{self.send_hooks.wrapped_count}",
            f"运行时：{state_text}",
            f"失败策略：{self.settings.fail_mode}",
            f"模型档位：{preset_text}",
            f"权重：{self.model_path.name if self.model_path else '未就位'}"
            f"（{self.models_dir}）",
            f"打码：{self.settings.censor_style} 块 {self.settings.censor_block} / "
            f"外扩 {self.settings.censor_padding} / 整张阈值 {self.settings.censor_full_area}",
            f"统计：通过 {self.send_guard.stats.passed}｜打码 {self.send_guard.stats.censored}｜"
            f"失败 {self.send_guard.stats.failed}｜拦下 {self.send_guard.stats.dropped}",
            f"模型审查：{'开' if self.settings.llm_enable else '关'}｜"
            f"提供商 {self.settings.llm_provider_id or '当前会话默认'}"
            f"（{self.settings.llm_model or '默认模型'}）"
            f"｜超时 {self.settings.llm_timeout}s"
            f"｜跑不成时 {_fail_action_label(self.settings.llm_fail_action)}",
            f"模型审查计数：审查 {self.reviewer.stats.reviewed}"
            f"｜拦下 {self.reviewer.stats.blocked}"
            f"｜整张糊 {self.reviewer.stats.blurred}"
            f"｜放行 {self.reviewer.stats.passed}"
            f"｜失败 {self.reviewer.stats.failed}"
            f"｜缓存命中 {self.reviewer.stats.cached}",
        ]
        if not self.settings.llm_enable:
            lines.append(
                "提示：要开大模型检测，在面板「设置 → 开关」里打开「大模型检测」，"
                "并选一个支持图像输入的提供商（图片会上传给它）"
            )
        if not onnxruntime_installed():
            lines.append("提示：还缺检测运行时 onnxruntime，插件会尝试自动安装")
        yield event.plain_result("\n".join(lines))


def _fail_action_label(action: str) -> str:
    """失败策略的中文名（与设置页下拉同源）。"""
    for value, label in LLM_FAIL_ACTION_LABELS:
        if value == action:
            return label
    return action


__all__ = ["ImageGuardPlugin"]
