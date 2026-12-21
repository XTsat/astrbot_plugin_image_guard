<div align="center">
<img src="logo.png" alt="Image Guard" width="160" />
<h1>Image Guard</h1>
<p><strong>Every outgoing image gets a local NSFW check first: only the detected spots are covered, and when the check cannot run the fallback policy applies — no image ever leaves unchecked</strong></p>
<p><sub>image guard &nbsp;&nbsp; partial censorship &nbsp;&nbsp; NSFW detection &nbsp;&nbsp; local inference &nbsp;&nbsp; proactive push</sub></p>
<p><a href="README.md">中文</a> &nbsp;/&nbsp; <strong>English</strong></p>
</div>

## Features

- **Every image is checked before it is sent**: each image the bot is about to send passes a local NSFW check first, and goes out only once there is a verdict. That covers images in plugin replies, images in LLM replies, images the LLM sends on its own through the `send_message_to_user` tool, images pushed with `context.send_message` (including scheduled tasks and cross-session pushes), and images sent through the open API (`/api/v1/im/messages`) or pushed directly by session
- **Only the spots that matter are covered**: detected nudity is covered in place and the rest of the picture stays intact; with nothing detected the original goes out untouched, so quality is never wasted
- **Three censor styles**: mosaic, gaussian blur and black bars, all sharing the same block size, padding and full-image threshold controls
- **Large detections cover the whole image**: when the detected areas add up past a configurable share of the picture, the whole image is covered instead, so nothing slips through the gaps
- **A fallback whenever the check fails**: if detection is unavailable, times out or the image cannot be fetched, your chosen policy applies — cover the whole image and send it (default), drop that image, or send the original; a broken check never turns into an unchecked image on the wire
- **The same image is never covered twice**: a picture repeated within one message is checked once and covered once, so it does not get progressively darker
- **An optional note when images are dropped**: with the notice option (`notice`) on, the affected message gains one line: "有 N 张图片未通过审核，已拦下"
- **Local detection stays on your machine**: NSFW detection runs entirely locally; images only leave your machine once you turn on model review
- **Check it any time**: `/图审状态` shows whether it is active, how many send entry points it has taken over, the failure policy, the model preset and whether the weights are in place
- **Built-in panel**: open “Image Guard Panel” from the plugin detail page to drop an image in and see the detected boxes, re-censor with different settings and download the result; weights are grouped by family, and runtime status, send channels and every setting live there too
- **Optional model review**: when enabled, every image is also judged by a vision-capable model, and handled per specific category (do not send it / cover the whole image / pass it) — a separate path from spot-censoring nudity
- **A service for other plugins**: other plugins can call this plugin through the AstrBot plugin service interface (AstrBot 4.30.4+, service ID `image-guard`) for image detection, box-based censoring, model review, or check-and-censor in one call — no need to install weights or wire up a model again

### First time you turn it on

It works right after installation and starts **off**, so switch on the master switch (`switches.enable`) in the Switches group of the plugin settings. The first time you enable it, the detection runtime is installed automatically (about 100MB) and the weights are downloaded in the background (default preset `s_int8`, realistic small int8, about 10MB, which handles both photos and anime art); it only takes effect **once that download finishes**, and everything sent before then follows the failure policy (`basic.fail_mode`). Weights live in the `models/` folder of the plugin data directory, and you can also drop your own `.onnx` file there.

## Commands

| Command | Permission | Description |
|---------|------------|-------------|
| `/图审状态` (alias `/出图审核状态`) | Admin | Show whether checking is active, how many send entry points it has taken over, the failure policy, the model preset and whether the weights are in place |

## Panel

Open “Image Guard Panel” from the plugin detail page in the WebUI. Five tabs:

