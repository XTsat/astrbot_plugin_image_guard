# AGENTS.md — AstrBot 插件模板

> 本文件是任何 AI 编码代理（agent）进入 **AstrBot 插件项目** 时的**必读**工作说明书。
> 它约定插件的架构、代码规范、文档维护规则。任何对代码、配置、行为的改动，都必须同时遵守本文档的规则。
>
> 适用项目：`astrbot_plugin_image_guard`（展示名「出图审核」），AstrBot 插件（Python）。
>
> **模板版本**：v0.1.12（2026-11-08） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本，最新版见该仓库 `main` 分支。
> 用户说「更新 AGENTS」时按此流程：① 打开来源仓库该模板的 `AGENTS.md`，比对头部「模板版本」与本地是否一致——一致说明已是最新，直接结束，不必拉取逐节比对 → ② 不一致才拉取来源模板最新版 → ③ 与本地逐节比对 → ④ 合并（保留本项目已回填的插件名、命令前缀、目录结构与项目特有约定）→ ⑤ 展示 diff 与改动清单，等用户确认后再落盘，并把头部「模板版本」同步改为合并到的版本。**禁止整文件覆盖**。

---

## 1. 项目概览

**AstrBot 插件**是基于 `astrbot.api.star` 框架的 Python 插件，以 `Star` 子类为核心，通过装饰器注册指令组、事件监听器、过滤器，在 AstrBot 运行时中加载。

**本项目**：`astrbot_plugin_image_guard`（展示名「出图审核」），接管 AstrBot 的**发送层**，让机器人要发出的每一张图片都先跑一次本地 NSFW 检测（可选再加一道多模态模型审查），只糊检出部位或按违规事项整张处理，然后照常发送。**不产出图片、不改动其它插件**：`astrbot_plugin_comic_parser` 只作为检测与打码实现的参考，运行时不 import 它。

核心能力：

- **全覆盖拦截**：包装 `AstrMessageEvent.send`（基类 + 全部适配器 override）与 `Context.send_message`（LLM 主动发图、定时任务、跨会话推送），覆盖插件回复、LLM 回复、工具发图与主动推送
- **只糊检出部位**：解码 → 本地检测 → 局部打码（马赛克 / 高斯模糊 / 黑条 + 外扩 + 整张阈值）→ 换组件；干净图原图照发
- **失败有确定性兜底**：检测跑不成 / 超时 / 取不到图时按 `fail_mode` 处理（整张糊 / 不发 / 原图放行），绝不把没有审核结论的图放出去
- **可选模型审查**：能看图的模型按 10 个固定违规事项判定，`block` 不发、`blur` 整张糊、`pass` 继续走本地检测；每个事项的动作都可配
- **插件面板**：`views/panel`（测试 / 权重 / 状态 / 设置四页）+ 15 条面板 Web API；关闭审核时也能用来试检测与打码
- **卸载即还原**：`terminate()` 还原所有发送入口包装与类创建钩子

核心文件清单：

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件主体，全部后端逻辑 |
| `metadata.yaml` | ✅ | 插件元数据（必填 `name`/`desc`/`version`/`author`；推荐 `display_name`/`repo`；可选 `support_platforms`/`tags`（**全量、单概念**关键词，README 头部只挑重点）、`short_desc`，`astrbot_version` 只在能明确最低版本时才填） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（扁平 `{key: {type, description, default, ...}}`，定义所有可配置项） |
| `README.md` | ✅ | 中文文档（功能说明、命令表、配置说明） |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `LICENSE` | 可选 | 许可证——**仅在用户明确指定许可证时创建**，禁止自行套用默认许可证 |
| `logo.png` | ✅ | 插件图标（1:1，推荐 256×256） |
| `requirements.txt` | 可选 | 运行时依赖 |
| `.gitignore` | 可选 | Git 忽略规则 |
| `.astrbot-plugin/` | 可选 | 插件 i18n 目录（`i18n/<locale>.json`：`metadata` 插件名/描述、`config` 配置项文案、`views` 视图标题） |
| `views/` | 可选 | WebUI 可视化视图目录（原生 JS + bridge；AstrBot 4.x 首选，`pages/` 只是兼容别名） |

本项目除上表外的专有模块：

| 文件 | 职责 |
|------|------|
| `core/send_hooks.py` | 包装/还原发送入口（`send` + `Context.send_message` + 类创建补包） |
| `core/send_guard.py` | `ImageSendGuard`：链遍历 → 取图 → 模型审查 → 本地检测 → 打码 → 换组件 |
| `core/llm_review.py` | 多模态审查：提示词、结论解析、策略判定、结果缓存 |
| `core/panel.py` | `PanelService`：面板暂存表、评分 / 打码 / 审查、权重与配置接口 |
| `core/nsfw/` | 检测与打码能力层（权重、ONNX 推理、局部/整张打码、运行时依赖安装） |
| `domain/constants.py` | 默认值与限制：失败策略、打码参数、权重预设、10 个违规事项 |
| `domain/config.py` | 配置 → 强类型 `Settings`（脏值兜底） |
| `domain/errors.py` | `PanelError`（面板接口的用户可见错误） |

> **许可证按需，且不进 README**：用户没明确说要「用哪个许可证」时，**不创建 `LICENSE` 文件、不在 metadata 或代码里标注许可证**，禁止默认套用 AGPL-3.0、MIT、Apache-2.0 等常见许可证；只有用户明确指定某个许可证时才新建 `LICENSE`。**README 一律不放许可证章节**——即使项目已有 `LICENSE` 文件，也不在 README 里写许可证小节。

---

## 2. 目录结构与架构

### 2.1 项目结构

插件以目录形式存放于 AstrBot 的 `data/plugins/` 目录下，目录名即插件名（AstrBot 4.x；`addons/` 是 3.x 旧路径，已废弃）。

```
astrbot_plugin_image_guard/
├── main.py                      # Star 子类：接管发送入口、配置热应用、/图审状态、面板 Web API
├── metadata.yaml                # 插件元数据（版本源）
├── _conf_schema.json            # 配置 Schema（扁平 8 个顶层 key）
├── CHANGELOG.md / README.md / README_en.md / logo.png
├── .astrbot-plugin/i18n/        # zh-CN.json / en-US.json：metadata、config.<路径>.labels、views.panel
├── domain/                      # 定义层：无内部依赖
│   ├── constants.py             #   默认值、失败策略、打码参数、权重预设、违规事项表
│   ├── config.py                #   配置 → 强类型 Settings（脏值兜底）
│   └── errors.py                #   PanelError
├── core/                        # 业务层
│   ├── send_hooks.py            #   发送入口包装/还原（send + Context.send_message + 类创建补包）
│   ├── send_guard.py            #   出图审核主链路：取图 → 审查 → 检测 → 打码
│   ├── llm_review.py            #   多模态审查：提示词、解析、策略、缓存
│   ├── panel.py                 #   面板服务（暂存表 / 评分 / 打码 / 审查 / 权重 / 配置）
│   └── nsfw/                    #   检测与打码能力层（自包含，不 import 其它插件）
│       ├── detector.py / onnx_detector.py / weights.py
│       └── censor.py / coverage.py / deps.py
└── views/panel/                 # 面板视图（零构建）：index.html + app.js + view.css + tabs/*.js
```

