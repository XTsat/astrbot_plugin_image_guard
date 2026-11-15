"""出图审核 —— 机器人要发出的每一张图片，先过本地 NSFW 检测，只糊检出部位再发。

这个插件不产出任何图片，它接管 AstrBot 的**发送层**：插件回复、LLM 回复、LLM 主动发图、
``context.send_message`` 主动推送（含定时任务与跨会话）都在这里被拦一次。命令层只有一条
管理指令，真正的审核在 `core/send_guard.py`，包装与还原在 `core/send_hooks.py`。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools, register

from .core.nsfw import ModelWeights, create_detector, ensure_onnxruntime, onnxruntime_installed
from .core.send_guard import ImageSendGuard
from .core.send_hooks import OutgoingSendHooks
from .domain.config import Settings
from .domain.constants import (
    NSFW_MODEL_PRESETS,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    RUNTIME_STATE_FAILED,
    RUNTIME_STATE_PENDING,
    RUNTIME_STATE_READY,
)

PLUGIN_AUTHOR = "XTsat"
PLUGIN_DESC = "让机器人发出的每一张图片都先过本地 NSFW 检测，只糊检出部位再发；检测不可用时不静默放行"
PLUGIN_VERSION = "v0.1.0"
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
        self.send_guard = ImageSendGuard(
            self.detector,
            self.temp_root,
            enabled=self.settings.enable,
            fail_mode=self.settings.fail_mode,
            max_images=self.settings.max_images,
            timeout=self.settings.timeout,
            notice=self.settings.notice,
            style=self.settings.censor_style,
            block=self.settings.censor_block,
            padding=self.settings.censor_padding,
            full_area=self.settings.censor_full_area,
        )
        self.send_hooks = OutgoingSendHooks(self.send_guard)
        # 运行时状态：权重与 onnxruntime 都是后台准备的，状态命令据此提示用户
        self.runtime_state = RUNTIME_STATE_PENDING if self.settings.enable else RUNTIME_STATE_FAILED
        self.model_path: Path | None = None
        self._prepare_task: asyncio.Task[None] | None = None

    def _build_detector(self):
        return create_detector(
            self.model_weights,
            threshold=self.settings.model_threshold,
            imgsz=self.settings.model_imgsz,
        )

    async def initialize(self) -> None:
        """插件加载：先接管发送链路（没权重也照样接管），再后台准备检测运行时。"""
        if not self.settings.enable:
            logger.info(
                f"[{PLUGIN_NAME}] 出图审核默认关闭；在插件配置里打开「出图审核」后重载即可生效"
            )
            return

        self._install_hooks()
        self._prepare_task = asyncio.create_task(self._prepare_runtime())

    async def terminate(self) -> None:
        """卸载/重载必须还原发送入口，否则旧包装一直引用旧实例，重新加载会叠第二层。"""
        task = self._prepare_task
        self._prepare_task = None
        if task is not None and not task.done():
            task.cancel()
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
            state_text = "未开启（在插件配置里打开「出图审核」后重载）"
        elif not self.send_hooks.active:
            state_text = "未接管发送入口，请重载插件并查看日志"

        lines = [
            f"🛡️ {PLUGIN_DISPLAY_NAME}",
            f"审核：{'开' if self.settings.enable else '关'}｜接管入口：{self.send_hooks.wrapped_count}",
            f"运行时：{state_text}",
            f"失败策略：{self.settings.fail_mode}",
            f"模型档位：{preset_text}",
            f"权重：{self.model_path.name if self.model_path else '未就位'}"
            f"（{self.models_dir}）",
            f"打码：{self.settings.censor_style} 块 {self.settings.censor_block} / "
            f"外扩 {self.settings.censor_padding} / 整张阈值 {self.settings.censor_full_area}",
            f"统计：通过 {self.send_guard.stats.passed}｜打码 {self.send_guard.stats.censored}｜"
            f"失败 {self.send_guard.stats.failed}｜拦下 {self.send_guard.stats.dropped}",
        ]
        if not onnxruntime_installed():
            lines.append("提示：还缺检测运行时 onnxruntime，插件会尝试自动安装")
        yield event.plain_result("\n".join(lines))


__all__ = ["ImageGuardPlugin"]