| Tab | What it does |
|-----|--------------|
| Test | Drop / click / paste an image to see the explicit score, the detected boxes and the censor result; change style, block size, padding and the full-image threshold to re-censor on the spot; download the censored file; try a single model-review run |
| Weights | Presets are grouped into three families (realistic / anime detection / anime segmentation), with realistic first because it copes with both photos and anime art, each stating what it suits and where it falls short; licence, size and install state of every preset; download with progress, delete, or upload your own `.onnx` and install it as a preset |
| Status | Guard switch, failure policy, how many send entry points are intercepted, pass / censored / blocked counters, runtime readiness, free disk space and temporary storage usage; a table lists how each of the ten violation categories is handled; **every setting shown here is editable in place** (switch, failure policy, model parameters, model review, the ten category actions, censoring parameters, send limits) and takes effect immediately, so you no longer have to detour to the Settings tab; refreshes every 5 seconds, and you can stop it |
| Channels | Lists every outgoing image entry point (event replies, proactive sends, per-session pushes) and whether it is really intercepted right now, plus whether each loaded platform supports per-session push; each channel also shows this process's counts (passed / censored / failed / dropped). Channels that are not intercepted, such as streaming replies, direct protocol calls and image links in plain text, are marked unsupported with the reason |
| Settings | The full configuration form, with the groups (basic / censoring / model & detection / model review) in a left-hand sidebar, including the advanced items the status tab omits (provider override, extra rules, cache TTL, …); saving takes effect immediately, no plugin reload needed |

The panel works even when the guard is off, so you can try detection and censoring before enabling it.

## For other plugins

The plugin exposes its moderation and censoring capability as an AstrBot plugin service (AstrBot 4.30.4+): it is provided as soon as the plugin loads and does not require the Image guard switch; other plugins call it with `ctx.service.require` and do not need to install weights or wire up a model again.

- Plugin ID: `xtsat/astrbot_plugin_image_guard`
- Service ID: `image-guard` — four methods, usable separately or as one call

```python
service = await ctx.service.require(
    plugin_id="xtsat/astrbot_plugin_image_guard",
    service_id="image-guard",
)

# check and censor in one call (same rules and fallbacks as the send path)
result = await service.moderate("/path/to/image.jpg")
if result["action"] == "censor":
    send(result["path"])          # censored copy, ready to send
elif result["action"] == "pass":
    send("/path/to/image.jpg")    # original, untouched
# "block": do not send

# or use a single capability
det = await service.detect("/path/to/image.jpg")       # detection only: boxes, score
await service.censor("/path/to/image.jpg", boxes=det["boxes"])   # censor given boxes
await service.review("/path/to/image.jpg")            # model review only
```

| Method | Arguments | Key result fields |
|--------|-----------|-------------------|
| `detect` | `image`, `threshold?` | `ok`, `score` (0-100 explicit score), `coverage`, `boxes`, `labels`, `detections`, `width`, `height` |
| `censor` | `image`, `boxes?` or `full?`, `style?`, `block?`, `padding?`, `full_area?` | `ok`, `changed`, `full`, `path` (product), `bytes`, `coverage` |
| `review` | `image` | `ok`, `violation`, `categories`, `severity`, `reason`, `confidence`, `action`, `cached` |
| `moderate` | `image`, `use_llm?`, `style?`, `block?`, `padding?`, `full_area?`, `threshold?` | `ok`, `action` (`pass` / `censor` / `block`), `path`, `censored`, `full`, `score`, `boxes`, `labels`, `review` |

Notes:

- `image` accepts a local path, `file://`, `http(s)://` or `base64://<base64>`; all arguments and results are plain serializable types
- censoring works on a copy and never touches the original; products live under the plugin data directory's `temp/` and expire automatically
- when `ok` is `false`, check `error`; `moderate` still returns a deterministic action following the plugin's failure policy, never a silent pass
- `moderate` results are recorded as already reviewed: hand the `pass` original or the `censor` product to the send path and the send guard will not review it again even when the global switch is on (the other three methods are building blocks and are not recorded)