运行时数据在 `data/plugin_data/astrbot_plugin_image_guard/` 下：`models/` 放权重、`temp/` 放审核产物与面板暂存；**这些目录不在仓库里**。`RUN_LOG.md` / `RUN_REPORT.md` / `.notes/` 是无人值守任务的过程稿，已 gitignore。

### 2.2 架构倾向

AstrBot 插件有两种主流架构风格，**新建项目时二选一，并在整个生命周期内保持一致**：

| 风格 | 适用场景 | 参考项目 |
|---|---|---|
| **单文件** | 逻辑简单（< 1500 行） | `astrbot_plugin_msg_forward_cc`、`astrbot_plugin_model_status` |
| **分层多文件** | 逻辑复杂，需模块化 | `astrbot_plugin_help_panel_typst`（main.py → core → utils → domain） |

**单文件风格**：
- 所有逻辑在 `main.py` 一个文件中，通过注释分隔条组织：`# 内部工具方法 → # Web API → # 数据持久化 → # 执行与调度 → # 聊天命令 → # 生命周期`
- 新增方法按职责放入对应分区

**分层多文件风格**：
- 依赖方向严格单向：`main.py → core → utils / domain`；`utils → domain`；`domain` 不依赖任何人
- `domain/`：数据定义层（constants、config、schemas），最底层，无内部依赖
- `utils/`：通用工具层（font、image、hash 等），禁止 import core/ 或 main
- `core/`：核心业务层（analyzer、renderer、worker），纯 Python 逻辑
- 新增常量 → 放 `domain/constants.py`，禁止散落硬编码
- 新增配置项 → 改 `domain/config.py` 的 dataclass 字段 + 兜底逻辑 + `_conf_schema.json`

**本项目采用：分层多文件**。落点固定如下，新增代码按此归位：

| 层 | 目录 | 本项目实际内容 |
|----|------|----------------|
| 命令 / 接线层 | `main.py` | Star 子类、发送入口装卸、运行时准备、`/图审状态`、面板路由与 handler |
| 业务层 | `core/` | `send_hooks.py`（发送入口）、`send_guard.py`（审核链路）、`llm_review.py`（模型审查）、`panel.py`（面板服务）、`nsfw/`（检测与打码） |
| 定义层 | `domain/` | `constants.py`、`config.py`、`errors.py` |

依赖方向：`main.py → core → domain`；`core/nsfw` **不 import 其它插件**，也不 import 本插件的 `core/`，只依赖 `domain/constants.py` 与第三方库。

**本项目特有约定（改动前先看这几条）**：

1. **发送层是唯一接管点**：不要用 `on_decorating_result` 当主路径——它只覆盖事件管线产出的回复（`event.send`、`Context.send_message` 都绕过它），而且它的异常会被吞掉后照发。新增适配器靠 `__init_subclass__` 补包 + `on_astrbot_loaded` / `on_platform_loaded` 复检，不做「谁先加载」的假设。
2. **只读不改原图**：打码一律在数据目录 `temp/` 的副本上做，产物留 TTL（协议端取图是异步的）；**绝不原地修改**别的插件给的图片文件。
3. **失败必须确定性**：任何审核分支都要能回答「这张图发不发、糊不糊」；不允许出现「静默放行」路径。新增分支时同时定义 `fail_mode` 与 `llm.fail_action` 下的行为。
4. **审查在本地检测之前**：模型审查看的是**打码前原图**（打码会掩盖违规内容）；命中按整张处理（`block` / `blur`），未命中才继续本地局部打码。
5. **面板契约**：路由统一 `/{PLUGIN_NAME}/panel/<action>`，成功返回 `{status:"ok",data}`，业务错误抛 `PanelError` 转 4xx。新增接口要同步 `main.py::_register_panel_apis`、`core/panel.py`、`views/panel/app.js` 的 `EP` 与调用处。
6. **配置 i18n**：配置文案走 `.astrbot-plugin/i18n/<locale>.json` 的 `config.<点分路径>.{description,hint,labels}`；`_conf_schema.json` 里的中文作为回退。新增枚举项时两边同步，并保证 `labels` 数量与 `options` 一致。
7. **数据目录**：`StarTools.get_data_dir(PLUGIN_NAME)` 下的 `models/`（权重）与 `temp/`（审核产物、面板暂存）；临时产物不能发完就删。

---

## 3. 技术栈与依赖

- **Python 3.10+**（AstrBot 4.x 最低要求）
- **AstrBot API**：`astrbot.api.star`（Context, Star, register, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）
- **依赖管理**：`requirements.txt` 中声明，复杂依赖优先 **惰性 import**（在方法内 import，避免启动时强制加载）
- **禁止引入**：不引入与原功能无关的依赖；非必要不新增 `requirements.txt` 声明
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由与分层项目的写法见 4.5
- AstrBot 运行时已自带的依赖（如 `aiohttp`、`certifi`）可在惰性 import 中引用，import 失败时优雅降级
- **本项目依赖**：`Pillow`（打码）、`httpx`（取图）、`numpy` + `onnxruntime`（ONNX 推理）。`onnxruntime` 约 100MB，**不进 `requirements.txt`**，由 `core/nsfw/deps.py::ensure_onnxruntime()` 在打开审核时按需安装；缺它时插件仍能加载，整张糊只需 Pillow，局部打码与评分按失败策略兜底
- **aiohttp 用于权重下载**（`core/nsfw/weights.py`），AstrBot 运行时已自带

---

## 4. 核心代码规范

### 4.1 插件骨架

```python
import ...
from collections.abc import AsyncGenerator

from astrbot.api.star import register, Star, Context
from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api import AstrBotConfig, logger

PLUGIN_NAME = "astrbot_plugin_xxx"
DEFAULT_TIMEOUT = 30

@register(PLUGIN_NAME, "作者名", "插件描述", "v0.1.0")
class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        # 初始化其它资源

    @filter.command_group("xxx")
    def xxx_group(self) -> None:
        pass

    @xxx_group.command("help")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_help(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result("帮助信息")
```

> `@register` 的最后一个参数只是注册信息，**不是版本源**。插件版本以 `metadata.yaml` 的 `version` 为准（见 7.1 版本号）；日常改动不递增；准备发布时改这一处，并按 7.1 把 `@register`、README 徽章等辅助位置同步到同一版本号。

### 4.2 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`DEFAULT_TIMEOUT`、`MAX_CONCURRENCY`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_rebuild_media_component`） |
| Web API 方法 | `api_` 前缀 |
| 命令方法 | `cmd_` 前缀 |
| 类名 | `PascalCase`（`MsgForward`、`ModelStatusPlugin`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

### 4.3 类型与语法

- Python 3.10+ 现代联合类型写法（`dict \| None`、`list[dict]`、`tuple[str, str]`）
- 函数签名**必须完整类型注解**（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 禁止 `Any` 作为类型注解（除非调用方签名强制要求）
- 禁止 `# type: ignore`（无理由的类型作弊）

### 4.4 注释规范

