<div align="center">
<img src="logo.png" alt="Image Guard" width="160" />
<h1>Image Guard</h1>
<p><strong>Every outgoing image gets a local NSFW check first: only the detected spots are covered, and when the check cannot run the fallback policy applies — no image ever leaves unchecked</strong></p>
<p><sub>image guard &nbsp;&nbsp; partial censorship &nbsp;&nbsp; NSFW detection &nbsp;&nbsp; local inference &nbsp;&nbsp; proactive push</sub></p>
<p><a href="README.md">中文</a> &nbsp;/&nbsp; <strong>English</strong></p>
</div>

## Features

- **Every image is checked before it is sent**: each image the bot is about to send passes a local NSFW check first, and goes out only once there is a verdict. That covers images in plugin replies, images in LLM replies, images the LLM sends on its own through the `send_message_to_user` tool, and images pushed with `context.send_message` (including scheduled tasks and cross-session pushes)
- **Only the spots that matter are covered**: detected nudity is covered in place and the rest of the picture stays intact; with nothing detected the original goes out untouched, so quality is never wasted
- **Three censor styles**: mosaic, gaussian blur and black bars, all sharing the same block size, padding and full-image threshold controls
- **Large detections cover the whole image**: when the detected areas add up past a configurable share of the picture, the whole image is covered instead, so nothing slips through the gaps
- **A fallback whenever the check fails**: if detection is unavailable, times out or the image cannot be fetched, your chosen policy applies — cover the whole image and send it (default), drop that image, or send the original; a broken check never turns into an unchecked image on the wire
- **The same image is never covered twice**: a picture repeated within one message is checked once and covered once, so it does not get progressively darker
- **An optional note when images are dropped**: with the notice option (`notice`) on, the affected message gains one line: "有 N 张图片未通过审核，已拦下"
- **Detection stays on your machine**: images are never uploaded to a third party
- **Check it any time**: `/图审状态` shows whether it is active, how many send entry points it has taken over, the failure policy, the model preset and whether the weights are in place

### First time you turn it on

It works right after installation and starts **off**, so switch on Image guard (`enable`) in the plugin settings. The first time you enable it, the detection runtime is installed automatically (about 100MB) and the weights are downloaded in the background (default preset `anime_n`, about 12MB); it only takes effect **once that download finishes**, and everything sent before then follows the failure policy (`fail_mode`). Weights live in the `models/` folder of the plugin data directory, and you can also drop your own `.onnx` file there.

## Commands

| Command | Permission | Description |
|---------|------------|-------------|
| `/图审状态` (alias `/出图审核状态`) | Admin | Show whether checking is active, how many send entry points it has taken over, the failure policy, the model preset and whether the weights are in place |

## Configuration

Change these on the plugin settings page in the WebUI; they take effect immediately, no restart needed.

### Top-level settings

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Image guard · 出图审核 (`enable`) | bool | off | Master switch. Once on, it takes over every image the whole bot sends, including images from other plugins and images the LLM sends on its own |
| When the check fails · 审核失败时 (`fail_mode`) | string | cover whole image | What to do when detection is unavailable, times out or the image cannot be fetched: cover the whole image and send it (no model needed), drop that image, or send the original |

<details>
<summary>Pacing and notices (3 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Images per message · 单条消息最多审几张 (`max_images`) | int | 8 | 8 by default, 0 = no limit; images beyond the cap follow the failure policy |
| Timeout per image · 单张审核超时（秒） (`timeout`) | int | 20 | 20 seconds by default; a timeout follows the failure policy so the send path never hangs |
| Note when images are dropped · 拦下图后补一句提示 (`notice`) | bool | off | When on, a message with blocked images gains one line: "有 N 张图片未通过审核，已拦下" |

</details>

### Censoring (`censor`)

<details>
<summary>Censoring (4 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Censor style · 打码样式 (`censor.style`) | string | mosaic | How detected areas are covered: mosaic, gaussian blur or black bars |
| Mosaic block size · 马赛克块大小 (`censor.block`) | int | 14 | Mosaic block size in pixels; larger means heavier censoring |
| Box padding · 打码框外扩像素 (`censor.padding`) | int | 12 | Pixels added around each detected box, so edges are not left half-visible |
| Full-image area threshold · 整张打码的面积阈值 (`censor.full_area`) | float | 0.3 | When the detected areas cover more than this share of the image, the whole image is covered; 0 disables that fallback |

</details>

### Model and detection (`model`)

<details>
<summary>Model and detection (4 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Model preset · 模型档位 (`model.preset`) | string | `anime_n` | Which weights to use. Anime-oriented: `anime_n`, `anime_s`, `anime_seg_n`, `anime_seg_m`; photo-oriented: `m_fp32`, `m_int8`, `s_fp32`, `s_int8`, `n_fp32`, `n_int8` |
| Detection threshold · 检测阈值 (`model.threshold`) | float | 0.03 | Confidence floor for calling something nudity; raise it to censor less but miss more, lower it to be more sensitive |
| Input size · 推理输入尺寸 (`model.imgsz`) | int | 960 | Size the image is scaled to before inference; larger is slower and finer, and the default 960 gives the tightest boxes on explicit art |
| Auto-download weights · 缺失时自动下载权重 (`model.auto_download`) | bool | on | Download missing weights automatically; turn it off and you must place the `.onnx` file in `models/` yourself |

</details>

## Limitations

- **Two kinds of images are out of scope**: (1) images a plugin sends by calling the protocol-side API directly, bypassing AstrBot; (2) image links pasted as plain text — those are text, not image components
- **Images only**: video, voice and files are not covered
- **The whole bot gets a little slower**: every outgoing image goes through the model, roughly 0.5–1 second each on CPU (about 0.5 second for a typical screenshot in our tests), so messages with many images are processed in a queue
- **A failed check follows the fallback policy**: the whole image is covered and sent by default, never silently passed; switch the failure policy (`fail_mode`) to drop the image or send the original instead
- **Only ONNX weights are supported**: anime and doujin art works best with the anime presets (default `anime_n`), which have higher recall and a smaller size; switch to a photo-oriented preset when your traffic is mostly real photos