## Configuration

Change these on the plugin settings page in the WebUI; they take effect immediately, no restart needed.

Configuration is organized into five groups: **Switches / Basic / Censoring / Model and detection / Model review**. Only Switches is expanded by default; the other groups are collapsed — click a group title to expand it.

### Switches (`switches`)

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Master switch · 总开关 (`switches.enable`) | bool | off | Once on, it takes over every image the whole bot sends, including images from other plugins and images the LLM sends on its own |
| Model detection · 模型检测 (`switches.model`) | bool | on | Local NSFW model detection: only detected spots are covered. Turn it off to skip local detection (when you only want the model review) |
| Model review · 大模型检测 (`switches.llm`) | bool | off | Judge every image with a vision-capable model before sending. **Images are uploaded to the provider you pick** (local or self-hosted models stay on your machine) |

### Basic (`basic`)

<details>
<summary>Basic (4 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| When the check fails · 审核失败时 (`basic.fail_mode`) | string | cover whole image | What to do when detection is unavailable, times out or the image cannot be fetched: cover the whole image and send it (no model needed), drop that image, or send the original |
| Images per message · 单条消息最多审几张 (`basic.max_images`) | int | 8 | 8 by default, 0 = no limit; images beyond the cap follow the failure policy |
| Timeout per image · 单张审核超时（秒） (`basic.timeout`) | int | 20 | 20 seconds by default; a timeout follows the failure policy so the send path never hangs |
| Note when images are dropped · 拦下图后补一句提示 (`basic.notice`) | bool | off | When on, a message with blocked images gains one line: "有 N 张图片未通过审核，已拦下" |

</details>

### Censoring (`censor`)

<details>
<summary>Censoring (4 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Censor style · 打码样式 (`censor.style`) | string | mosaic | How detected areas are covered: mosaic, gaussian blur or black bars |
| Mosaic block size · 马赛克块大小 (`censor.block`) | int | 14 | Mosaic block size in pixels; larger means heavier censoring |
| Box padding · 打码框外扩像素 (`censor.padding`) | int | 12 | Pixels added around each detected box, so edges are not left half-visible |
| Full-image area threshold · 整张打码的面积阈值 (`censor.full_area`) | float | 0.45 | When the detected areas cover more than this share of the image, the whole image is covered; 0 disables that fallback |

</details>

### Model and detection (`model`)

<details>
<summary>Model and detection (4 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Model preset · 模型档位 (`model.preset`) | string | `s_int8` | Which weights to use. The realistic family (`s_int8`, `s_fp32`, `m_int8`, `m_fp32`, `n_int8`, `n_fp32`) comes first: it carries scene categories such as anus and make_love and works for both photos and anime art; the anime family (`anime_n`, `anime_s`, `anime_seg_n`, `anime_seg_m`) has higher recall on anime art only |
| Detection threshold · 检测阈值 (`model.threshold`) | float | 0.05 | Confidence floor for calling something nudity; raise it to censor less but miss more, lower it to be more sensitive |
| Input size · 推理输入尺寸 (`model.imgsz`) | int | 960 | Size the image is scaled to before inference; larger is slower and finer, and the default 960 gives the tightest boxes on explicit art |
| Auto-download weights · 缺失时自动下载权重 (`model.auto_download`) | bool | on | Download missing weights automatically; turn it off and you must place the `.onnx` file in `models/` yourself |

</details>

### Model review (`llm`)

The model review switch lives in the Switches group (`switches.llm`); these are its settings.

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Provider · 提供商 (`llm.provider_id`) | string | empty | Which chat model reviews the image, picked from the providers you have configured (empty means the current session model). It must accept images — a text-only model fails immediately |

<details>
<summary>Model review (the other 7 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Prompt · 提示词 (`llm.prompt`) | text | built-in | The system prompt sent to the model (role + output format); empty uses the built-in (the criteria table, rules and JSON contract are appended automatically) |
| Violation categories · 违规事项 (`llm.criteria`) | template_list | built-in 10 | A list, one entry per category, free to add/remove/edit. Each entry: key (English id the model outputs), name, criteria text, action on a hit (do not send / cover the whole image / pass) |
| Review timeout in seconds · 单张审查超时（秒） (`llm.timeout`) | int | 30 | Timeout per image; falling back to the failure option below |
| Images reviewed per message · 单条消息最多审几张 (`llm.max_images`) | int | 4 | Extra images are not reviewed and go straight to local detection (saves cost, avoids false blocks); 0 means no limit |
| When the review cannot run · 审查跑不成时 (`llm.fail_action`) | string | follow the local result | On timeout, error or a model without image support: follow the local result (default — leave the decision to local detection and keep running it); cover the whole image; do not send it; or pass the original through (no local detection either) |
| Notice after a model block · 拦下后补一句提示 (`llm.notice`) | bool | off | Add “N image(s) failed the model review and were dropped” to the message, without naming the category |
| Verdict cache in seconds · 判定缓存（秒） (`llm.cache_ttl`) | int | 600 | The same image is not reviewed twice within this window; 0 disables caching |

**Violation categories (`llm.criteria`)** is an AstrBot list template (`template_list`), one entry per category with key / name / criteria / action, where action is `block` (do not send) / `blur` (cover the whole image) / `pass` — it defines both the categories and their actions. Defaults:

| Category | key | Default action |
|----------|-----|----------------|
| Explicit sexual content | `sexual_explicit` | cover whole image |
| Suggestive content | `sexual_suggestive` | pass |
| Sexualised minors | `minor_sexual` | do not send (default; configurable, but relaxing it is not advised) |
| Gore | `gore` | do not send |
| Violence and abuse | `violence` | cover whole image |
| Illegal goods | `illegal_goods` | do not send |
| Other people's privacy | `privacy` | do not send |
| Promotional QR codes | `contact_qr` | cover whole image |
| Politically sensitive | `politics` | do not send |
| Other inappropriate | `other` | pass |

When several categories match, the strictest action wins: do not send > cover whole image > pass. Add, remove or edit entries to change the categories, criteria and actions; entries with an empty or duplicate `key` are skipped, so pick a `key` that is unique. `minor_sexual` defaults to “do not send” and is best left that way.

</details>

## Limitations

- **Two kinds of images are out of scope**: (1) images a plugin sends by calling the protocol-side API directly, bypassing AstrBot; (2) image links pasted as plain text — those are text, not image components
- **Streaming replies are out of scope**: each streamed chunk is sent directly by the platform adapter, bypassing the send entry points; whether it is checked depends on that adapter's streaming implementation (the panel's Channels tab lists the actual behaviour). Turn off streaming replies (`provider_settings.streaming_response`) if you do not want that gap
- **Images only**: video, voice and files are not covered
- **The whole bot gets a little slower**: every outgoing image goes through the model, roughly 0.5–1 second each on CPU (about 0.5 second for a typical screenshot in our tests), so messages with many images are processed in a queue
- **A failed check follows the fallback policy**: the whole image is covered and sent by default, never silently passed; switch the failure policy (`basic.fail_mode`) to drop the image or send the original instead
- **Model review sends images out**: enabling it sends images to the provider you choose (unless it is local or self-hosted) and costs money per call; one image takes about 2 seconds, far slower than local detection, so messages with many images get noticeably slower
- **Models misjudge**: violation calls are subjective — a normal image may be blocked and a mild violation may slip through; try a few real images in the panel's Test tab before enabling it for real traffic
- **Only ONNX weights are supported**: the default `s_int8` (realistic family, about 10MB) is the general-purpose choice for both photos and anime art; when your traffic is purely anime or doujin art, switch to an anime preset (`anime_n` etc.) for higher recall and a smaller file
