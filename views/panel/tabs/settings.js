// 设置页：把插件配置（_conf_schema.json）表单化，改完直接存回插件并热应用到运行中的审核。
// 接口：GET panel/settings · POST panel/settings { values: {"组.键": 值} }
export default {
  id: "settings",
  title: "设置",

  mount(root, ctx) {
    const { el, api, toast, escapeHtml, EP } = ctx;

    const state = { schema: [], byPath: new Map(), baseline: {}, saving: false, group: null };

    // 分组的中文名：后端只给父级 key，插件里就这么几组，认不出来的直接显示 key
    const GROUP_LABELS = {
      "": "基础",
      __switch: "开关",
      censor: "打码",
      model: "模型与检测",
      llm: "模型审查",
      "llm.policy": "违规事项与动作",
    };

    // 开关区：这三个开关从各自分组里抽出来，固定放在最前面一组
    const SWITCH_LABELS = {
      enable: "总开关",
      "model.enable": "模型检测",
      "llm.enable": "大模型检测",
    };
    const SWITCH_PATHS = Object.keys(SWITCH_LABELS);

    root.innerHTML = `
      <div class="page">
        <div class="page-head">
          <div>
            <h2>设置</h2>
            <p class="hint">保存会立即应用到运行中的审核，<b>不需要重载插件</b>。左边选一组，改完点右上角「保存」。</p>
            <p class="hint" id="cfgNote"></p>
          </div>
          <div class="row-actions">
            <span id="cfgState" class="state"></span>
            <button id="cfgReload" class="ghost" type="button">放弃改动并重读</button>
            <button id="cfgSave" class="primary" type="button">保存</button>
          </div>
        </div>
        <div class="settings-split">
          <nav class="side-nav" id="cfgNav"></nav>
          <div id="cfgGroups" class="stack"></div>
        </div>
      </div>`;

    const container = root.querySelector("#cfgGroups");
    const nav = root.querySelector("#cfgNav");

    /**
     * 分组：顶层 key 一张卡。后端把嵌套的 object 摊成 `父.子`（例如 `llm.policy`），
     * 这类子分组并进父卡、在卡里折成一个 <details>——llm 组 19 项平铺太长。
     */
    function splitGroups(schema) {
      const order = [];
      const map = new Map();
      for (const item of schema || []) {
        const key = item.group || "";
        const dot = key.lastIndexOf(".");
        const parent = dot > 0 ? key.slice(0, dot) : key;
        if (!map.has(parent)) {
          map.set(parent, { items: [], subs: [] });
          order.push(parent);
        }
        const bucket = map.get(parent);
        if (dot > 0) {
          let sub = bucket.subs.find((entry) => entry.key === key);
          if (!sub) {
            sub = { key, items: [] };
            bucket.subs.push(sub);
          }
          sub.items.push(item);
        } else {
          bucket.items.push(item);
        }
      }
      // 顶层项在前，其余按后端给的顺序
      order.sort((a, b) => (a === "" ? -1 : b === "" ? 1 : 0));
      const switches = [];
      const groups = [];
      for (const key of order) {
        const bucket = map.get(key);
        bucket.items = bucket.items.filter((item) => {
          if (!SWITCH_PATHS.includes(item.path)) return true;
          switches.push(item);
          return false;
        });
        const total =
          bucket.items.length + bucket.subs.reduce((sum, sub) => sum + sub.items.length, 0);
        if (total) groups.push({ key, items: bucket.items, subs: bucket.subs, total });
      }
      const orderedSwitches = SWITCH_PATHS.map((path) =>
        switches.find((item) => item.path === path),
      ).filter(Boolean);
      if (orderedSwitches.length) {
        groups.unshift({
          key: "__switch",
          items: orderedSwitches,
          subs: [],
          total: orderedSwitches.length,
        });
      }
      return groups;
    }

    const labelOf = (key) => GROUP_LABELS[key] ?? key;

    function placeholderOf(item) {
      // 空串默认值没有信息量，别渲染成「默认 」这种半截提示
      if (item.default === undefined || item.default === null || item.default === "") return "";
      return `默认 ${item.default}`;
    }

    function control(item) {
      const id = `f_${String(item.path).replace(/[^\\w]/g, "_")}`;
      const key = `data-key="${escapeHtml(item.path)}"`;
      const type = String(item.type || "string");

      if (type === "bool") {
        return `<label class="check-inline"><input type="checkbox" id="${id}" ${key}${
          item.value ? " checked" : ""
        } /> <span>${item.value ? "已开启" : "已关闭"}</span></label>`;
      }

      const options = Array.isArray(item.options) ? item.options : [];
      if (options.length) {
        const labels = Array.isArray(item.labels) ? item.labels : [];
        const body = options
          .map((value, index) => {
            const same = String(value) === String(item.value);
            return `<option value="${escapeHtml(value)}"${same ? " selected" : ""}>${escapeHtml(
              labels[index] || value,
            )}</option>`;
          })
          .join("");
        return `<select id="${id}" ${key}>${body}</select>`;
      }

      // 多行文本（例如模型审查的「追加的自定义约束」）：按字符串回填，不做任何解析
      if (type === "text") {
        const value = item.value === undefined || item.value === null ? "" : String(item.value);
        return `<textarea id="${id}" ${key} rows="3" placeholder="${escapeHtml(
          placeholderOf(item),
        )}">${escapeHtml(value)}</textarea>`;
      }

      if (type === "int" || type === "float") {
        const step = (item.slider && item.slider.step) || (type === "float" ? 0.01 : 1);
        const value = item.value === undefined || item.value === null ? "" : item.value;
        // 有 slider 就给「滑块 + 数字框」，滑块只负责调，数字框才是提交值
        if (item.slider && item.slider.min !== undefined && item.slider.max !== undefined) {
          const min = Number(item.slider.min);
          const max = Number(item.slider.max);
          return `<input type="range" data-slider="${id}" min="${min}" max="${max}" step="${step}" value="${escapeHtml(
            value,
          )}" title="${escapeHtml(placeholderOf(item))}" />
            <input type="number" id="${id}" ${key} min="${min}" max="${max}" step="${step}" value="${escapeHtml(
              value,
            )}" placeholder="${escapeHtml(placeholderOf(item))}" />`;
        }
        return `<input type="number" id="${id}" ${key} step="${step}" value="${escapeHtml(
          value,
        )}" placeholder="${escapeHtml(placeholderOf(item))}" />`;
      }

      return `<input type="text" id="${id}" ${key} value="${escapeHtml(
        item.value === undefined || item.value === null ? "" : item.value,
      )}" placeholder="${escapeHtml(placeholderOf(item))}" />`;
    }

    /** 一行表单：标签列 + 控件列 + 说明列（三列都落在栅格上）。 */
    function rowOf(item) {
      const label = SWITCH_LABELS[item.path] || item.description || item.path;
      return `<div class="form-row">
        <div class="label">
          <b>${escapeHtml(label)}</b>
          <span class="key">${escapeHtml(item.path)}</span>
        </div>
        <div class="control">${control(item)}</div>
        <div class="help">${item.hint ? escapeHtml(item.hint) : ""}</div>
      </div>`;
    }

    /** 左栏分组导航：每组一个按钮，右侧带条目数。切组只切显示，不动已填的值。 */
    function renderNav(groups) {
      nav.innerHTML = groups
        .map(
          (group) =>
            `<button type="button" data-group="${escapeHtml(group.key)}">
               <span>${escapeHtml(labelOf(group.key))}</span>
               <span class="count">${group.total} 项</span>
             </button>`,
        )
        .join("");
    }

    function selectGroup(key) {
      state.group = key;
      for (const button of nav.querySelectorAll("button")) {
        button.classList.toggle("on", button.dataset.group === key);
      }
      for (const card of container.querySelectorAll("[data-group]")) {
        card.hidden = card.dataset.group !== key;
      }
    }

    function render() {
      const groups = splitGroups(state.schema);
      state.byPath = new Map(state.schema.map((item) => [item.path, item]));

      if (!state.schema.length) {
        nav.innerHTML = "";
        container.innerHTML = '<div class="card"><div class="hint">没有读到配置项：后端可能还没开始上报 schema。</div></div>';
        return;
      }

      renderNav(groups);
      container.innerHTML = groups
        .map((group) => {
          const rows = group.items.map(rowOf).join("");
          // 子分组（llm.policy 这类）收进卡片里的 <details>，默认折叠
          const subs = group.subs
            .map(
              (sub) => `<details class="collapse" style="margin-top: var(--sp-3)">
                <summary>${escapeHtml(labelOf(sub.key))}（${sub.items.length} 项）</summary>
                <div class="collapse-body form-rows">${sub.items.map(rowOf).join("")}</div>
              </details>`,
            )
            .join("");
          return `<div class="card" data-group="${escapeHtml(group.key)}" hidden>
            <div class="card-head">
              <h2>${escapeHtml(labelOf(group.key))}</h2>
              <span class="muted-line">${group.total} 项</span>
            </div>
            <div class="form-rows">${rows}</div>
            ${subs}
          </div>`;
        })
        .join("");

      // 滑块与数字框双向联动：只改显示，不动提交值
      container.querySelectorAll("input[data-slider]").forEach((range) => {
        const number = container.querySelector(`#${range.dataset.slider}`);
        if (!number) return;
        range.addEventListener("input", () => {
          number.value = range.value;
          syncDirty();
        });
        number.addEventListener("input", () => {
          range.value = number.value;
          syncDirty();
        });
      });
      // 开关右侧的文字跟着勾选状态走
      container.querySelectorAll('input[type="checkbox"][data-key]').forEach((box) => {
        box.addEventListener("change", () => {
          const text = box.parentElement && box.parentElement.querySelector("span");
          if (text) text.textContent = box.checked ? "已开启" : "已关闭";
        });
      });

      // 保留当前分组；它不存在了（例如后端少了这一组）就退回第一组
      const wanted = groups.some((group) => group.key === state.group) ? state.group : groups[0].key;
      selectGroup(wanted);
    }

    /** 按 schema 里的类型把控件值还原成后端要的类型（后端还会自己校验一遍）。 */
    function collect() {
      const values = {};
      container.querySelectorAll("[data-key]").forEach((node) => {
        const path = node.dataset.key;
        const item = state.byPath.get(path) || {};
        const type = String(item.type || "string");
        if (type === "bool") {
          values[path] = Boolean(node.checked);
          return;
        }
        const raw = node.value;
        if (type === "int") {
          const number = Number(raw);
          values[path] = Number.isFinite(number) ? Math.trunc(number) : raw;
          return;
        }
        if (type === "float") {
          const number = Number(raw);
          values[path] = Number.isFinite(number) ? number : raw;
          return;
        }
        values[path] = raw;
      });
      return values;
    }

    /** 徽标只报「改了几项还没保存」：总项数看左栏的分组条目数就够了。 */
    function syncDirty() {
      const current = collect();
      let dirty = 0;
      for (const [path, value] of Object.entries(current)) {
        if (String(value) !== String(state.baseline[path] ?? "")) dirty += 1;
      }
      el("cfgState").textContent = dirty ? `${dirty} 项未保存` : "没有未保存的改动";
      el("cfgState").className = dirty ? "state warn" : "state";
    }

    function applySchema(data) {
      state.schema = Array.isArray(data.schema) ? data.schema : [];
      render();
      state.baseline = collect();
      syncDirty();
    }

    async function load() {
      try {
        const data = await api.get(EP.settings);
        applySchema(data);
        el("cfgNote").textContent = "";
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        container.innerHTML = `<div class="card"><div class="hint warn">读不到配置：${escapeHtml(
          message,
        )}</div></div>`;
        el("cfgNote").textContent = `读配置失败：${message}`;
        el("cfgState").textContent = "";
        toast(`读不到配置：${message}`, true);
      }
    }

    async function save() {
      if (state.saving) return;
      state.saving = true;
      el("cfgSave").disabled = true;
      el("cfgState").textContent = "保存中…";
      el("cfgState").className = "state";
      try {
        const data = await api.post(EP.settings, { values: collect() });
        const rejected = Array.isArray(data.rejected) ? data.rejected : [];
        toast(
          rejected.length
            ? `已保存，${rejected.length} 项没通过校验：${rejected.join("、")}`
            : "已保存，并已应用到运行中的审核",
        );
        applySchema(data);
        el("cfgState").textContent = "已保存";
        el("cfgState").className = "state ok";
        el("cfgNote").textContent = "保存后立即生效；如果某项提示需要重载，再重载插件。";
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        el("cfgState").textContent = "保存失败";
        el("cfgState").className = "state bad";
        // 后端 message 是给人看的中文原因，直接显示，别吞成「保存失败」
        el("cfgNote").textContent = `保存失败：${message}`;
        toast(`保存失败：${message}`, true);
      } finally {
        state.saving = false;
        el("cfgSave").disabled = false;
      }
    }

    nav.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-group]");
      if (button) selectGroup(button.dataset.group);
    });

    container.addEventListener("input", (event) => {
      if (event.target.matches("[data-key]")) syncDirty();
    });
    container.addEventListener("change", (event) => {
      if (event.target.matches("[data-key]")) syncDirty();
    });

    el("cfgSave").addEventListener("click", save);
    el("cfgReload").addEventListener("click", load);

    // 别的页存过配置就重读：本页开着时用户可能在状态页改过同一项。
    // 有未保存改动时不覆盖，免得把用户正在编辑的内容冲掉。
    let seenRev = ctx.shared.configRev || 0;
    this._syncIfStale = () => {
      const rev = ctx.shared.configRev || 0;
      if (rev === seenRev) return;
      seenRev = rev;
      if (hasDirty()) {
        el("cfgNote").textContent = "状态页刚改过配置；本页有未保存的改动，先点「重读」再看最新值。";
        return;
      }
      load();
    };

    function hasDirty() {
      const current = collect();
      return Object.entries(current).some(
        ([path, value]) => String(value) !== String(state.baseline[path] ?? ""),
      );
    }

    load();
  },

  /**
   * 切回本页时，如果别的页（状态页）在这期间存过配置，重读一遍——
   * 否则这里的表单会停在旧值上，用户会以为状态页的改动没生效。
   */
  activate() {
    if (typeof this._syncIfStale === "function") this._syncIfStale();
  },
};
