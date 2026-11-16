// 打码测试页（默认首页）：把图拖进来，跑一次本地 NSFW 检测，看露骨指数、检出框和只糊这些位置之后的样子。
// 通信只走 bridge（ctx.api），禁止裸 fetch；原图用 blob URL 本地预览，打码图用 censor 返回的 data URL。
export default {
  id: "test",
  title: "打码测试",

  mount(root, ctx) {
    "use strict";

    const el = (id) => root.querySelector("#" + id);
    const api = ctx.api;
    const EP = ctx.EP;
    const toast = ctx.toast;
    const escapeHtml = ctx.escapeHtml;
    const fmtBytes = ctx.fmtBytes;

    const state = {
      cfg: null,
      items: new Map(),
      currentId: null,
      presets: [],
      style: "mosaic",
      styles: [],
      imgsz: 960,
      viewMode: "censor", // censor | orig
      peeking: false,
      showBoxes: true,
      forceFull: false,
      // 模型审查：只留「当前这张图」的一次试跑结果，切图就清空，绝不留上一张的结论
      review: null,
      reviewing: false,
      reviewError: "",
    };

    // 试跑请求的序号：切图或重跑之后，迟到的旧响应一律丢掉
    let reviewToken = 0;

    // ---- 小工具 ----

    function debounce(fn, wait) {
      let timer = 0;
      return (...args) => {
        clearTimeout(timer);
        timer = setTimeout(() => fn(...args), wait);
      };
    }

    const current = () => (state.currentId ? state.items.get(state.currentId) : null);

    /** 置信度/露骨指数的颜色分档：只是给人一眼的分级，不参与任何判断。 */
    function toneOf(value) {
      if (value == null) return "";
      if (value < 5) return "ok";
      if (value < 15) return "warn";
      return "bad";
    }

    // ---- 初始化 ----

    async function boot() {
      let cfg;
      try {
        cfg = await ctx.describe();
      } catch (err) {
        fatal(`读不到插件信息：${err && err.message ? err.message : err}`);
        el("thumbs").innerHTML = '<li class="list-empty">后端没有响应<br />稍后刷新页面再试</li>';
        return;
      }
      state.cfg = cfg;

      const options = cfg.options || {};
      const model = cfg.model || {};
      const censor = cfg.censor || {};

      renderPresets(options.presets || [], model.preset || "");

      const [tMin, tMax] = options.threshold_range || [0.01, 0.3];
      const threshold = Number(model.threshold) || tMin;
      el("threshold").min = String(tMin);
      el("threshold").max = String(tMax);
      el("threshold").value = String(threshold);
      el("thresholdNum").min = String(tMin);
      el("thresholdNum").max = String(tMax);
      el("thresholdNum").value = String(threshold);

      const choices = options.imgsz_choices || [640, 960, 1280];
      el("imgsz").innerHTML = choices
        .map((value) => `<option value="${value}">${value}</option>`)
        .join("");
      el("imgsz").value = String(choices.includes(model.imgsz) ? model.imgsz : choices[0]);
      state.imgsz = Number(el("imgsz").value);

      setRange("block", options.block_range, censor.block);
      setRange("padding", options.padding_range, censor.padding);
      setRange("fullArea", options.full_area_range, censor.full_area);

      state.styles = options.styles || [];
      state.style = censor.style || (state.styles[0] && state.styles[0].value) || "mosaic";
      el("styleSeg").innerHTML = state.styles
        .map(
          (item) =>
            `<button type="button" data-style="${escapeHtml(item.value)}"${
              item.value === state.style ? ' class="on"' : ""
            }>${escapeHtml(item.label || item.value)}</button>`,
        )
        .join("");

      syncSliderLabels();
      bindEvents();
      render();
    }

    /** 把 [min, max] 与初始值写进一个 range 控件；后端没给范围就保留 HTML 里的兜底值。 */
    function setRange(id, range, value) {
      const node = el(id);
      if (Array.isArray(range) && range.length === 2) {
        node.min = String(range[0]);
        node.max = String(range[1]);
      }
      const fallback = Number(node.value);
      const next = value == null || Number.isNaN(Number(value)) ? fallback : Number(value);
      node.value = String(next);
    }

    function fatal(message) {
      toast(message, true);
    }

    function bindEvents() {
      el("drop").addEventListener("click", () => el("file").click());
      el("placeholder").addEventListener("click", () => el("file").click());
      el("file").addEventListener("change", (event) => {
        addFiles(event.target.files);
        event.target.value = "";
      });

      ["dragenter", "dragover"].forEach((name) =>
        document.addEventListener(name, (event) => {
          event.preventDefault();
          el("drop").classList.add("hot");
        }),
      );
      ["dragleave", "drop"].forEach((name) =>
        document.addEventListener(name, (event) => {
          event.preventDefault();
          el("drop").classList.remove("hot");
          if (name === "drop" && event.dataTransfer) addFiles(event.dataTransfer.files);
        }),
      );

      document.addEventListener("paste", (event) => {
        const files = Array.from((event.clipboardData && event.clipboardData.files) || []);
        if (files.length) addFiles(files);
      });

      el("preset").addEventListener("change", () => {
        syncModelHint();
        invalidateScores();
        requestScore(state.currentId, true);
      });

      el("imgsz").addEventListener("change", () => {
        state.imgsz = Number(el("imgsz").value) || state.imgsz;
        invalidateScores();
        requestScore(state.currentId, true);
      });

      const applyThreshold = debounce((value) => {
        el("threshold").value = value;
        el("thresholdNum").value = value;
        invalidateScores();
        requestScore(state.currentId, true);
      }, 320);
      el("threshold").addEventListener("input", (event) => applyThreshold(event.target.value));
      el("thresholdNum").addEventListener("change", (event) => {
        const min = Number(el("thresholdNum").min) || 0.01;
        const max = Number(el("thresholdNum").max) || 0.3;
        const value = Math.min(max, Math.max(min, Number(event.target.value) || min));
        applyThreshold(String(value));
      });

      el("styleSeg").addEventListener("click", (event) => {
        const button = event.target.closest("button[data-style]");
        if (!button) return;
        state.style = button.dataset.style;
        [...el("styleSeg").children].forEach((node) => node.classList.toggle("on", node === button));
        recensor();
      });

      const onCensorParam = debounce(() => {
        syncSliderLabels();
        recensor();
      }, 220);
      el("block").addEventListener("input", onCensorParam);
      el("padding").addEventListener("input", onCensorParam);
      el("fullArea").addEventListener("input", onCensorParam);

      el("showBoxes").addEventListener("change", (event) => {
        state.showBoxes = event.target.checked;
        paint();
      });
      el("forceFull").addEventListener("change", (event) => {
        state.forceFull = event.target.checked;
        recensor();
      });

      el("viewSeg").addEventListener("click", (event) => {
        const button = event.target.closest("button[data-view]");
        if (!button) return;
        state.viewMode = button.dataset.view;
        [...el("viewSeg").children].forEach((node) => node.classList.toggle("on", node === button));
        paint();
      });

      const peek = el("btnPeek");
      const startPeek = () => {
        state.peeking = true;
        paint();
      };
      const stopPeek = () => {
        if (!state.peeking) return;
        state.peeking = false;
        paint();
      };
      // 「按住看原图」：指针按下看原图，松开/移出/失焦都回到打码图，别让预览卡在原图
      peek.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        startPeek();
      });
      peek.addEventListener("pointerup", stopPeek);
      peek.addEventListener("pointerleave", stopPeek);
      peek.addEventListener("pointercancel", stopPeek);
      window.addEventListener("blur", stopPeek);

      el("btnCensor").addEventListener("click", () => recensor(true));
      el("btnDownload").addEventListener("click", download);
      el("btnClear").addEventListener("click", clearAll);
      el("btnReview").addEventListener("click", () => runReview());
      el("btnGoModels").addEventListener("click", () => ctx.go("models"));
      el("thumbs").addEventListener("click", onThumbClick);
    }

    // ---- 顶部参数条 ----

    /** 档位下拉：全部档位都列出来（没装的标出来并给一句提示），装没装由后端说了算。 */
    function renderPresets(presets, preferred) {
      state.presets = presets || [];
      el("preset").innerHTML = state.presets
        .map(
          (item) =>
            `<option value="${escapeHtml(item.value)}">${escapeHtml(item.label || item.value)}${
              item.installed ? "" : "（未安装）"
            }</option>`,
        )
        .join("");
      if (!state.presets.length) {
        el("preset").innerHTML = '<option value="">没有可用的模型档位</option>';
        el("preset").disabled = true;
      } else {
        const wanted = state.presets.some((item) => item.value === preferred)
          ? preferred
          : (state.presets.find((item) => item.installed) || state.presets[0]).value;
        el("preset").value = wanted;
      }
      syncModelHint();
    }

    function syncModelHint() {
      const hint = el("modelHint");
      const item = state.presets.find((entry) => entry.value === el("preset").value);
      if (!item) {
        hint.className = "hint-inline warn";
        hint.textContent = "没有档位，先去「模型下载」页装一个";
        return;
      }
      if (!item.installed) {
        hint.className = "hint-inline warn";
        hint.textContent = `${item.filename || item.value} 还没下载`;
        return;
      }
      hint.className = "hint-inline";
      hint.textContent = item.filename || "";
    }

    function syncSliderLabels() {
      el("blockVal").textContent = el("block").value;
      el("paddingVal").textContent = el("padding").value;
      el("fullAreaVal").textContent = Number(el("fullArea").value).toFixed(2);
    }

    // ---- 图片 ----

    function suffixOf(name, type) {
      const dot = String(name || "").lastIndexOf(".");
      if (dot > 0 && String(name).length - dot <= 6) return String(name).slice(dot).toLowerCase();
      if ((type || "").includes("png")) return ".png";
      if ((type || "").includes("webp")) return ".webp";
      return ".jpg";
    }

    function newItem(info) {
      return {
        id: info.image_id,
        name: info.name,
        bytes: info.bytes,
        width: info.width,
        height: info.height,
        url: info.url,
        score: null, // panel/score 的整个 payload 放这里，渲染只读它
        failed: false,
        error: "",
        stale: false,
        scoring: null,
        needsRescore: false,
        scoreToken: 0,
        censor: null, // panel/censor 的整个 payload
        censorToken: 0,
      };
    }

    async function addFiles(fileList) {
      const files = Array.from(fileList || []).filter((file) => (file.type || "").startsWith("image/"));
      if (!files.length) {
        if (fileList && fileList.length) toast("这些文件不是图片", true);
        return;
      }
      const limits = (state.cfg && state.cfg.limits) || {};
      const maxBytes = Number(limits.max_upload_bytes) || 0;
      const maxImages = Number(limits.max_images) || 0;

      for (const file of files) {
        if (maxBytes && file.size > maxBytes) {
          toast(`${file.name || "这张图"} ${fmtBytes(file.size)} 超过上限 ${fmtBytes(maxBytes)}`, true);
          continue;
        }
        if (maxImages && state.items.size >= maxImages) {
          toast(`面板最多同时留 ${maxImages} 张，先删掉几张再传`, true);
          break;
        }
        try {
          const info = await api.upload(EP.upload, file);
          state.items.set(info.image_id, newItem({
            image_id: info.image_id,
            name: file.name || `粘贴图片${suffixOf(file.name, file.type)}`,
            bytes: info.bytes,
            width: info.width,
            height: info.height,
            url: URL.createObjectURL(file),
          }));
          state.currentId = info.image_id;
          clearReview();
          render();
          await requestScore(info.image_id, true);
        } catch (err) {
          toast(`上传失败：${err && err.message ? err.message : err}`, true);
        }
      }
    }

    function onThumbClick(event) {
      const del = event.target.closest(".del");
      const node = event.target.closest(".thumb");
      if (!node) return;
      if (del) {
        // 删除按钮在列表项里面，不拦住就会顺带把这张图选中
        event.stopPropagation();
        removeItem(node.dataset.id);
        return;
      }
      select(node.dataset.id);
    }

    function select(id) {
      if (state.currentId === id) return;
      state.currentId = id;
      clearReview();
      render();
      const item = current();
      if (item && item.score == null && !item.failed && !item.scoring) requestScore(id, true);
    }

    function invalidateScores() {
      state.items.forEach((item) => {
        if (item.score != null) item.stale = true;
      });
    }

    function removeItem(id) {
      const item = state.items.get(id);
      if (!item) return;
      if (item.url && item.url.startsWith("blob:")) URL.revokeObjectURL(item.url);
      state.items.delete(id);
      // 后端那份暂存也顺手释放；失败无所谓，超出上限会自己挤掉最早的
      api.post(EP.imageDelete, { image_id: id }).catch(() => {});
      if (state.currentId === id) {
        const next = state.items.keys().next();
        state.currentId = next.done ? null : next.value;
      }
      clearReview();
      render();
      const active = current();
      if (active && active.score == null && !active.failed && !active.scoring) {
        requestScore(active.id, true);
      }
    }

    function clearAll() {
      if (!state.items.size) {
        toast("列表已经是空的");
        return;
      }
      const ids = [...state.items.keys()];
      state.items.forEach((item) => {
        if (item.url && item.url.startsWith("blob:")) URL.revokeObjectURL(item.url);
      });
      state.items.clear();
      state.currentId = null;
      clearReview();
      ids.forEach((id) => api.post(EP.imageDelete, { image_id: id }).catch(() => {}));
      render();
    }

    // ---- 检测（panel/score）----

    /** 同一张图的评分请求串行化：正在跑就只记一笔「回头再算」，避免重复请求与结果错序。 */
    function requestScore(id, force) {
      const item = id ? state.items.get(id) : null;
      if (!item) return Promise.resolve();
      if (item.scoring) {
        item.needsRescore = item.needsRescore || Boolean(force);
        return item.scoring;
      }
      if (!force && item.score != null && !item.stale) return Promise.resolve();

      item.scoring = runScore(item).finally(() => {
        item.scoring = null;
        // 列表里的「检测中…」分片要等这一笔结束才换成分数：跑分过程中已经渲染过一次
        renderList();
        renderSummary();
        if (item.needsRescore) {
          item.needsRescore = false;
          requestScore(item.id, true);
        }
      });
      return item.scoring;
    }

    async function runScore(item) {
      const token = ++item.scoreToken;
      try {
        const data = await api.post(EP.score, {
          image_id: item.id,
          preset: el("preset").value,
          threshold: Number(el("thresholdNum").value),
          imgsz: Number(el("imgsz").value) || state.imgsz,
        });
        if (token !== item.scoreToken) return; // 已有更新的请求在跑，丢掉这次结果
        item.score = data;
        item.failed = Boolean(data.failed);
        item.error = data.error || "";
        item.stale = false;
        if (data.width) item.width = data.width;
        if (data.height) item.height = data.height;
        item.censor = null;
      } catch (err) {
        if (token !== item.scoreToken) return;
        item.score = null;
        item.failed = true;
        item.error = err && err.message ? err.message : String(err);
        item.censor = null;
      }

      if (item.id === state.currentId) {
        render();
        if (!item.failed) recensor();
      } else {
        renderList();
        renderSummary();
      }
    }

    // ---- 打码（panel/censor）----

    /** 请求打码：勾了「整张打码预览」就用一个盖满整图的框，看 full_area 的效果。 */
    async function recensor(manual) {
      const item = current();
      if (!item) return;
      const boxes = boxesFor(item);
      if (!boxes.length) {
        renderCensorState();
        if (manual) toast("还没有检出框，没什么可糊的", true);
        return;
      }

      const token = ++item.censorToken;
      try {
        const data = await api.post(EP.censor, {
          image_id: item.id,
          boxes,
          style: state.style,
          block: Number(el("block").value),
          padding: Number(el("padding").value),
          full_area: Number(el("fullArea").value),
        });
        if (token !== item.censorToken) return; // 参数又变了，这次结果已经过期
        item.censor = data;
        paint();
        renderCensorState();
        if (manual) toast(data.changed ? `已重新打码${data.full ? "（整张）" : ""}` : "这张图没有可糊的位置");
      } catch (err) {
        if (token !== item.censorToken) return;
        item.censor = null;
        renderCensorState(err && err.message ? err.message : "打码失败");
        if (manual) toast(`打码失败：${err && err.message ? err.message : err}`, true);
      }
    }

    /** 打码用的框：整张预览 → 盖满整图；否则用本次检测的 boxes。 */
    function boxesFor(item) {
      if (state.forceFull) {
        if (!item.width || !item.height) return [];
        return [[0, 0, item.width, item.height]];
      }
      const boxes = (item.score && item.score.boxes) || [];
      return Array.isArray(boxes) ? boxes : [];
    }

    async function download() {
      const item = current();
      if (!item || !item.censor || !item.censor.changed) {
        toast("还没有打码结果：先让这张图跑出检出框，再点「重新打码」", true);
        return;
      }
      const base = (item.name || "image").replace(/\.[^.]+$/, "");
      const ext = String(item.censor.preview || "").startsWith("data:image/png") ? ".png" : ".jpg";
      try {
        await api.download(EP.download, { image_id: item.id }, `${base}_censored${ext}`);
      } catch (err) {
        toast(`下载失败：${err && err.message ? err.message : err}`, true);
      }
    }

    // ---- 模型审查（panel/review）----

    /** describe 里的模型审查快照；后端没上报 llm 段时给 null，卡片说明改成对应文案。 */
    function llmInfo() {
      const llm = state.cfg && state.cfg.llm;
      return llm && typeof llm === "object" ? llm : null;
    }

    /** 事项 key → 中文名：先查 describe().llm.categories，查不到就原样显示 key。 */
    function categoryLabel(key) {
      const info = llmInfo();
      const list = info && Array.isArray(info.categories) ? info.categories : [];
      const hit = list.find((entry) => entry && entry.key === key);
      const label = hit && hit.label ? String(hit.label) : "";
      return label || String(key || "");
    }

    /** 动作枚举 → 中文名（后端没给 action_label 时的兜底）。 */
    function actionLabel(action) {
      return { block: "不发这张", blur: "整张糊", pass: "放行" }[action] || String(action || "—");
    }

    function severityLabel(severity) {
      const text = String(severity || "");
      return { low: "低", medium: "中", high: "高" }[text] || text || "—";
    }

    /** 失败策略的中文说明：优先从后端拼好的 reason 里取，取不到退回 action_label。 */
    function failActionText(data) {
      const hit = /按「([^」]+)」处理/.exec(String(data.reason || ""));
      if (hit) return hit[1];
      return String(data.action_label || actionLabel(data.action));
    }

    /** 完整策略表（10 项）：默认收起，展开是「类别中文名 → 动作中文名」。 */
    function policyHtml(policy) {
      const map = policy && typeof policy === "object" ? policy : {};
      const info = llmInfo();
      const known = (info && Array.isArray(info.categories) ? info.categories : [])
        .map((entry) => entry && entry.key)
        .filter((key) => key && Object.prototype.hasOwnProperty.call(map, key));
      const keys = known.concat(
        Object.keys(map).filter((key) => known.indexOf(key) < 0),
      );
      if (!keys.length) return "";
      const rows = keys
        .map(
          (key) =>
            `<div class="kv"><span>${escapeHtml(categoryLabel(key))}</span><span>${escapeHtml(
              actionLabel(map[key]),
            )}</span></div>`,
        )
        .join("");
      return `<details class="collapse" style="margin-top: var(--sp-2)">
        <summary>策略详情（${keys.length} 项）</summary>
        <div class="collapse-body">${rows}</div>
      </details>`;
    }

    /** 切图 / 删图 / 换图之后：作废在跑的请求，卡片回到「还没跑过」。 */
    function clearReview() {
      reviewToken += 1;
      state.review = null;
      state.reviewError = "";
      state.reviewing = false;
    }

    /** 试跑一次模型审查：每次都真的打接口，不沿用上一次的前端结果。 */
    async function runReview() {
      const item = current();
      if (!item) {
        toast("先传一张图再试跑模型审查", true);
        return;
      }
      if (state.reviewing) return;
      const token = ++reviewToken;
      state.reviewing = true;
      state.review = null;
      state.reviewError = "";
      renderReview();
      try {
        const data = await api.post(EP.review, { image_id: item.id });
        if (token !== reviewToken || state.currentId !== item.id) return;
        state.review = data && typeof data === "object" ? data : {};
      } catch (err) {
        if (token !== reviewToken || state.currentId !== item.id) return;
        state.reviewError = err && err.message ? err.message : String(err);
      } finally {
        if (token === reviewToken && state.currentId === item.id) {
          state.reviewing = false;
          renderReview();
        }
      }
    }

    function renderReview() {
      const item = current();
      const info = llmInfo();

      // 卡片顶部：开关关着、没有可用模型，先告诉用户「试跑能用，但发出去不会生效」
      const notes = [];
      if (!info) {
        notes.push("没有读到模型审查配置（后端没上报 llm 段），试跑仍可用；要在发送时生效请检查插件版本。");
      } else {
        if (!info.enabled) {
          notes.push("模型审查当前关闭，试跑仍可用；要在发送时生效请到设置页打开");
        }
        const providers = Array.isArray(info.providers) ? info.providers : [];
        if (!providers.length) {
          notes.push("没有可用的对话模型，先到 AstrBot 的「服务提供商」里配一个支持图像的模型");
        }
      }
      el("llmNotes").innerHTML = notes
        .map((text) => `<div class="banner" style="margin-bottom: var(--sp-2)">${escapeHtml(text)}</div>`)
        .join("");

      const button = el("btnReview");
      button.disabled = !item || state.reviewing;
      button.textContent = state.reviewing ? "审查中…" : "试跑模型审查";

      // 重新渲染时别把已经展开的「策略详情」合上
      const result = el("llmResult");
      const wasOpen = Boolean(result.querySelector("details.collapse[open]"));
      result.innerHTML = reviewBody(item);
      if (wasOpen) {
        const details = result.querySelector("details.collapse");
        if (details) details.open = true;
      }
    }

    /** 结果区：跳过（灰）/ 失败（红）/ 正常（结论 + 明细 + 策略详情）。 */
    function reviewBody(item) {
      if (!item) return '<div class="hint">先传一张图，这里会显示模型怎么判这张图。</div>';
      if (state.reviewError) {
        return `<div class="banner bad"><b>试跑没跑成</b> ${escapeHtml(state.reviewError)}</div>`;
      }
      const data = state.review;
      if (!data) {
        return state.reviewing
          ? '<div class="hint">模型正在看图，通常要 2~10 秒…</div>'
          : '<div class="hint">还没跑过。点上面的按钮，让模型把这张图看一遍。</div>';
      }

      if (data.skipped) {
        const reason = String(data.reason_if_skipped || data.error || "这次没有送审");
        const tail = data.failed
          ? `<div class="hint" style="margin-top: var(--sp-1)">真发出去时按当前失败策略处理：${escapeHtml(
              failActionText(data),
            )}</div>`
          : "";
        return `<div class="banner muted"><b>没有送审</b> ${escapeHtml(reason)}</div>${tail}`;
      }

      if (data.failed) {
        const error = String(data.error || data.reason || "审查没跑成");
        return `<div class="banner bad"><b>审查没跑成</b> ${escapeHtml(error)}</div>
          <div class="hint" style="margin-top: var(--sp-1)">真发出去时按当前失败策略处理：${escapeHtml(
            failActionText(data),
          )}</div>`;
      }

      const violation = Boolean(data.violation);
      const categories = Array.isArray(data.categories) ? data.categories : [];
      const categoryText = categories.length
        ? categories
            .map((key) => `<span class="badge${violation ? " bad" : ""}">${escapeHtml(categoryLabel(key))}</span>`)
            .join(" ")
        : '<span class="muted">没有命中任何事项</span>';
      const confidence = Number(data.confidence);
      const confidenceText = Number.isFinite(confidence) ? `${Math.round(confidence * 100)}%` : "—";
      const costMs = Number(data.cost_ms);
      const costText = Number.isFinite(costMs) ? `${Math.round(costMs)} ms` : "—";
      const action = String(data.action_label || actionLabel(data.action));
      const provider = String(data.provider || "—");
      const model = String(data.model || "");
      const reason = String(data.reason || "");

      return `<div class="kv"><span>结论</span><span>${
        violation ? '<span class="badge bad">违规</span>' : '<span class="badge ok">未违规</span>'
      }${data.cached ? ' <span class="badge">命中缓存</span>' : ""}</span></div>
        <div class="kv"><span>真发出去时</span><span>${escapeHtml(action)}</span></div>
        <div class="kv"><span>命中事项</span><span>${categoryText}</span></div>
        <div class="kv"><span>严重度</span><span>${escapeHtml(severityLabel(data.severity))}</span></div>
        <div class="kv"><span>置信度</span><span class="mono">${escapeHtml(confidenceText)}</span></div>
        <div class="kv"><span>耗时</span><span class="mono">${escapeHtml(costText)}</span></div>
        <div class="kv"><span>提供商 / 模型</span><span class="mono">${escapeHtml(
          model ? `${provider} · ${model}` : provider,
        )}</span></div>
        ${reason ? `<div class="hint" style="margin-top: var(--sp-1)">模型理由：${escapeHtml(reason)}</div>` : ""}
        ${policyHtml(data.policy)}`;
    }

    // ---- 渲染 ----

    function render() {
      renderList();
      paint();
      renderScore();
      renderDetections();
      renderCensorState();
      renderSummary();
      renderReview();
    }

    function renderList() {
      if (!state.items.size) {
        el("thumbs").innerHTML = '<li class="list-empty">还没有图片<br />拖一张进来，或按 Ctrl+V 粘贴</li>';
        el("thumbCount").textContent = "还没有图片";
        return;
      }
      el("thumbs").innerHTML = [...state.items.values()]
        .map((item) => {
          let chip = '<span class="chip">待检测</span>';
          if (item.failed) chip = '<span class="chip bad">失败</span>';
          else if (item.scoring) chip = '<span class="chip">检测中…</span>';
          else if (item.score && item.score.value != null) {
            chip = `<span class="chip ${toneOf(item.score.value)}">${Number(item.score.value).toFixed(1)}${
              item.stale ? "?" : ""
            }</span>`;
          }
          const active = item.id === state.currentId ? " active" : "";
          return `<li class="thumb${active}" data-id="${escapeHtml(item.id)}">
            <img src="${item.url}" alt="" />
            <div class="meta">
              <div class="name" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</div>
              <div class="sub">${Number(item.width) || "?"}×${Number(item.height) || "?"} · ${fmtBytes(item.bytes)}</div>
            </div>
            ${chip}
            <button class="del" type="button" title="从列表移除这张">×</button>
          </li>`;
        })
        .join("");

      const total = state.items.size;
      const scored = [...state.items.values()].filter((item) => item.score && !item.failed).length;
      el("thumbCount").textContent = `${total} 张 · 已检测 ${scored} 张`;
    }

    function renderSummary() {
      const scored = [...state.items.values()].filter((item) => item.score && !item.failed);
      if (!scored.length) {
        el("summaryBadge").textContent = "";
        return;
      }
      const values = scored.map((item) => Number(item.score.value) || 0);
      const avg = values.reduce((sum, value) => sum + value, 0) / values.length;
      el("summaryBadge").textContent = `已检测 ${scored.length} 张 · 平均指数 ${avg.toFixed(1)}`;
    }

    function paint() {
      const item = current();
      if (!item) {
        el("viewer").hidden = true;
        el("placeholder").hidden = false;
        el("resultHint").hidden = false;
        el("btnPeek").hidden = true;
        el("fileName").textContent = "未选择图片";
        el("fileDims").textContent = "";
        el("boxes").innerHTML = "";
        return;
      }

      el("viewer").hidden = false;
      el("placeholder").hidden = true;
      el("btnPeek").hidden = false;
      el("resultHint").hidden = !item.failed && item.score != null;
      el("fileName").textContent = item.name;
      el("fileDims").textContent = `${Number(item.width) || "?"}×${Number(item.height) || "?"} · ${fmtBytes(item.bytes)}`;

      const censored = item.censor && item.censor.changed ? item.censor.preview : null;
      const showCensored = !state.peeking && state.viewMode === "censor" && Boolean(censored);
      const src = showCensored ? censored : item.url;
      if (el("preview").getAttribute("src") !== src) el("preview").setAttribute("src", src);
      drawBoxes();
    }

    /** 检出框叠加层：原图像素坐标 → 相对宽高的百分比，跟着图片缩放走，不用像素硬算。 */
    function drawBoxes() {
      const container = el("boxes");
      container.innerHTML = "";
      const item = current();
      if (!item || !state.showBoxes || item.failed) return;
      if (!item.width || !item.height) return;
      const detections = (item.score && item.score.detections) || [];
      detections.forEach((det) => {
        const box = Array.isArray(det.box) ? det.box : null;
        if (!box || box.length !== 4) return;
        const [x1, y1, x2, y2] = box.map(Number);
        const node = document.createElement("div");
        node.className = "box";
        node.style.left = `${(x1 / item.width) * 100}%`;
        node.style.top = `${(y1 / item.height) * 100}%`;
        node.style.width = `${((x2 - x1) / item.width) * 100}%`;
        node.style.height = `${((y2 - y1) / item.height) * 100}%`;
        const label = document.createElement("span");
        label.textContent = `${det.label || "?"} ${Number(det.confidence || 0).toFixed(2)}`;
        node.appendChild(label);
        container.appendChild(node);
      });
    }

    function renderScore() {
      const item = current();
      const score = item && item.score && !item.failed ? item.score : null;
      const has = Boolean(score);
      el("failedCard").hidden = !(item && item.failed);
      if (item && item.failed) el("failedText").textContent = item.error || "检测没跑起来";
      el("scoreValue").innerHTML = has
        ? `${Number(score.value || 0).toFixed(1)}<small>/100</small>`
        : "—<small>/100</small>";
      el("scoreValue").style.color = has ? `var(--${toneOf(score.value) || "text"})` : "var(--text)";
      el("coverage").textContent = has && score.coverage != null ? `${(Number(score.coverage) * 100).toFixed(1)}%` : "—";
      el("detCount").textContent = has ? String((score.detections || []).length) : "—";
      el("costMs").textContent = has && score.cost_ms != null ? `${Number(score.cost_ms).toFixed(0)} ms` : "—";
      el("usedThreshold").textContent = has && score.threshold != null ? String(score.threshold) : "—";
    }

    function renderDetections() {
      const item = current();
      const detections = (item && item.score && !item.failed && item.score.detections) || [];
      el("detBody").innerHTML = detections.length
        ? detections
            .slice()
            .sort((a, b) => Number(b.confidence || 0) - Number(a.confidence || 0))
            .map((det) => {
              const [x1, y1, x2, y2] = (det.box || [0, 0, 0, 0]).map(Number);
              return `<tr><td>${escapeHtml(det.label || "?")}</td>
                <td class="mono">${Number(det.confidence || 0).toFixed(3)}</td>
                <td class="mono">${Math.round(x1)},${Math.round(y1)} · ${Math.round(x2 - x1)}×${Math.round(y2 - y1)}</td></tr>`;
            })
            .join("")
        : '<tr><td colspan="3" class="muted">—</td></tr>';

      const note = el("wouldCensorNote");
      const score = item && !item.failed ? item.score : null;
      if (!score) {
        note.textContent = "";
      } else if (score.would_censor) {
        note.textContent = `按插件配置的「整张阈值」，这批框会走整张打码。${score.note || ""}`;
      } else {
        note.textContent = score.note || "";
      }
    }

    function renderCensorState(errorText) {
      const item = current();
      const censored = item && item.censor;
      if (errorText) {
        el("censorState").textContent = "打码失败";
        el("censorCoverage").textContent = "—";
        el("censorHint").textContent = errorText;
        return;
      }
      if (!censored) {
        if (!item) {
          el("censorState").textContent = "—";
          el("censorCoverage").textContent = "—";
          el("censorHint").textContent = "";
        } else if (item.failed) {
          el("censorState").textContent = "检测失败，没有框";
          el("censorCoverage").textContent = "—";
          el("censorHint").textContent = "检测没跑起来时拿不到检出框；想单独看整张糊的效果，勾上「整张打码预览」。";
        } else {
          el("censorState").textContent = item.score ? "待打码" : "检测中…";
          el("censorCoverage").textContent = "—";
          el("censorHint").textContent = "";
        }
        return;
      }
      el("censorState").textContent = !censored.changed
        ? "未改动"
        : censored.full
          ? "整张打码"
          : `局部打码 ${Number(censored.count) || 0} 处`;
      el("censorCoverage").textContent =
        censored.coverage != null ? `${(Number(censored.coverage) * 100).toFixed(1)}%` : "—";
      if (!censored.changed) {
        el("censorHint").textContent = "这张图没有可糊的位置（没有框，或框都是 0 面积）。";
      } else if (censored.full) {
        el("censorHint").textContent =
          "检出并集超过了「整张阈值」，于是整张糊掉——把阈值调高可以只糊局部。";
      } else {
        el("censorHint").textContent = `${censored.note || "预览已换成打码结果"}；按住「按住看原图」可对比。`;
      }
    }

    boot();
  },
};
