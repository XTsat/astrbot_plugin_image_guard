// 状态页：运行时、审核接管、计数、模型与打码参数、暂存区占用，一眼看清「为什么没生效」。
// 接口：GET panel/status + GET panel/settings（拿各配置项的类型/选项/范围）；改动直接 POST panel/settings。
//
// 这一页的定位是「看到就能改」：显示出来的配置项本身就是控件，改完立刻保存并热应用，
// 不用绕到「设置」页再翻到对应分组。「设置」页仍然是全量表单（含这里没放的进阶项）。
// 切回本页时由 app.js 调 activate()：离开期间计数可能已经变了，回来先补一次。
let onActivate = null;

export default {
  id: "status",
  title: "运行状态",

  activate() {
    if (onActivate) onActivate();
  },

  mount(root, ctx) {
    const { el, api, toast, escapeHtml, fmtBytes, EP } = ctx;

    // schema：path → _conf_schema.json 摊平后的那一项（type/options/labels/slider/value）
    const state = { schema: new Map(), status: null, describe: null };
    // describe 里的 llm 段（开关 / 提供商 / 失败策略 / 事项），panel/status 里没有这一段
    let llm = null;
    let loading = false;
    // 自动刷新：页面切走或用户手动停掉就清掉定时器，别让面板在后台一直打接口
    let timer = 0;
    let auto = true;
    // 正在保存的配置项：同一个 key 不并发提交
    const saving = new Set();

    /** 模型审查失败策略的中文名（后端没给 labels 时的兜底）。 */
    const LLM_FAIL_ACTION_LABELS = {
      pass: "漏过（原图照发）",
      local: "按本地结论照发",
      blur: "整张糊",
      drop: "不发这张",
    };

    /** 违规事项动作的中文名（兜底）。 */
    const ACTION_LABELS = {
      block: "不发这张",
      blur: "整张糊",
      pass: "放行",
    };

    root.innerHTML = `
      <div class="page">
        <div class="page-head">
          <div>
            <h2>运行状态</h2>
            <p class="hint">这里显示的配置项可以直接改，改完立即生效，不用去「设置」页。每 5 秒自动刷新一次。</p>
          </div>
          <div class="row-actions">
            <span id="sUpdated" class="state"></span>
            <button id="sAuto" class="ghost" type="button">停止自动刷新</button>
            <button id="sRefresh" class="primary" type="button">立即刷新</button>
          </div>
        </div>

        <div class="banner" id="sOffBanner" hidden>
          <b>审核当前是关闭状态，面板仍可用于测试。</b>
          关闭时插件不接管任何发送：所有图片原样发出。
          <span class="spacer"></span>
          <button id="sEnableNow" type="button">直接打开审核</button>
        </div>

        <div class="stats" id="sStats"></div>

        <div class="card">
          <div class="card-head"><h2>检测运行时</h2></div>
          <div class="defs" id="sRuntime"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>审核接管</h2>
            <span class="muted-line">改完立即生效</span>
          </div>
          <div class="defs" id="sGuardControls"></div>
          <div class="defs" id="sGuard" style="margin-top: var(--sp-3)"></div>
          <div id="sClassesWrap" style="margin-top: var(--sp-3)"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>模型</h2>
            <span class="muted-line">换档位会重建检测器</span>
          </div>
          <div class="defs" id="sModelControls"></div>
          <div class="defs" id="sModel" style="margin-top: var(--sp-3)"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>模型审查</h2>
            <span class="muted-line">整张图交给能看图的模型判断</span>
          </div>
          <div class="defs" id="sLlmControls"></div>
          <div class="defs" id="sLlm" style="margin-top: var(--sp-3)"></div>
          <div class="hint" id="sLlmNote"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>违规事项与动作</h2>
            <span class="muted-line" id="sPolicyCount"></span>
          </div>
          <p class="legend">模型命中哪一类就按哪一列的动作处理；多类同时命中取最严的一档。下拉直接改，立即生效。</p>
          <div class="table-scroll">
            <table class="data-table" id="sPolicy"></table>
          </div>
          <div class="hint" id="sPolicyEmpty" hidden></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>打码参数</h2>
            <span class="muted-line">只糊检出的部位</span>
          </div>
          <div class="defs" id="sCensorControls"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>发送守卫</h2>
            <span class="muted-line">单条消息与单张图的上限</span>
          </div>
          <div class="defs" id="sSendGuardControls"></div>
          <div class="defs" id="sSendGuard" style="margin-top: var(--sp-3)"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>磁盘与暂存</h2></div>
          <div class="defs" id="sDisk"></div>
        </div>
      </div>`;

    const kv = (rows) =>
      rows
        .map(([key, value]) => `<div class="def"><span>${key}</span><div>${value}</div></div>`)
        .join("");

    const stat = (label, value, tone) =>
      `<div class="stat"><span>${label}</span><b class="${tone || ""}">${value}</b></div>`;

    // ---- schema 驱动的控件 ----

    const entryOf = (path) => state.schema.get(path) || null;

    /** 下拉：有 options 就用 schema 的 labels 配上，没有就退回给定标签。 */
    function selectControl(path, current, fallbackLabels) {
      const entry = entryOf(path);
      const options = (entry && Array.isArray(entry.options) ? entry.options : []).map(String);
      const labels = entry && Array.isArray(entry.labels) ? entry.labels : [];
      if (!options.length) return escapeHtml(String(current ?? ""));
      const body = options
        .map((value, index) => {
          const text = labels[index] || (fallbackLabels && fallbackLabels[value]) || value;
          const same = String(value) === String(current);
          return `<option value="${escapeHtml(value)}"${same ? " selected" : ""}>${escapeHtml(text)}</option>`;
        })
        .join("");
      return `<select data-path="${escapeHtml(path)}">${body}</select>`;
    }

    /** 数字：有 slider 就给「滑块 + 数字框」，与设置页同一套交互。 */
    function numberControl(path, current) {
      const entry = entryOf(path);
      const type = String((entry && entry.type) || "int");
      const slider = (entry && entry.slider) || null;
      const step = (slider && slider.step) || (type === "float" ? 0.01 : 1);
      const value = current === undefined || current === null ? "" : current;
      const min = slider && slider.min !== undefined ? ` min="${Number(slider.min)}"` : "";
      const max = slider && slider.max !== undefined ? ` max="${Number(slider.max)}"` : "";
      const number = `<input type="number" data-path="${escapeHtml(path)}" step="${step}"${min}${max} value="${escapeHtml(
        value,
      )}" />`;
      if (!slider || slider.min === undefined || slider.max === undefined) return number;
      return `<span class="inline-control">
        <input type="range" data-slider-for="${escapeHtml(path)}" min="${Number(slider.min)}" max="${Number(
        slider.max,
      )}" step="${step}" value="${escapeHtml(value)}" />
        ${number}
      </span>`;
    }

    /** 开关。 */
    function boolControl(path, current) {
      const on = Boolean(current);
      return `<label class="check-inline"><input type="checkbox" data-path="${escapeHtml(
        path,
      )}"${on ? " checked" : ""} /> <span>${on ? "已开启" : "已关闭"}</span></label>`;
    }

    /** 一行「标签 + 控件」。 */
    function controlRow(label, path, html) {
      return `<div class="def" data-row="${escapeHtml(path)}"><span>${escapeHtml(label)}</span><div>${html}</div></div>`;
    }

    /** 模型档位下拉：schema 里没有 options（档位是运行时才知道的），用 describe().options.presets。 */
    function presetControl(current) {
      const options = (state.describe && state.describe.options && state.describe.options.presets) || [];
      if (!options.length) return escapeHtml(String(current ?? "—"));
      const body = options
        .map((item) => {
          const value = String(item.value || "");
          const text = `${item.label || value}${item.installed ? "" : "（未安装）"}`;
          return `<option value="${escapeHtml(value)}"${value === String(current) ? " selected" : ""}>${escapeHtml(
            text,
          )}</option>`;
        })
        .join("");
      return `<select data-path="model.preset">${body}</select>`;
    }

    /** 渲染全部可编辑控件（只在 schema / describe 变化时重建，自动刷新不碰它们）。 */
    function renderControls() {
      const status = state.status || {};
      const guard = status.guard || {};
      const model = status.model || {};
      const censor = status.censor || {};
      const sendGuard = status.send_guard || {};
      const llmInfo = llm || {};
      const currentLlmEnable = llmInfo.enabled;

      el("sGuardControls").innerHTML = [
        controlRow("总开关", "switches.enable", boolControl("switches.enable", guard.enabled)),
        controlRow("审核失败时", "basic.fail_mode", selectControl("basic.fail_mode", guard.fail_mode)),
      ].join("");

      el("sModelControls").innerHTML = [
        controlRow("模型检测", "switches.model", boolControl("switches.model", Boolean(model.enabled))),
        controlRow("模型档位", "model.preset", presetControl(model.preset)),
        controlRow("检测阈值", "model.threshold", numberControl("model.threshold", model.threshold)),
        controlRow("输入尺寸", "model.imgsz", numberControl("model.imgsz", model.imgsz)),
      ].join("");

      el("sLlmControls").innerHTML = [
        controlRow("大模型检测", "switches.llm", boolControl("switches.llm", currentLlmEnable)),
        controlRow("用哪个提供商", "llm.provider_id", selectControl("llm.provider_id", llmInfo.provider_id)),
        controlRow("审查失败时", "llm.fail_action", selectControl("llm.fail_action", llmInfo.fail_action)),
      ].join("");

      el("sCensorControls").innerHTML = [
        controlRow("打码样式", "censor.style", selectControl("censor.style", censor.style)),
        controlRow("马赛克块大小", "censor.block", numberControl("censor.block", censor.block)),
        controlRow("打码框外扩", "censor.padding", numberControl("censor.padding", censor.padding)),
        controlRow("整张打码阈值", "censor.full_area", numberControl("censor.full_area", censor.full_area)),
      ].join("");

      el("sSendGuardControls").innerHTML = [
        controlRow("单张超时（秒）", "basic.timeout", numberControl("basic.timeout", sendGuard.timeout)),
        controlRow("单条最多审（张）", "basic.max_images", numberControl("basic.max_images", sendGuard.max_images)),
        controlRow("拦下后补提示", "basic.notice", boolControl("basic.notice", sendGuard.notice)),
      ].join("");

      renderPolicy(llmInfo);
      bindSliderLinks();
    }

    /** 滑块 ↔ 数字框联动：只改显示，提交值以数字框为准。 */
    function bindSliderLinks() {
      root.querySelectorAll("input[data-slider-for]").forEach((range) => {
        const path = range.dataset.sliderFor;
        const number = root.querySelector(`input[type="number"][data-path="${path}"]`);
        if (!number) return;
        range.addEventListener("input", () => {
          number.value = range.value;
        });
        number.addEventListener("change", () => {
          range.value = number.value;
        });
      });
    }

    /** 违规事项表：每行一个下拉，动作选项来自 schema 的 llm.policy.<key>。 */
    function renderPolicy(info) {
      const table = el("sPolicy");
      const empty = el("sPolicyEmpty");
      const categories = info && Array.isArray(info.categories) ? info.categories : [];
      el("sPolicyCount").textContent = categories.length ? `${categories.length} 项` : "";
      if (!categories.length) {
        table.innerHTML = "";
        empty.hidden = false;
        empty.textContent = "没有读到事项策略：后端没上报 llm.categories，或模型审查这一版还没接上。";
        return;
      }
      empty.hidden = true;
      table.innerHTML = `<thead><tr><th>事项</th><th>命中后的动作</th><th>配置项</th></tr></thead><tbody>${categories
        .map((item) => {
          const path = `llm.policy.${item.key}`;
          return `<tr data-row="${escapeHtml(path)}">
            <td>${escapeHtml(item.label || item.key || "")}</td>
            <td>${selectControl(path, item.action, ACTION_LABELS)}</td>
            <td class="mono muted">${escapeHtml(path)}</td>
          </tr>`;
        })
        .join("")}</tbody>`;
    }

    // ---- 保存 ----

    /** 控件事件 → 立即保存那一项；失败要把控件回滚成后端的真实值。 */
    function readControl(node) {
      if (node.type === "checkbox") return node.checked;
      return node.value;
    }

    function markRow(path, tone) {
      const row = root.querySelector(`[data-row="${path}"]`);
      if (!row) return;
      row.classList.toggle("saving", tone === "saving");
      row.classList.toggle("saved", tone === "ok");
      row.classList.toggle("failed", tone === "bad");
      if (tone === "saving") row.dataset.note = "保存中…";
      else if (tone === "ok") row.dataset.note = "已保存";
      else if (tone === "bad") row.dataset.note = "保存失败";
      else delete row.dataset.note;
    }

    async function saveValue(path, value) {
      if (saving.has(path)) return;
      saving.add(path);
      markRow(path, "saving");
      try {
        const data = await api.post(EP.settings, { values: { [path]: value } });
        applySchema(data);
        // 别的页可能也缓存了这份配置：让它们下次激活时重读
        ctx.shared.configRev = (ctx.shared.configRev || 0) + 1;
        markRow(path, "ok");
        toast("已保存并生效");
        // 只重刷这一行与只读区：整块重建会把用户刚点的下拉抢走焦点
        await reloadMeta();
        await refresh(false);
        syncControl(path);
      } catch (err) {
        // 失败：只把这一行标红并回滚它的值，不重建整块——重建会把用户正在操作的控件换掉
        await loadSchema().catch(() => {});
        syncControl(path);
        markRow(path, "bad");
        toast(`保存失败：${err && err.message ? err.message : err}`, true);
      } finally {
        saving.delete(path);
      }
    }

    /** 按最新的后端值把某一项控件同步回去（别的页改过、或后端做了收敛时）。 */
    function syncControl(path) {
      const node = root.querySelector(`[data-path="${path}"]`);
      if (!node) return;
      const entry = entryOf(path);
      const value = entry ? entry.value : undefined;
      if (node.type === "checkbox") {
        const on = Boolean(value);
        node.checked = on;
        const text = node.parentElement && node.parentElement.querySelector("span");
        if (text) text.textContent = on ? "已开启" : "已关闭";
        return;
      }
      if (value === undefined || value === null) return;
      if (String(node.value) !== String(value)) node.value = String(value);
      const range = root.querySelector(`input[data-slider-for="${path}"]`);
      if (range) range.value = String(value);
    }

    // 事件委托：change 统一处理（下拉、勾选、数字框失焦都走它）
    root.addEventListener("change", (event) => {
      const node = event.target.closest("[data-path]");
      if (!node) return;
      // 勾选框右边那句「已开启/已关闭」跟着勾选状态走，别等重绘
      if (node.type === "checkbox") {
        const text = node.parentElement && node.parentElement.querySelector("span");
        if (text) text.textContent = node.checked ? "已开启" : "已关闭";
      }
      saveValue(node.dataset.path, readControl(node));
    });
    // 数字框按回车直接提交，不必等失焦
    root.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const node = event.target.closest('input[type="number"][data-path]');
      if (!node) return;
      event.preventDefault();
      saveValue(node.dataset.path, node.value);
    });

    // ---- 数据 ----

    function applySchema(data) {
      state.schema = new Map(((data && data.schema) || []).map((item) => [item.path, item]));
    }

    async function loadSchema() {
      const data = await api.get(EP.settings);
      applySchema(data);
    }

    /** describe 的缓存要跟着配置走：改完 switches.llm 之后这里必须看到新值。 */
    async function reloadMeta() {
      ctx.shared.describe = null;
      try {
        state.describe = await ctx.describe();
      } catch {
        state.describe = null;
      }
      llm = state.describe && state.describe.llm && typeof state.describe.llm === "object" ? state.describe.llm : null;
    }

    // ---- 渲染（只刷只读部分） ----

    function failModeLabel(value) {
      const entry = entryOf("basic.fail_mode");
      const options = (entry && entry.options) || [];
      const labels = (entry && entry.labels) || [];
      const index = options.findIndex((item) => String(item) === String(value));
      return (index >= 0 && labels[index]) || value || "—";
    }

    function styleLabel(value) {
      const entry = entryOf("censor.style");
      const options = (entry && entry.options) || [];
      const labels = (entry && entry.labels) || [];
      const index = options.findIndex((item) => String(item) === String(value));
      return (index >= 0 && labels[index]) || value || "—";
    }

    /** 提供商：配了 provider_id 就显示它（能查到再补一个模型名），留空就是「当前会话默认」。 */
    function providerLabel(info) {
      const id = String((info && info.provider_id) || "");
      if (!id) return "当前会话默认";
      const list = info && Array.isArray(info.providers) ? info.providers : [];
      const hit = list.find((entry) => entry && entry.id === id);
      const model = hit && hit.model ? ` · ${hit.model}` : "";
      return `${id}${model}`;
    }

    function render(data) {
      state.status = data;
      const runtime = data.runtime || {};
      const guard = data.guard || {};
      const stats = guard.stats || {};
      const model = data.model || {};
      const censor = data.censor || {};
      const cache = data.cache || {};
      const sendGuard = data.send_guard || {};
      const enabled = Boolean(guard.enabled);
      const llmInfo = llm || {};
      const llmEnabled = Boolean(llmInfo.enabled);
      const reviewed = Number(stats.reviewed ?? 0) || 0;
      const blocked = Number(stats.blocked ?? 0) || 0;
      const llmCountReported = stats.reviewed !== undefined && stats.blocked !== undefined;

      el("sOffBanner").hidden = enabled;

      el("sStats").innerHTML = [
        stat("通过", String(stats.passed || 0), "ok"),
        stat("打码后发", String(stats.censored || 0)),
        stat("检测失败", String(stats.failed || 0), stats.failed ? "bad" : ""),
        stat("拦下未发", String(stats.dropped || 0), stats.dropped ? "bad" : ""),
        stat("已接管入口", String(guard.entries || 0)),
        stat("审核", enabled ? "开着" : "关闭", enabled ? "ok" : "bad"),
        stat("模型审查", llmEnabled ? "开着" : "关闭", llmEnabled ? "ok" : ""),
        stat("送审", String(reviewed)),
        stat("审查拦下", String(blocked), blocked ? "bad" : ""),
      ].join("");

      el("sRuntime").innerHTML = kv([
        [
          "就绪",
          runtime.ready
            ? `<span class="state ok">onnxruntime ${escapeHtml(runtime.onnxruntime || "")}</span>`
            : `<span class="state bad">未就绪</span> ${escapeHtml(runtime.error || "没有给原因")}`,
        ],
        ["onnxruntime 版本", `<span class="mono">${escapeHtml(runtime.onnxruntime || "—")}</span>`],
        [
          "说明",
          runtime.ready
            ? "本地推理可用，检出的部位会被就地糊掉"
            : "推理跑不起来时按「审核失败时」的策略处理，不会静默放行",
        ],
      ]);

      el("sGuard").innerHTML = kv([
        ["已接管发送入口", `<span class="mono">${Number(guard.entries) || 0}</span> 个`],
        [
          "Context.send_message",
          guard.context_hook ? '<span class="state ok">已接管</span>' : '<span class="state">未接管</span>',
        ],
        ["计数", `通过 ${Number(stats.passed) || 0} · 打码 ${Number(stats.censored) || 0} · 失败 ${
          Number(stats.failed) || 0
        } · 拦下 ${Number(stats.dropped) || 0}`],
        ["失败策略", escapeHtml(failModeLabel(guard.fail_mode))],
      ]);

      const classes = Array.isArray(guard.classes) ? guard.classes : [];
      el("sClassesWrap").innerHTML = classes.length
        ? `<details class="collapse">
             <summary>被接管的发送类（${classes.length} 个）</summary>
             <div class="collapse-body">${classes
               .map(
                 (item) =>
                   `<div class="muted-line mono">${escapeHtml(item.name || "")}${
                     item.on === false ? "（已跳过）" : ""
                   }</div>`,
               )
               .join("")}</div>
           </details>`
        : '<div class="hint">没有读到被接管的类名清单（实例还没初始化，或这个版本不上报）。</div>';

      el("sModel").innerHTML = kv([
        [
          "权重状态",
          model.installed === false
            ? '<span class="state warn">未安装</span>'
            : '<span class="state ok">已就位</span>',
        ],
        ["权重路径", `<span class="mono">${escapeHtml(model.path || "—")}</span>`],
      ]);

      el("sLlm").innerHTML = kv([
        ["提供商", escapeHtml(providerLabel(llmInfo))],
        ["计数", `送审 ${reviewed} 张 · 拦下 ${blocked} 张`],
        ["事项策略", Array.isArray(llmInfo.categories) ? `${llmInfo.categories.length} 项（见下表）` : "—"],
      ]);
      el("sLlmNote").textContent = llmCountReported
        ? ""
        : "后端这一版的 panel/status 还没上报模型审查计数（guard.stats.reviewed / blocked），上面的「送审 / 审查拦下」按 0 显示。";

      el("sSendGuard").innerHTML = kv([
        ["打码样式", escapeHtml(styleLabel(censor.style))],
        [
          "可选失败策略",
          (Array.isArray(sendGuard.fail_modes) ? sendGuard.fail_modes : [])
            .map((mode) => escapeHtml(failModeLabel(mode)))
            .join(" · ") || "—",
        ],
      ]);

      const disk = data.disk || {};
      el("sDisk").innerHTML = kv([
        [
          "剩余空间",
          disk.total
            ? `<span class="mono">${escapeHtml(fmtBytes(disk.free || 0))}</span> 可用 / 共 ${escapeHtml(
                fmtBytes(disk.total),
              )}`
            : "读不到",
        ],
        [
          "面板暂存",
          `${Number(cache.images) || 0} / ${Number(cache.max) || 0} 张 · ${escapeHtml(fmtBytes(cache.bytes || 0))}`,
        ],
        ["临时目录", `<span class="mono">${escapeHtml(cache.temp_dir || "—")}</span>`],
      ]);

      el("sUpdated").textContent = `更新于 ${new Date().toLocaleTimeString()}`;
      el("sUpdated").className = "state ok";
    }

    async function refresh(manual) {
      if (loading) return;
      loading = true;
      try {
        render(await api.get(EP.status));
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        el("sUpdated").textContent = `读状态失败：${message}`;
        el("sUpdated").className = "state bad";
        if (!root.querySelector("#sStats").children.length) {
          root.querySelector("#sRuntime").innerHTML =
            `<div class="hint warn">读不到状态：${escapeHtml(message)}。后端可能还没启动完成，稍后点「刷新」再试。</div>`;
        }
        if (manual) toast(`读状态失败：${message}`, true);
      } finally {
        loading = false;
      }
    }

    function stopAuto() {
      clearTimeout(timer);
      timer = 0;
    }

    function schedule() {
      stopAuto();
      if (!auto) return;
      timer = setTimeout(async () => {
        // 切到别的页时不要继续打接口：pane 被 hidden 就只留着定时器空转
        if (!root.hidden) await refresh(false);
        schedule();
      }, 5000);
    }

    // ---- 启动 ----

    async function boot() {
      await Promise.all([
        loadSchema().catch((err) => {
          toast(`读配置失败：${err && err.message ? err.message : err}`, true);
          state.schema = new Map();
        }),
        reloadMeta().catch(() => {
          llm = null;
        }),
        refresh(false),
      ]);
      if (!state.describe) state.describe = ctx.shared.describe;
      llm = state.describe && state.describe.llm && typeof state.describe.llm === "object" ? state.describe.llm : null;
      renderControls();
      if (state.status) render(state.status);
    }

    el("sRefresh").addEventListener("click", () => refresh(true));
    el("sEnableNow").addEventListener("click", () => {
      const box = root.querySelector('input[data-path="switches.enable"]');
      if (box && !box.checked) {
        box.checked = true;
        saveValue("switches.enable", true);
      }
    });
    el("sAuto").addEventListener("click", () => {
      auto = !auto;
      el("sAuto").textContent = auto ? "停止自动刷新" : "开启自动刷新";
      if (auto) {
        refresh(false).then(schedule);
      } else {
        stopAuto();
      }
    });

    // 切回本页：补拉一次，并把自动刷新的节奏接上（离开期间定时器还在跑，但不会打接口）
    onActivate = () => {
      refresh(false).then(schedule);
    };

    boot()
      .then(schedule)
      .catch((err) => {
        el("sUpdated").textContent = `初始化失败：${err && err.message ? err.message : err}`;
        el("sUpdated").className = "state bad";
      });
  },
};