- 注释规范见第 7 章「文档维护规范」的 [7.3 注释规范](#73-注释规范)

### 4.5 日志

- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库 logging」这类降级分支），也**禁止** `loguru` 等第三方日志库——AstrBot 官方插件文档原文是「请务必使用 `from astrbot.api import logger` 来获取日志对象，而不是使用 `logging` 模块」。
- **为什么自建 logger 不行**：`astrbot.api.logger` 按**调用位置**路由到本插件专属 logger（`astrbot.plugin.<插件名>`）。插件内任意模块直接 `from astrbot.api import logger` 就会自动归属本插件，不需要自建、也不需要把 logger 当参数层层传递。自建 `logging.getLogger("astrbot_plugin_x.xxx")` 的名字对不上这条链路：日志没有插件归属、插件详情页的独立日志等级与面板的按插件筛选都不生效。
- **分层多文件项目里要「脱离 AstrBot 单测」的层**（如 `core/`、`webapi/` 的非适配模块）：**不要**为了不 import `astrbot` 就退回标准库 logging；在该层只留一个可注入的日志出口（如 `core/logger.py` 暴露 `get_logger()` / `set_logger()`），由 `main.py` 在 `initialize()` 里注入 `astrbot.api.logger`；未注入时直接写 stderr 兜底，同样不 import `logging`。用一条 AST 测试守住「全仓无 `import logging` / `loguru`」。
- 统一 `logger.info/warning/error`，**必须带 `[{PLUGIN_NAME}]` 前缀**
- 错误信息带 emoji 前缀（如 `❌`、`⚠️`）
- 精确捕获异常类型（`asyncio.TimeoutError`），禁止空 `except: pass`（除非注释说明理由）
- 异常分类记录：ValueError = 非法参数，OSError = 文件/IO 错误，各自记录，单规则失败不影响其它规则

### 4.6 错误处理与防御性编程

- 面对不规范的输入必须优雅 fallback（参考 `_get_safe_plugin_info` 风格）
- 外部 IO 必须 try/except 并记录日志，**不允许静默吞异常**
- 配置值防御式校验：`max(1, int(...))`、`(TypeError, ValueError)` → 默认值
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本

### 4.7 并发

- 异步方法使用 `async/await`，**禁止阻塞事件循环**
- 并发限制用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，`finally` 中取消未完成任务
- 渲染/计算重活必须走 `asyncio.to_thread` 或子进程
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

### 4.8 回复消息

- 统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格

### 4.9 权限控制

- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`

### 4.10 插件可视化视图（views/）

**什么时候做视图**：表单复杂、需要状态面板 / 日志 / 文件上传下载 / SSE 实时流 / 图表时做（`views/`）；只是让用户填几个配置项，就用 `_conf_schema.json`，不要为了好看写页面。

**目录与启用**
- `views/<view_name>/index.html` 是唯一入口，没有 `index.html` 的目录会被忽略；`view_name` 用简单目录名（`panel`、`settings`），不要 `.`、`..`、点开头或含 `/`、`\`。
- **不需要在 metadata 里声明**：AstrBot 自动扫描 `views/`（旧 `pages/` 目录仅作兼容别名，新项目一律用 `views/`）。新增/删除视图目录后要**重载插件**；只改静态资源刷新视图即可。
- 前端**零构建**：原生 ES module + 自己的 CSS，不引入打包器、npm 依赖与第三方 UI 框架。
- **`views/` 与 `pages/` 同时存在时只认 `views/`**：把旧页面从 `pages/` 迁到 `views/` 时整目录搬过去，别两处各留一份（另一份会静默不显示）。

**通信只走 bridge**
- 页面拿到的是 `window.AstrBotPluginView`（别名 `AstrBotPluginPage`），可用：`ready()`、`getContext()`、`getLocale()`、`getI18n()`、`t(key, fallback)`、`onContext(handler)`、`apiGet(ep, params)`、`apiPost(ep, body)`、`upload(ep, file)`（字段名固定 `file`）、`download(ep, params, filename)`、`subscribeSSE(ep, handlers, params)`、`unsubscribeSSE(id)`。
- **禁止裸 `fetch` / `new EventSource`**：视图跑在沙箱 iframe 里，拿不到 Dashboard 会话与 token，`EventSource` 也带不了鉴权头（必然 401）。
- **bridge 何时就绪（机制）**：AstrBot 把 SDK 的 `<script>` 注在 `</body>` 之前，也就是**晚于页面里所有内联/同步脚本、早于外部 `type="module"` 脚本**（module 默认 defer）。所以：常规写法用外部 module 脚本；页面首屏就得用 bridge 时，在 `<head>` 里显式写 `<script src="/api/plugin/page/bridge-sdk.js"></script>`（不必自己加 query，服务端会改写）。**别在内联脚本里同步读 `window.AstrBotPluginView`**，那一刻它还不存在。
- **取不到 bridge 要有兜底**：不要直接 `window.AstrBotPluginView.apiGet(...)`（undefined 会抛裸错）。用 `window.AstrBotPluginView ?? window.AstrBotPluginPage` 取，取不到时：短轮询等一会儿（例如 20 次 × 100ms）或直接抛一句中文提示「请从 AstrBot 插件详情页打开本视图」，让用户知道是入口不对而不是插件坏了。
- 初始化先 `await bridge.ready()` 再渲染；语言/主题变化用 `onContext()` 重新渲染，并在 `beforeunload` 里取消监听与 `unsubscribeSSE`。

**后端接口**
- `context.register_web_api(f"/{PLUGIN_NAME}/<action>", handler, ["GET"], "接口描述")`，路由**必须带插件名前缀**；视图侧 endpoint 不带前缀（`apiGet("stats")`）。动态段用 `<item_id>`、`<path:name>`，以关键字参数传给 handler。
- handler 用 `astrbot.api.web` 的 `request` / `json_response` / `error_response` / `file_response` / `stream_response`，不要向业务代码暴露 FastAPI/Quart 原生对象；`request` 只在 handler 执行期间可用，`request.query.get(...)`、`await request.json(default={})`、`await request.files()` 读取入参。
- 视图专用接口直接返回业务 JSON；需要报错用 `error_response(msg, status_code=400)`（bridge 会 reject）。返回 `{status:"ok",data}` 时 bridge 自动解包成 `data`，别依赖这个兼容行为。
- SSE：后端 `stream_response()`，每帧以 `\n\n` 结尾；视图侧 `subscribeSSE` 接收，超时/断线由 bridge 管理。
- 后端仍要校验视图传来的路径、文件名、数值范围（视图侧数据一律不可信）；落盘用 `get_astrbot_plugin_data_path()` 下的插件数据目录并重命名文件。
- **上传大小自己限**：Dashboard 只对自家聊天上传路由限制体积（512MB），插件扩展路由没有统一上限；`upload()` 单文件、字段名固定 `file`，后端要自己按 `upload.content_length` 或 `save_upload_stream(..., max_bytes=...)` 卡一道，再决定报错文案。

**沙箱限制（写页面之前先认清，别事后返工）**
视图由 Dashboard 以 `<iframe sandbox="allow-scripts allow-forms allow-downloads">` 加载，响应头带 `X-Frame-Options: SAMEORIGIN`、`Content-Security-Policy: object-src 'none'; base-uri 'self'`、`Cache-Control: no-store`、`Referrer-Policy: no-referrer`。由此：

- **没有 `allow-same-origin`** → 页面是不透明源：`localStorage` / `sessionStorage` / `indexedDB` / `document.cookie` 一律不可用（直接抛错）。页面状态只能放内存或后端；刷新即丢。
- **没有 `allow-popups`** → `window.open()`、`<a target="_blank">` 一律被拦。别设计「新标签页打开」：要在别处使用的链接就复制文本、要走下载就用 `bridge.download()`。
- **不要拿嵌套 `<iframe>` 当主界面**：外层已是受限沙箱，内嵌页面继承同样的限制（无 cookie、无弹窗、无存储），目标站还可能用 `X-Frame-Options: DENY` / `frame-ancestors` 直接拒载；需要外部页面时让用户自己开浏览器，或把那个能力做成插件后端接口。
- **不能访问父窗口 DOM / Dashboard 存储**（跨源，`window.parent.*` 会直接抛错，父页面只能经 bridge 与你通信）；`object-src 'none'` 表示别用 `<object>`/`<embed>`，`base-uri 'self'` 表示别用 `<base>` 指外部。
- 页面内容 URL 由 Dashboard 下发（带一次性路径令牌），**不要手动拼内容 URL、不要自己加 `asset_token`、不要用 `..` 跳目录**；SPA 用 hash routing（history routing 刷新时要求该路径真有文件）。

**样式与文案**
- 颜色/间距走 CSS 变量，`:root` 放亮色、`[data-theme="dark"]` 放暗色（AstrBot 已在 `<html>` 上同步 `data-theme`，服务端预注入避免闪烁）；类名 kebab-case。
- 视图标题/描述写 `.astrbot-plugin/i18n/<locale>.json` 的 `views.<view_name>.title` / `.description`，页面内文案用 `bridge.t("views.<view_name>.<key>", fallback)`；改 locale 文件后要重载插件。旧的 `pages.<view_name>.*` 只是兼容键——迁移期可以两个键都写（老 WebUI 不丢标题），稳定后只留 `views.*`。
- 插入 DOM 的外部文本必须先转义（页面内自备 `escapeHtml()`），不要把后端字符串直接塞进 `innerHTML`。

**自检**：视图没出现 → 检查 `views/<view>/index.html` 是否存在、插件是否启用、详情页是否刷新；bridge 未定义 → 脚本是否外部 module 且在 SDK 之后；接口 404 → 注册路由是否带插件名前缀、endpoint 是否多写了 `/` 或 query；上传为空 → 字段名必须是 `file`；SSE 401 → 是否绕过了 `bridge.subscribeSSE`。

---

## 5. 配置与数据文件

### 5.1 配置 Schema（_conf_schema.json）

- 新增配置项 → 先在 `_conf_schema.json` 补 schema，再在代码中实现读写；schema 里有的项必须在 README 配置表中出现（漏写 = 文档不全）
- **格式是扁平字典**：顶层 key 就是配置项 key，值是该配置项的 schema 节点（见下方示例）。**没有 `fields` 数组、没有 `schemaVersion` 之类的自造外壳**——AstrBot 直接把整个 JSON 当「key → 节点」解析，套错外壳等于没有配置项
- 常用节点字段：`type`（必填，`string`/`text`/`int`/`float`/`bool`/`object`/`list`/`dict`/`template_list`）、`description`（WebUI 显示的配置名）、`hint`（右侧问号里的补充说明）、`default`、`options`+`labels`+`subtitles`（下拉选项）、`slider`（`{"min","max","step"}`，仅 int/float）、`secret`（密钥类字符串遮罩显示）、`invisible`、`items`（`object`/`dict` 的子 schema）、`_special`（用户/会话选择器等）
- 配置分组用 `object` 嵌套表达（子 schema 放 `items`），WebUI 会按层级展示；**不要在 schema 里发明分组字段**
- 配置项在文档（README 配置表、CHANGELOG）中引用时，**中文名在前、英文 key 在后**：统一写成「中文名（`key`）」形式，例如「超时时间（`timeout`）」「转发图片到其它群（`forward_image`）」；中文名取自 `_conf_schema.json` 的 `description` 字段（`hint` 是问号提示，不要用它当配置名），`key` 用反引号包裹。
- 配置持久化：`self.config["rules"]` 读写 → `self.config.save_config()` 保存
- 数据文件存于 `astrbot/data/plugin_data/<插件名>/`（通过 `StarTools.get_data_dir("插件名")` 获取路径）
- 写操作持 `asyncio.Lock`，读写用 `encoding="utf-8"` + `ensure_ascii=False`
- 原子写入：先写 `.tmp` 再 replace

最小可用示例（`_conf_schema.json`）：

```json
{
  "timeout": {
    "type": "int",
    "description": "请求超时时间（秒）",
    "hint": "超过该时长未响应即判定失败并重试",
    "default": 30,
    "slider": {"min": 1, "max": 300, "step": 1}
  },
  "api_key": {
    "type": "string",
    "description": "API Key",
    "secret": true,
    "default": ""
  },
  "rules": {
    "type": "template_list",
    "description": "规则列表",
    "default": []
  },
  "advanced": {
    "type": "object",
    "description": "高级设置",
    "items": {
      "notify_admin": {
        "type": "bool",
        "description": "失败时通知管理员",
        "default": true
      }
    }
  }
}
```

**本项目现有配置项（顶层 key，改动时三处同步：`_conf_schema.json` / `domain/config.py` / README 中英配置表）**：

| key | 类型 | 归属 |
|---|---|---|
| `enable` / `fail_mode` / `max_images` / `timeout` / `notice` | bool / string / int / int / bool | 出图审核总开关与失败兜底（`core/send_guard.py`） |
| `censor` | object（`style` / `block` / `padding` / `full_area`） | 打码参数（`core/nsfw/censor.py`） |
| `model` | object（`preset` / `threshold` / `imgsz` / `auto_download`） | 本地检测（`core/nsfw/`） |
| `llm` | object（`enable` / `provider_id` / `model` / `timeout` / `max_images` / `fail_action` / `policy.<10 项>` / `extra_rules` / `notice` / `cache_ttl`） | 模型审查（`core/llm_review.py`） |

新增配置项时同时更新：`domain/constants.py`（默认值）→ `domain/config.py`（字段 + 脏值兜底 + `signature()`）→ `_conf_schema.json` → README 中英配置表 → `.astrbot-plugin/i18n` 的 `config.*`（有枚举选项时）。

### 5.2 配置读取模式

```python
DEFAULT_SETTINGS = {
    "timeout": 30,
    "max_retries": 3,
}

# 合并：只保留已知字段，丢弃未知字段
settings = {k: self.config.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
```

---

## 6. 指令注册与命令清单

### 6.1 指令注册模式

```python
@filter.command_group("pfx")           # 指令前缀 /pfx
def pfx_group(self) -> None:
    pass

@pfx_group.command("sub")              # 子命令 /pfx sub
@filter.permission_type(filter.PermissionType.ADMIN)
async def cmd_sub(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    yield event.plain_result("结果")
```

### 6.2 事件监听

```python
@filter.event_message_type(filter.EventMessageType.ALL)
async def on_message(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    # 处理全部消息（若不 yield，则标注 -> None）
    pass
```

### 6.3 命令表格式（README 中呈现）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/pfx help` | 全部 | 显示帮助 |
| `/pfx sub` | 管理员 | 子功能说明 |
| `/pfx sub <参数>` | 管理员 | 带参说明 |


### 6.4 本项目命令表

面板从插件详情页进入，不提供聊天命令。

| 命令 | 权限 | 说明 |
|------|------|------|
| `/图审状态`（别名 `/出图审核状态`） | 管理员 | 审核是否生效、接管了几个发送入口、失败策略、模型档位与权重是否就位、模型审查开关与计数 |

---

## 7. 文档维护规范（强制，不可省略）

> 本项目的**硬性要求**：任何改动在合并前，必须同步维护 `README.md` 与 `CHANGELOG.md`。未同步文档 = 任务未完成。这里的「同步」= 追加 / 合并 / 删除条目，按改动性质选择：新增改动追加条目，同一变化合并成一条，发版前被撤销的改动删掉其条目（见 7.1 流程）。

### 7.1 CHANGELOG 维护

#### 流程

- 日常改动先记在 `## [Unreleased]` 段（顶部固定）。**发版时**再把内容移动到带版本号的新段。
- **先记后合**：记录阶段同一工作周期内的改动各自独立记入 `[Unreleased]`（同一功能的多处调整也先各记一条，避免遗漏）；提交或发版前的整理阶段统一过一遍 `[Unreleased]`，把描述同一件事的多条合并成一条，不相关改动保持独立（判断标准：用户会不会把它当成同一件事，细则见下方「写作视角」）。
- **「上一版」= 上一次发布**：本文件所说的「上一版」指 `CHANGELOG.md` 中最新的 `## vX.Y.Z` 段，即用户当前实际在用的版本；**不是上一个 commit、也不是 HEAD**。条目只需回答「这个版本和上一版比变了什么」，与中间经历过几次提交无关。
- **发版前被撤销的改动不留痕**：某改动只在 `[Unreleased]` 里记过、发版前又被移除时，整理阶段**删掉对应条目**即可，不写「新增后又移除」「已取消」「原计划作废」这类叙述——那是开发过程，不是用户能感知的差异。`### 移除` 只用于删除**上一版已发布**过的功能（该情形属破坏性变更，按 SemVer 升 major/minor）。想在中间过程留痕就写 commit message（如 `revert: 移除 X`）和 PR 描述，CHANGELOG 不是 git log。
- **发版日期**：版本段日期 `(YYYY-MM-DD)` 填**当前日期**（以发版当天的系统时间为准，例如 `2026-09-22`）。

#### 格式

统一使用 **分组式**（与 scaffold 的 `CHANGELOG.md.template` 一致）：按分类用 `###` 子标题分组，条目用「标题 + 冒号 + 说明」，**仅重点条目/重点内容才加粗**：

```markdown
# Changelog

## [Unreleased]

> 一句话总结这个版本（可选）

### 新增
- 功能 A：说明
- **功能 B**：说明

### 修复
- 问题 C：说明

## v0.3.0 (2026-07-06)

> 一句话总结这个版本（可选）

### 新增
- 功能 D：说明
```

分组子标题分类：`新增` / `修复` / `变更` / `移除` / `性能`（只保留本次有内容的分类，无内容的分类不写空标题）

**加粗规则**：条目默认不加粗；写 changelog 时先识别本次改动中的**重点改动**（核心新功能、重要修复、破坏性变更等），只对重点改动用 `**加粗**` 标题强调，其余条目一律不加粗。

**版本总结**：版本标题（`## [Unreleased]` / `## vX.Y.Z (YYYY-MM-DD)`）与分类子标题之间，可加一行 `> 引用` 形式的一句话总结（概括该版本/该批改动的主旨），可选，不强制。

#### 写作视角（面向用户）

CHANGELOG 的读者是**插件使用者**（服务器管理员、群成员），不是开发者。条目只写「用户能感知到的变化」，不写内部实现：

- **写用户视角的结果**：用户能做什么、会看到什么、行为/默认值/配置有什么不同。
- **禁止内部实现细节**：类名/函数名、方法拆分、数据结构、算法、缓存与并发策略、日志埋点、依赖升级、重构过程，一律不写。
- **禁止出现代码标识符与文件路径**（如 `_rebuild_media_component`、`core/worker.py`）；用户直接接触的**命令名**、**配置项 key** 除外。
- **无用户感知的改动不记入 CHANGELOG**：纯内部重构、格式化、注释与测试调整等，写了用户也读不懂、也用不上。
- **只写相对上一版的变化**：每条回答「这个版本和用户手上的版本比，变了什么」，只讲差异；不复述仍然有效的旧功能，不写「继续优化」「体验更好」这类没有信息量的空话。
- **同一个变化合并成一条**：同一功能的多处调整、跨多个提交的同一件事，在提交或发版前的整理阶段合并为一条；同一内容不要在不同分类或不同版本段里重复出现。
- **一句话说清改了什么**：按「做了什么 + 用户得到什么」写完，不加背景、动机与实现过程，也不用复杂形容；用户扫一眼就能对上自己关心的功能。
- 判断标准：使用者读完一条，能决定「要不要升级、升级后有什么不同」。

正反例：

```markdown
### 新增
- ✅ 转发图片到其它群（`forward_image`）：开启后图片自动跟转到指定群聊
- ❌ 新增 `_rebuild_media_component` 并重构消息构造链路，改用 dataclass 缓存节点

### 修复
- ✅ 修复超时后不再重试、消息被静默丢弃的问题
- ❌ 修复 `as_completed` 回调未捕获 `asyncio.TimeoutError` 导致的 `finally` 泄漏
```

#### 版本号（准备发布时才确认）

- **日常开发不碰版本号**：只往 `[Unreleased]` 追加条目，`metadata.yaml` 的 `version` 保持原值；每个功能、每个修复各自是一次独立提交，提交里不带版本号变更，也不改辅助位置的版本字样。
- **准备发布时才确认并递增一次**：一次发版汇总了多个独立的功能/修复提交，等合并到指定版本、把 `[Unreleased]` 内容移入 `## vX.Y.Z (YYYY-MM-DD)` 的同一次操作里，才确认版本号（SemVer 见 8.2）、写进下方的**唯一版本源文件**、把辅助位置同步成同一个版本号并打 `git tag vX.Y.Z`。**不能每改一点就递增**——否则版本号会随提交次数突进，与实际发布节奏脱节。
- **唯一版本源**：`metadata.yaml` 的 `version` 字段（`vX.Y.Z` 格式，AstrBot 读取的插件版本）。需要「插件版本」时一律以它为准。

| 版本源文件 | 位置 |
|------|------|
| `metadata.yaml` | `version` 字段（`vX.Y.Z` 格式） |

下列位置属于**辅助信息，不是版本源**，不决定版本号（需要「插件版本」时以 `metadata.yaml` 为准）：`main.py` 中 `@register` 传入的版本号、`README.md` / `README_en.md` 的版本徽章与正文版本字样、`.astrbot-plugin/i18n` 中的版本文案。**日常提交不动它们；准备发布时必须逐个同步到同一个新版本号**，不得残留旧版本号或自相矛盾的版本字样。也不要新增此类重复版本号——需要展示版本时从 `metadata.yaml` 读取，不手写。

#### 多会话并行开发（并行修改协议，适用于所有共享文件）

**触发条件**：只有出现下列情况才启用本节，否则按普通流程走，**不增加任何额外动作**——① 仓库里存在他人未提交或进行中的改动；② 用户明确要求并行工作；③ 任务板上存在他人 `in_progress` 任务，或与本会话写域重叠。

1. **先划写域**：动手前列出本会话要改的文件，与并行方比对；有重叠就**停下来问用户**，不自行决定谁先写。
2. **按冲突面选手段**：不同文件 → 直接并行；同模块下不同文件 → 各自分支、收口时合并；同一文件的同一区块 / 版本号 / schema 变更 → 指定**唯一写者**，其余排队等。
3. **共享单文件先认领**：改动前在任务板置 `in_progress`，或落 `.locks/<文件名>.lock` 写明会话与时间，写完即释放；未认领就改共享文件 = 违规。`.locks/` 只存本地、**不提交**，发版前清理。
4. **记录类文件只追加**：CHANGELOG / TODO / 注册表 / 路由表这类文件只做定位式追加，**禁止整文件重写**（整文件写回会连带盖掉他人条目）。
5. **收口单一 owner**：合并由一个会话执行，其他人只产出分支或 patch，不各自往主干合。
6. **提交前自查**：`git status --short` 确认只碰本会话写域内的文件；看到别人的改动就停下来问，不顺手清理。

**CHANGELOG 专项**（条目写法见上方「流程」与「写作视角」）：更新 `CHANGELOG.md` 前必须先读取当前文件内容，识别并保留其他会话已写入的既有条目（含 `[Unreleased]` 下未提交的内容），只追加自己的条目，**严禁整文件覆盖或删除他人记录**。边界：本条保护的是**仍然有效**的记录；条目已被撤销、或已在本次发版中并入版本段，可以删除或移动，但删除前须能说清「谁被撤销 / 归并到哪」，不得顺手清理看不惯的内容。

### 7.2 README 维护

#### 7.2.1 写作视角（面向用户）

README 的读者是**插件使用者**（服务器管理员、群成员），不是开发者。只写用户能直接用到的东西：

- **该写的**：能做什么（能力清单）、怎么装（默认一句话：插件市场/WebUI 安装页安装）、怎么配（配置表）、怎么用（指令表与示例）、确有需要提前告知的限制（版本、协议端只在有明确限制时才写，见 7.2.3）。
- **不该写的**：实现原理与设计理念、架构分层与模块划分、算法与数据结构、内部调用流程、类名/函数名/文件路径、性能优化手段、依赖内部实现。
- **代码只贴用户要用的最小片段**：安装命令、配置项、指令示例；不贴内部实现代码。
- **技术细节翻译成用户语言**：不写「用 `asyncio.Semaphore` 限制并发」，写「同时处理的任务数量上限（`max_concurrency`），超出后排队」。
- 判断标准：使用者只读 README，就能独立完成安装 → 配置 → 使用 → 排障。
- **常见问题按需写**：只有用户真的踩到、并且会反复问的排障问题才补「常见问题」小节，一条给一个结论；没有这类问题就不建该小节，也不为凑结构造条目。

正反例：

```markdown
- ✅ 开启后图片会跟转到指定群聊（需在配置里开启转发）
- ❌ 图片经 `_rebuild_media_component` 转为 dataclass 节点，再由 worker 渲染
```

#### 7.2.2 头部的表头格式

每个插件维护 **两个** README（中文 `README.md` + 英文 `README_en.md`），**中文版为权威版本（源）**，任何修改先落中文版、再同步到英文版（方向规则见 7.2.5）。表头格式如下（**元素间不留空行**）：

**中文版（`README.md`）：**

```html
<div align="center">
<img src="logo.png" alt="DisplayName" width="160" />
<h1>DisplayName</h1>
<p><strong>插件描述（desc）</strong></p>
<!-- sub 行只挑插件真正的重点功能（数量不限，可为 metadata tags 的变体），全量标签留在 metadata.yaml 的 tags -->
<p><sub>标签1 &nbsp;&nbsp; 标签2 &nbsp;&nbsp; 标签3</sub></p>
<p><strong>中文</strong> &nbsp;/&nbsp; <a href="README_en.md">English</a></p>
</div>
```

**英文版（`README_en.md`）：**

```html
<div align="center">
<img src="logo.png" alt="Plugin Name" width="160" />
<h1>Plugin Name</h1>
<!-- 英文 h1 取插件名后缀首字母大写：astrbot_plugin_model_status → Model Status -->
<p><strong>Plugin description</strong></p>
<!-- list only the plugin's headline features here (no fixed count; wording may be a variant of the metadata tags); the full tag list lives in metadata.yaml -->
<p><sub>tag1 &nbsp;&nbsp; tag2 &nbsp;&nbsp; tag3</sub></p>
<p><a href="README.md">中文</a> &nbsp;/&nbsp; <strong>English</strong></p>
</div>
```

命名规则：
- **Logo**：头部第一行固定放插件图标 `<img src="logo.png" alt="插件名" width="160" />`——`logo.png` 与本 README 同目录、用相对路径引用（不写 GitHub raw 绝对链接、不复用 `metadata.yaml` 的远程图标地址）；`alt` 必填（中文版写 `display_name`，英文版写英文插件名），宽度固定 `160`，不加圆角/阴影等额外样式；中英两版都要有。
- **中文版 h1**：直接取 `metadata.yaml` 的 `display_name` 字段（如 `模型状态检测`、`跨平台消息转发`）。
- **英文版 h1**：取插件名 `astrbot_plugin_xxx` 中的 `xxx` 部分，拆分为单词后每个首字母大写。例如 `astrbot_plugin_reread` → `Reread`；`astrbot_plugin_model_status` → `Model Status`；`astrbot_plugin_help_panel_typst` → `Help Panel Typst`。
- **desc**：中文版用 `metadata.yaml` 的 `desc` 字段；英文版做地道翻译。
- **标签（tags）**：`metadata.yaml` 的 `tags` 是**全量关键词清单**（供市场分类与搜索），**不因为 README 头部放不下就删减**；并且**每个标签只放一个概念**——复合词要拆开（「消息转发」→「消息」「转发」，「状态检测」→「状态」「检测」），不写「A+B」式复合词、不写整句，这样一个词条能被独立检索命中。README 头部的 `<sub>` 行只挑**插件真正的重点功能**当标签，**数量不硬性限定**（重点少就两三个，重点多可多列），按重要性排序，用 `&nbsp;&nbsp;` 分隔；README 的标签**可以写成 `tags` 的变体**（措辞更短、更面向用户，允许复合短语，如「消息转发」对应 `tags` 里的「消息」「转发」），不必逐字照抄，但必须是插件真实具备、用户能感知的能力，**不虚构、不夸大**。中文版用中文标签，英文版用英文标签。

#### 7.2.3 README 四大结构

README 正文严格按以下 4 大板块组织，但不强制使用 `##` 标题层级，可灵活组合：

| 板块 | 内容 | 说明 |
|------|------|------|
| **一、功能/介绍** | 功能介绍、特性列表、用户使用场景、截图/演示 | 独立板块 |
| **二、指令** | 命令表格（命令、权限、说明）、使用示例 | 独立板块 |
| **三、配置** | 配置项表格（配置项、类型、默认值、说明）、`_conf_schema.json` 说明；配置项多时按类别分小节、长尾表折叠（见下方「配置板块怎么写」） | 独立板块 |
| **四、其它** | 依赖要求、常见问题、贡献指南、鸣谢等；确有需要提前告知的限制（某功能要求更高版本、只支持某些协议端）才补「前提」 | 剩余所有内容放这里 |

注意点：
- 板块 4 是兜底区域，不强制子标题顺序。**默认不写分步「安装/快速开始」**：插件从插件市场或 WebUI 安装页装完即用，依赖由 AstrBot 自动安装，AstrBot 版本由 `metadata.yaml` 的 `astrbot_version` 在安装/加载时拦截，把「克隆到某目录 → 重启 → 重载」三步抄进 README 只是噪音。确实需要手动安装时才补安装步骤（例如插件未上架插件市场）。
- **版本与协议端都不是必写项**：能由 `metadata.yaml` 的 `astrbot_version` 表达的最低版本要求，不在 README 重复一遍；只有 metadata 表达不了的**明确限制**才写（某功能需要更高版本、只支持某几个协议端、需要特定部署方式），一两句说完。没有这类限制就不建「前提」小节，也不为凑结构写「需要 AstrBot 4.x」这种空话。**`astrbot_version` 本身也只在能明确最低支持版本时才填**——说不准就不填（保持注释状态），不要写估算范围，更不要为了让字段不空而填。
- **板块一/板块四只写用户视角**：写「运行环境与依赖要求」而非框架选型理由、架构分层、模块职责；实现原理一律不进 README（写作视角见 7.2.1）。
- 更新后通读一遍 README，确保与新行为一致（示例：默认值、超时说明、数据目录等）。
- **「常见问题」是可选子标题**：只有真的出现用户会踩的排障问题才补，默认不建空标题（见 7.2.1）。
- **不写许可证章节**：README 不放许可证小节（含「License」小节、许可证徽章、许可证名标注），即使项目已有 `LICENSE` 文件也不写；新增时若骨架里有这类小节直接删掉。

**配置板块怎么写（板块三）**：

- **配置表是备查资料，不是配置入口**：用户在 WebUI 插件详情页的设置里直接改配置、改完即时生效，很少专门翻 README 找配置项——所以阈值放低（能折叠就折叠），说明列写短，只讲「这一项控制什么」。
- 配置少就不分类：**≤ 4 项**直接一张表，不为了对称硬拆小节。
- 更多就按类别分组：每类一个 `###` 子标题 + 该类一张表，顺序按用户上手顺序（基础/常用在前，进阶/排障在后）；分类要与 `_conf_schema.json` 的真实结构对得上（顶层 key 与 `object` 分组），不要写出 WebUI 里根本不存在的分组。
- **单类 ≥ 4 项就折叠**（不必等到单类 > 10 行），或属于纯参考内容（逐字段明细、平台对照表、模板变量）时，把该类整表包进 `<details>` 折叠，`<summary>` 自解释（类别名 + 项数）：

```markdown
<details>
<summary>高级设置（12 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 并发上限（`max_concurrency`） | int | 3 | 同时处理的任务数量上限，超出后排队 |

</details>
```

- **关键配置不进折叠**：首次使用必须填的（API Key、必填地址、功能总开关）留在外面；折叠只装「不读也能用」的参考内容。
- **折叠在 WebUI 会降级**：AstrBot 插件详情页内嵌的 README 会过滤 `details`/`summary` 标签（README 弹窗与 GitHub 正常折叠），折叠块在那里变成普通文字、表格照常显示——因此折叠内容必须自洽可读，不能靠折叠藏必要信息。
- 表格列固定「配置项 / 类型 / 默认值 / 说明」；配置项写「中文名（`key`）」（见 5.1），类型全篇统一（写 schema 的 `type`，或写 WebUI 里的中文类型），不要一张表里混用两种写法。

#### 7.2.4 何时必须更新 README

| 改动类型 | 必须更新的板块 |
|----------|--------------|
| 功能新增/删除 | 一、功能/介绍 |
| 使用方式/命令变化 | 二、指令 |
| 配置项变化 | 三、配置（定位到对应类别小节，必要时拆分类或调整折叠） |
| 依赖/版本要求变化 | 四、其它（确有限制需要提前告知时才补「前提」），能明确最低版本时同步改 `metadata.yaml` 的 `astrbot_version` |
| 已知问题/行为变化（用户会踩到时） | 四、其它（常见问题部分，按需新增） |
| 视图页面新增/改名/删除 | 一、功能/介绍（说明入口位置），并同步 `.astrbot-plugin/i18n` 的 `views.*` 标题 |

**何时不需要更新 README：**
- 纯内部重构（行为完全不变）、样式调整、bug 修复（除非修复改变了用户可见行为）

#### 7.2.5 双语文档同步

- 中文版用 `README.md`，英文版用 `README_en.md`。
- **中文为主（单向同步）**：中文版是**权威版本（源）**，英文版跟随中文版。所有改动**先落中文版，再从中文同步到英文版**；**禁止反向**——不得先改英文版再回填中文，不得用英文版覆盖中文版。
- 章节结构必须保持一致，新增章节两个文件都要加。
- 中文版使用自然中文，英文版使用地道英文，**禁止**逐字机翻、禁止留下半翻译的句子。
- 头部的语言切换链接互相指向对方文件。
- 修改时逐条 diff，确保无内容遗漏或错位。

#### 7.2.6 格式与多会话约束

- **禁止无意义的换行**：HTML 头部区块内元素间不留空行；正文长句不要人为软换行（一段文字保持一行，由 Markdown 自动折行显示）；空行只用于分隔标题、表格、列表、代码块等结构性区块。
- **多会话并行修改**：`README.md` / `README_en.md` 属共享单文件，按 7.1「多会话并行开发（并行修改协议）」执行——先认领，动手前读当前内容，只做定位式修改，不整文件覆盖。

### 7.3 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置超时时间为30秒`（代码已写 `timeout = 30`）
  - 好：`# 30秒超时，因为上游API的SLA承诺P99为25秒`
- **禁止残留 intermediate attempts**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- 方法级 docstring 用中文说明用途/参数/返回（仅对 `_` 开头私有方法可省略，如果用途足够明显）
- 代码分区用 `# ---- 分区名 ----` 分隔条

### 7.4 PR 描述规范

- **PR 描述只写最终行为**：描述最终完成了什么，而不是过程中尝试了什么
- 禁止提及：尝试过的方案、被否定的设计、从未合入的中间状态
- 只写 diff 里看不出来的取舍理由（如「选用方案A因为性能比B高20%」）

---

## 8. 提交与发布流程

### 8.1 提交规范

- 提交信息遵循 **Conventional Commits**：`<type>(<scope>): <中文短句式 subject>`（如 `feat: 开放颜色配置项`、`fix: 失败发送通知补重试`、`docs: 补充配置说明`）
- **禁止**将未完成的功能、多轮迭代的中间状态、被废弃的方案写进提交信息
- **提交前必须先向用户展示，等用户确认后再执行 commit**，展示内容缺一不可：
  - 待提交文件清单
  - 改动概要（如 `git diff --stat`）
  - **提交标题，尽量给 2–3 个候选**（同一改动的不同侧重点：做了什么 / 为什么改 / 是否带 scope），逐条注明侧重供用户挑选并标出推荐项；确实只有一种合理写法时才只给一个
  - 用户选定标题（或自拟）后才 commit；涉及推送时另附提交 hash、提交信息、目标分支与改动概要
- 推荐顺序：完成功能代码 → 跑通验证 → 更新 CHANGELOG 与 README → 提交
- 文档更新与代码改动**在同一提交中完成**（不单独拆「补文档」提交）
- 只有用户明确要求时才 commit / push
- **授权一次性，不延续**（「上一轮说过推送」≠ 本轮可以提交）：
  - 用户的确认**只对当次动作生效**；下一次改动必须重新展示改动内容与提交标题，重新确认
  - 展示后改动内容又变了（用户提了新要求、你又改了文件，哪怕只改一行），**原确认立即失效**，必须重新展示并再次确认
  - 下列情形**都不算授权**：上一轮 / 上一个任务 / 上一个会话说过「提交」「推送」；会话恢复（resume / fork）后继承的历史授权；用户对功能或代码表示满意；用户正在讨论其它需求；用户未回复
  - 授权范围逐项独立：确认 commit ≠ 授权 push；确认推送某分支 ≠ 授权后续继续提交或推送；确认一个提交 ≠ 授权 `--amend` 或追加提交
  - 执行前自检：能指出用户**本轮**对**本次改动**的明确同意原话；指不出来就先问，不要执行

### 8.2 版本号规范

- 采用 **SemVer**：新功能 → `minor` 递增；bug 修复/小改进 → `patch` 递增
- **只在准备发布时递增**（规则见 7.1）：单个功能/修复提交不碰版本号；一次发版汇总多个独立提交、合并到指定版本时才确认版本号，改 `metadata.yaml` 的 `version`，并把 `@register`、README 徽章、i18n 等辅助位置同步到同一版本号——逐次递增会让版本号突进
- 发版一致性：`metadata.yaml` version = CHANGELOG 新版本段号 = `git tag vX.Y.Z`，tag 推送同样需用户确认

### 8.3 测试与验证

- 项目无强制测试框架，**改动后自检语法与逻辑即可**
- 若项目已补充单测，改动后需保证测试通过
- 格式检查：`python -m ruff format .`（如果项目历史有 ruff 提交）

本项目没有测试框架，**实际使用的自检命令**（提交前必须全部 exit 0）：

```bash
python3 -m py_compile main.py domain/*.py core/*.py core/nsfw/*.py
python3 -c "import json; d=json.load(open('_conf_schema.json')); assert all('type' in v for v in d.values())"
for f in views/panel/*.js views/panel/tabs/*.js; do node --check "$f"; done
grep -rn 'import logging\|loguru\|# type: ignore' --include='*.py' .   # 必须无输出
```

改动审核链路或面板接口后，还要在容器里跑一次功能冒烟（`docker exec` 进 AstrBot 容器，用插件目录 + `PYTHONPATH` 跑临时脚本，脚本放 `/tmp`、不进仓库）。

---

## 9. 最终检查清单（每次任务完成前）

- [ ] 架构：所选风格（单文件 / 分层多文件）与既有代码一致
- [ ] 注释：只写 non-obvious reason，无残留中间状态、无被注释掉的旧代码
- [ ] 日志：来源只有 `astrbot.api` 的 logger（无 `import logging` / `logging.getLogger` / 第三方日志库），`[{PLUGIN_NAME}]` 前缀，异常分类记录，无空 catch
- [ ] CHANGELOG：`[Unreleased]` 已同步（新增则追加、同一变化则合并、发版前被撤销则删除对应条目，不残留相对上一版不成立的内容），**只写相对上一版（上一次发布）的变化**、同一变化已合并为一条（无重复条目），条目面向用户（无内部实现细节、无复杂形容即可看懂），保留了他人的既有记录
- [ ] README：涉及用户可见变更时已同步更新，且面向用户书写（无实现原理与内部细节）
- [ ] README 配置板块：> 4 项时已按类别分组，单类 ≥ 4 项已用 `<details>` 折叠且 summary 自解释，首次必填的关键配置没被藏进折叠（配置表是备查资料，宁折叠勿铺长）
- [ ] README 头部：首行是 `<img src="logo.png" alt="插件名" width="160" />`，中英两版都有，`alt` 已填，头部元素间无空行
- [ ] 标签：`metadata.yaml` 的 `tags` 是全量关键词且**一个标签一个概念**（复合词已拆开，未因 README 只显示重点而删减）；中英两份 README 头部只列插件真正的重点功能（数量不限，可为 `tags` 的变体，但不虚构能力）
- [ ] README 安装：未写分步「快速开始/安装」（插件市场/安装页装完即用）；版本与协议端仅在确有明确限制时才写，最低版本能明确时写进 `metadata.yaml` 的 `astrbot_version`（不在 README 重复，也不填估算值）
- [ ] 许可证：未自行创建 `LICENSE`、README 中无许可证小节/徽章/许可证名（用户明确指定许可证时才建 `LICENSE`，仍不写进 README）
- [ ] 版本号：日常任务不递增版本号；仅发版任务改 `metadata.yaml` 的 `version`（与 CHANGELOG 新版本段、tag 一致），并把 `@register`、README 徽章、i18n 等辅助位置同步到同一版本号
- [ ] 配置：新增配置项已按扁平 `{key: {...}}` 格式写进 `_conf_schema.json`，并在代码中同步读写
- [ ] 视图（改动或新增 `views/` 时）：通信只走 bridge（无裸 `fetch`/`EventSource`）、脚本是外部 `type="module"` 或 head 里显式引入 SDK、拿 bridge 有兜底报错、没有用 `localStorage` 或 `target="_blank"`、上传自己限了大小、视图标题已进 `.astrbot-plugin/i18n/<locale>.json` 的 `views.<name>`
- [ ] 提交信息：Conventional Commits 格式（`type: 中文短句式`）
- [ ] 提交前展示：已给出待提交文件清单、`git diff --stat`、2–3 个候选提交标题（逐条注明侧重并标出推荐项），并取得用户对本次改动的明确确认（一次性授权，未沿用上一轮）
- [ ] 本地测试：`python -c "import main"` 无语法错误（或 ruff 格式通过）
- [ ] 发送入口：改过 `send` 包装后，重载两次不叠层、`terminate()` 能完整还原、`send(None)` 仍透传
- [ ] 审核兜底：新增分支同时定义 `fail_mode` 与 `llm.fail_action` 下的行为，没有「静默放行」路径
- [ ] 面板：改接口时同步 `core/panel.py`、`main.py` 路由、`views/panel` 调用与 `EP` 表
- [ ] 配置 i18n：新增枚举项时 `.astrbot-plugin/i18n` 两份 locale 的 `labels` 与 `options` 数量一致
