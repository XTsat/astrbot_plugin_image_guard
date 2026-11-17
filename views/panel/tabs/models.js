// 权重页：列出全部检测档位（体积 / 家族 / 许可 / 上游 / 装没装 / 是不是当前档位），在这里下载、删除与手动上传。
// 接口：GET panel/models · POST panel/models/download · GET panel/models/status · POST panel/models/upload
//       POST panel/models/install · POST panel/models/delete
export default {
  id: "models",
  title: "检测权重",

  mount(root, ctx) {
    const { el, api, toast, escapeHtml, fmtBytes, copyText, EP } = ctx;

    // 沙箱里没有 allow-modals（confirm 会静默返回 false），删除用「再点一次确认」
    let pendingDelete = "";

    const state = {
      models: [],
      modelsDir: "",
      currentPreset: "",
      download: { active: false, preset: "", ratio: 0, message: "" },
      upload: null, // 已上传暂存的 { upload_id, filename, bytes }
      poll: 0,
    };

    root.innerHTML = `
      <div class="page">
        <div class="page-head">
          <div>
            <h2>检测权重</h2>
            <p class="hint">权重不随插件分发，按需落到插件数据目录的 <code class="mono">models/</code> 里。下载或上传到本地之后，要重载一次插件才会加载新权重；面板里的「打码测试」也会跟着用上新档位。</p>
          </div>
          <div class="row-actions">
            <span id="mRuntime" class="badge">—</span>
            <button id="mRefresh" class="ghost" type="button">刷新</button>
          </div>
        </div>

        <div class="stack">
          <div class="card">
            <div class="card-head"><h2>权重目录</h2></div>
            <div class="copy-row">
              <span class="mono" id="mDir">—</span>
              <button id="mCopyDir" type="button" class="ghost">复制</button>
            </div>
            <p class="hint" id="mDirNote">下载 / 上传后需要重载插件才会加载新权重。</p>
          </div>

          <div class="card" id="mDownloadCard" hidden>
            <div class="card-head"><h2>正在下载</h2><span class="muted-line" id="mDownloadPercent">0%</span></div>
            <div class="kv"><span id="mDownloadName">—</span></div>
            <div class="progress"><i id="mDownloadBar"></i></div>
            <p class="hint" id="mDownloadHint"></p>
          </div>

          <div class="card">
            <div class="card-head"><h2>手动上传权重</h2></div>
            <p class="legend">连不上上游、或手里已有自己导出的 ONNX 时走这里。先选文件（会先上传到暂存），再选要装成哪个档位——档位决定类别顺序，装错档位会把部位打错码。</p>
            <div class="bar">
              <input type="file" id="mUploadFile" accept=".onnx" hidden />
              <button id="mUploadPick" type="button">选择 .onnx 文件</button>
              <div class="field">
                <label for="mUploadPreset">安装为</label>
                <select id="mUploadPreset"></select>
              </div>
              <button id="mUploadGo" class="primary" type="button" disabled>装到该档位</button>
              <span id="mUploadState" class="hint-inline"></span>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>全部档位</h2>
            <span class="muted-line" id="mCount"></span>
          </div>
          <div id="mSections" class="stack"></div>
        </div>
      </div>`;

    const listRoot = root.querySelector("#mSections");

    // 家族顺序 = 泛化程度：越靠前越适合「不知道群里会发什么图」的通用场景
    const FAMILIES = [
      {
        key: "erax",
        title: "写实（推荐）",
        intro:
          "真人照片向，带 anus / make_love 这类场景类别，真人图与二次元图都能用——不知道群里会发什么图时选这一族。二次元图上召回比下面的二次元档略低。",
        badge: "通用首选",
      },
      {
        key: "anime",
        title: "二次元检测",
        intro:
          "纯二次元 / 同人图训练，二次元图召回最高、体积最小、速度最快；短板是没有 make_love 这类场景类别，真人图召回低。群里只发二次元图时选它。",
        badge: "纯二次元图",
      },
      {
        key: "anime_seg",
        title: "二次元分割",
        intro:
          "按部位分割，框最贴边（局部打码时周围画面保得住），带 anus / vagina 类别；female face / male face 不会被打码。原生 640 / 1280 输入，medium 更准但慢。",
        badge: "框最贴边",
      },
    ];

    // ---- 渲染 ----

    function renderRuntime(describe) {
      const runtime = (describe && describe.runtime) || {};
      const badge = el("mRuntime");
      if (runtime.ready) {
        badge.textContent = `onnxruntime ${runtime.onnxruntime || "就绪"}`;
        badge.className = "badge ok";
      } else {
        badge.textContent = runtime.error || "onnxruntime 未就绪";
        badge.className = "badge warn";
      }
    }

    function renderDir() {
      el("mDir").textContent = state.modelsDir || "（后端没给 models_dir）";
      el("mDirNote").textContent = state.currentPreset
        ? `下载 / 上传后需要重载插件才会加载新权重；当前默认档位是 ${state.currentPreset}。`
        : "下载 / 上传后需要重载插件才会加载新权重。";
    }

    /** 一行一个档位：名称、文件名、体积、家族、许可、上游地址、装没装、是不是当前档位。 */
    function rowFor(item) {
      const installed = Boolean(item.installed);
      const size = installed ? fmtBytes(item.bytes) : `约 ${fmtBytes(item.approx_bytes)}`;
      const status = installed
        ? `<span class="badge ok">已安装</span>${item.current ? '<span class="badge">当前档位</span>' : ""}`
        : '<span class="badge warn">未安装</span>';
      const actions = installed
        ? `<button class="danger-solid" type="button" data-act="delete" data-preset="${escapeHtml(item.preset)}">${
            pendingDelete === item.preset ? "确认删除" : "删除"
          }</button>`
        : `<button class="primary" type="button" data-act="download" data-preset="${escapeHtml(
            item.preset,
          )}"${state.download.active ? " disabled" : ""}>下载</button>`;
      const upstream = item.upstream
        ? `<div class="copy-row"><span class="url">${escapeHtml(item.upstream)}</span>
             <button type="button" class="ghost" data-act="copy" data-url="${escapeHtml(item.upstream)}">复制</button></div>`
        : '<span class="muted">未标注</span>';
      return `<div class="model-item">
        <div class="model-main">
          <div class="model-title">
            <b>${escapeHtml(item.label || item.preset)}</b>
            ${status}
            <span class="badge mono">${escapeHtml(size)}</span>
          </div>
          <div class="muted-line mono">${escapeHtml(item.filename || "")}</div>
          ${item.note ? `<div class="muted-line">${escapeHtml(item.note)}</div>` : ""}
          <div class="defs">
            <div class="def"><span>档位</span><div class="mono">${escapeHtml(item.preset)}</div></div>
            <div class="def"><span>家族</span><div>${escapeHtml(item.family || "—")}${
              item.task ? ` · ${escapeHtml(item.task === "segment" ? "分割" : "检测")}` : ""
            }</div></div>
            <div class="def"><span>许可</span><div>${escapeHtml(item.license || "未标注")}</div></div>
            <div class="def"><span>上游</span><div>${upstream}</div></div>
          </div>
        </div>
        <div class="model-side"><div class="row-actions">${actions}</div></div>
      </div>`;
    }

    function renderList() {
      if (!state.models.length) {
        listRoot.innerHTML = '<div class="hint">没有读到档位清单：后端可能还没装权重清单，或接口报错了。</div>';
        el("mCount").textContent = "";
        return;
      }
      const known = new Set(FAMILIES.map((family) => family.key));
      const sections = FAMILIES.map((family) => {
        const items = state.models.filter((item) => (item.family || "") === family.key);
        if (!items.length) return "";
        const installedCount = items.filter((item) => item.installed).length;
        return `<div class="model-section">
          <div class="card-head">
            <h2>${escapeHtml(family.title)}</h2>
            <span class="badge ok">${escapeHtml(family.badge)}</span>
            <span class="muted-line">${installedCount}/${items.length} 已安装</span>
          </div>
          <p class="legend">${escapeHtml(family.intro)}</p>
          <div class="model-list">${items.map(rowFor).join("")}</div>
        </div>`;
      });
      // 兜底：后端来了个前端还不认识的家族，也照原样列出来，别静默吞掉
      const unknown = state.models.filter((item) => !known.has(item.family || ""));
      if (unknown.length) {
        sections.push(`<div class="model-section">
          <div class="card-head"><h2>其它</h2><span class="muted-line">${unknown.length} 个档位</span></div>
          <div class="model-list">${unknown.map(rowFor).join("")}</div>
        </div>`);
      }
      listRoot.innerHTML = sections.join("");
      const installed = state.models.filter((item) => item.installed).length;
      el("mCount").textContent = `${state.models.length} 个档位 · 已安装 ${installed} 个`;
    }

    function renderDownloadCard() {
      const card = el("mDownloadCard");
      const active = Boolean(state.download.active);
      card.hidden = !active && !state.download.message;
      if (card.hidden) return;
      const item = state.models.find((entry) => entry.preset === state.download.preset);
      el("mDownloadName").textContent = item
        ? `${item.label || item.preset} · ${item.filename || ""}`
        : state.download.preset || "—";
      const percent = Math.round(Math.max(0, Math.min(1, Number(state.download.ratio) || 0)) * 100);
      el("mDownloadPercent").textContent = `${percent}%`;
      el("mDownloadBar").style.width = `${percent}%`;
      el("mDownloadHint").textContent =
        state.download.message ||
        (active ? "权重几十 MB，慢的话几分钟；离开这一页也会继续下。" : "");
    }

    function renderUploadPresets() {
      const select = el("mUploadPreset");
      const previous = select.value;
      select.innerHTML = state.models
        .map(
          (item) =>
            `<option value="${escapeHtml(item.preset)}">${escapeHtml(item.label || item.preset)}${
              item.installed ? "（已安装，会被覆盖）" : ""
            }</option>`,
        )
        .join("");
      if (!state.models.length) select.innerHTML = '<option value="">没有档位可选</option>';
      if (previous && state.models.some((item) => item.preset === previous)) select.value = previous;
      else if (state.currentPreset && state.models.some((item) => item.preset === state.currentPreset)) {
        select.value = state.currentPreset;
      }
    }

    function renderAll() {
      renderDir();
      renderList();
      renderDownloadCard();
      renderUploadPresets();
    }

    // ---- 数据 ----

    async function load() {
      const data = await api.get(EP.models);
      state.models = data.models || [];
      state.modelsDir = data.models_dir || "";
      const download = data.download || {};
      state.download = {
        active: Boolean(download.active),
        preset: download.preset || "",
        ratio: Number(download.ratio) || 0,
        message: download.message || "",
      };
      const current = state.models.find((item) => item.current);
      state.currentPreset = current ? current.preset : "";
      pendingDelete = "";
      renderAll();
      if (state.download.active) schedulePoll();
    }

    function stopPoll() {
      clearTimeout(state.poll);
      state.poll = 0;
    }

    function schedulePoll() {
      stopPoll();
      // 契约要求每 1s 拉一次进度；下完就停，别让页面一直空转
      state.poll = setTimeout(poll, 1000);
    }

    async function poll() {
      try {
        const status = await api.get(EP.modelsStatus);
        state.download = {
          active: Boolean(status.active),
          preset: status.preset || "",
          ratio: Number(status.ratio) || 0,
          message: status.message || "",
        };
        // 状态接口顺带回档位是否已装 / 是不是当前档位：进度条和按钮状态一起刷
        if (Array.isArray(status.models) && status.models.length) {
          const byPreset = new Map(status.models.map((item) => [item.preset, item]));
          state.models = state.models.map((item) => {
            const patch = byPreset.get(item.preset);
            if (!patch) return item;
            return {
              ...item,
              installed: patch.installed !== undefined ? patch.installed : item.installed,
              bytes: patch.bytes !== undefined ? patch.bytes : item.bytes,
              current: patch.current !== undefined ? patch.current : item.current,
            };
          });
        }
        renderAll();
        if (state.download.active) {
          schedulePoll();
          return;
        }
        // 下载结束：停止轮询，重拉一次完整清单（体积、已装状态都会变）
        if (state.download.message) toast(state.download.message, /失败|错误|不/.test(state.download.message));
        await load();
      } catch (err) {
        el("mDownloadHint").textContent = `读进度失败：${err && err.message ? err.message : err}`;
        schedulePoll();
      }
    }

    async function startDownload(preset) {
      try {
        const data = await api.post(EP.modelsDownload, { preset });
        state.download = {
          active: data.started !== false,
          preset: data.preset || preset,
          ratio: 0,
          message: data.message || "",
        };
        renderAll();
        if (state.download.active) {
          schedulePoll();
          toast(data.message || "开始下载");
        } else {
          toast(data.message || "没有开始下载", true);
        }
      } catch (err) {
        toast(`下载失败：${err && err.message ? err.message : err}`, true);
      }
    }

    async function removeModel(preset) {
      if (pendingDelete !== preset) {
        pendingDelete = preset;
        renderList();
        toast("再点一次「确认删除」就删掉这份权重");
        return;
      }
      pendingDelete = "";
      try {
        const data = await api.post(EP.modelsDelete, { preset });
        toast(data.removed ? "已删除权重文件" : "这个档位本来就没装权重");
        await load();
      } catch (err) {
        toast(`删除失败：${err && err.message ? err.message : err}`, true);
      }
    }

    // ---- 事件 ----

    listRoot.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-act]");
      if (!button) return;
      const act = button.dataset.act;
      if (act === "download") startDownload(button.dataset.preset);
      else if (act === "delete") removeModel(button.dataset.preset);
      else if (act === "copy") copyText(button.dataset.url || "");
    });

    el("mCopyDir").addEventListener("click", () => copyText(state.modelsDir || ""));

    el("mRefresh").addEventListener("click", () => {
      stopPoll();
      load().catch((err) => toast(`刷新失败：${err && err.message ? err.message : err}`, true));
    });

    el("mUploadPick").addEventListener("click", () => el("mUploadFile").click());
    el("mUploadFile").addEventListener("change", async (event) => {
      const file = (event.target.files || [])[0] || null;
      event.target.value = "";
      if (!file) return;
      if (!/\.onnx$/i.test(file.name || "")) {
        toast("只接受 .onnx 文件", true);
        return;
      }
      const limits = (ctx.shared.describe && ctx.shared.describe.limits) || {};
      const maxBytes = Number(limits.model_upload_max_bytes) || 0;
      if (maxBytes && file.size > maxBytes) {
        toast(`文件 ${fmtBytes(file.size)} 超过上限 ${fmtBytes(maxBytes)}`, true);
        return;
      }
      // 先上传到暂存，拿到 upload_id 再选档位安装：档位选错还能重装，不用重传一遍
      el("mUploadState").className = "hint-inline";
      el("mUploadState").textContent = `上传中… ${file.name}`;
      try {
        const staged = await api.upload(EP.modelsUpload, file);
        state.upload = staged;
        el("mUploadState").textContent = `${staged.filename || file.name} · ${fmtBytes(staged.bytes || file.size)} 已暂存`;
        el("mUploadGo").disabled = false;
      } catch (err) {
        state.upload = null;
        el("mUploadGo").disabled = true;
        el("mUploadState").className = "hint-inline warn";
        el("mUploadState").textContent = `上传失败：${err && err.message ? err.message : err}`;
        toast(`上传失败：${err && err.message ? err.message : err}`, true);
      }
    });

    el("mUploadGo").addEventListener("click", async () => {
      if (!state.upload) {
        toast("先选一个 .onnx 文件", true);
        return;
      }
      const preset = el("mUploadPreset").value;
      if (!preset) {
        toast("先选要装成哪个档位", true);
        return;
      }
      el("mUploadGo").disabled = true;
      el("mUploadState").className = "hint-inline";
      el("mUploadState").textContent = "安装中…";
      try {
        const done = await api.post(EP.modelsInstall, { upload_id: state.upload.upload_id, preset });
        state.upload = null;
        el("mUploadState").textContent = `已装到 ${done.preset || preset}（${fmtBytes(done.bytes || 0)}），重载插件后生效`;
        toast("已安装权重：重载插件后生效");
        await load();
      } catch (err) {
        el("mUploadState").className = "hint-inline warn";
        el("mUploadState").textContent = `安装失败：${err && err.message ? err.message : err}`;
        toast(`安装失败：${err && err.message ? err.message : err}`, true);
        el("mUploadGo").disabled = false;
      }
    });

    ctx.describe()
      .then(renderRuntime)
      .catch(() => {
        /* 顶栏已经报过错了，这里不重复打扰 */
      });
    load().catch((err) => {
      listRoot.innerHTML = `<div class="hint warn">读不到档位清单：${escapeHtml(
        err && err.message ? err.message : String(err),
      )}</div>`;
    });
  },
};
