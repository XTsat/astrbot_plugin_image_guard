// 状态页：运行时、审核接管情况、计数、模型与打码参数、暂存区占用，一眼看清「为什么没生效」。
// 接口：GET panel/status（+ 复用 panel/describe 里的标签文案）
export default {
  id: "status",
  title: "运行状态",

  mount(root, ctx) {
    const { el, api, toast, escapeHtml, fmtBytes, EP, go } = ctx;

    // describe 只用来把 blur / mosaic 这些枚举翻成中文，拿不到也不影响本页
    let labels = { fail_mode: {}, style: {} };
    // 模型审查的开关 / 提供商 / 失败策略来自 describe().llm（panel/status 里没有这一段）
    let llm = null;
    let loading = false;

    /** 模型审查失败策略的中文名：后端只给 local / blur / drop 这三个枚举值。 */
    const LLM_FAIL_ACTION_LABELS = {
      local: "按本地结论照发",
      blur: "整张糊",
      drop: "不发这张",
    };

    root.innerHTML = `
      <div class="page">
        <div class="page-head">
          <div>
            <h2>运行状态</h2>
            <p class="hint">看当前接管了哪些发送入口、通过 / 打码 / 失败 / 拦下的计数，以及权重与打码参数是不是你以为的那套。</p>
          </div>
          <div class="row-actions">
            <span id="sUpdated" class="badge"></span>
            <button id="sRefresh" class="primary" type="button">刷新</button>
          </div>
        </div>

        <div class="banner" id="sOffBanner" hidden>
          <b>审核当前是关闭状态，面板仍可用于测试。</b>
          关闭时插件不接管任何发送：所有图片原样发出。要真正生效，去「设置」页把「出图审核」打开。
          <span class="spacer"></span>
          <button id="sGoSettings" type="button">去设置打开</button>
        </div>

        <div class="stats" id="sStats"></div>

        <div class="card">
          <div class="card-head"><h2>检测运行时</h2></div>
          <div class="defs" id="sRuntime"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>审核接管</h2></div>
          <div class="defs" id="sGuard"></div>
          <div id="sClassesWrap" style="margin-top: var(--sp-3)"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>模型</h2></div>
          <div class="defs" id="sModel"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>模型审查</h2></div>
          <div class="defs" id="sLlm"></div>
          <div class="hint" id="sLlmNote"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>打码参数</h2></div>
          <div class="defs" id="sCensor"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>发送守卫</h2></div>
          <div class="defs" id="sSendGuard"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2>暂存区</h2></div>
          <div class="defs" id="sCache"></div>
        </div>
      </div>`;

    const kv = (rows) =>
      rows
        .map(([key, value]) => `<div class="def"><span>${key}</span><div>${value}</div></div>`)
        .join("");

    const stat = (label, value, tone) =>
      `<div class="stat"><span>${label}</span><b class="${tone || ""}">${value}</b></div>`;

    function failModeLabel(value) {
      return labels.fail_mode[value] || value || "—";
    }

    function styleLabel(value) {
      return labels.style[value] || value || "—";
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
      // 模型审查计数：这一版的 panel/status 可能还没上报，缺字段按 0 显示（不显示 undefined）
      const reviewed = Number(stats.reviewed ?? 0) || 0;
      const blocked = Number(stats.blocked ?? 0) || 0;
      const llmCountReported = stats.reviewed !== undefined && stats.blocked !== undefined;
      const policyCount = Array.isArray(llmInfo.categories) ? llmInfo.categories.length : 0;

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
            ? `<span class="badge ok">onnxruntime ${escapeHtml(runtime.onnxruntime || "")}</span>`
            : `<span class="badge bad">未就绪</span> ${escapeHtml(runtime.error || "没有给原因")}`,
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
        [
          "出图审核",
          enabled ? '<span class="badge ok">已开启</span>' : '<span class="badge warn">已关闭</span>',
        ],
        ["失败策略", escapeHtml(failModeLabel(guard.fail_mode))],
        ["已接管发送入口", `<span class="mono">${Number(guard.entries) || 0}</span> 个`],
        [
          "Context.send_message",
          guard.context_hook
            ? '<span class="badge ok">已接管</span>'
            : '<span class="badge">未接管</span>',
        ],
        ["计数", `通过 ${Number(stats.passed) || 0} · 打码 ${Number(stats.censored) || 0} · 失败 ${
          Number(stats.failed) || 0
        } · 拦下 ${Number(stats.dropped) || 0}`],
      ]);

      // 被接管的类名清单可能几十条：默认折叠，展开再看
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
          "档位",
          `<span class="mono">${escapeHtml(model.preset || "—")}</span>${
            model.installed === false ? ' <span class="badge warn">未安装</span>' : ""
          }`,
        ],
        ["权重路径", `<span class="mono">${escapeHtml(model.path || "—")}</span>`],
        ["检测阈值", `<span class="mono">${escapeHtml(String(model.threshold ?? "—"))}</span>`],
        ["输入尺寸", `<span class="mono">${escapeHtml(String(model.imgsz ?? "—"))}</span>`],
      ]);

      el("sLlm").innerHTML = kv([
        [
          "模型审查",
          llmEnabled ? '<span class="badge ok">已开启</span>' : '<span class="badge warn">已关闭</span>',
        ],
        ["提供商", escapeHtml(providerLabel(llmInfo))],
        ["失败策略", escapeHtml(LLM_FAIL_ACTION_LABELS[llmInfo.fail_action] || llmInfo.fail_action || "—")],
        ["计数", `送审 ${reviewed} 张 · 拦下 ${blocked} 张`],
        ["事项策略", policyCount ? `${policyCount} 项，可在「设置」页逐项调整` : "—"],
      ]);
      el("sLlmNote").textContent = llmCountReported
        ? ""
        : "后端这一版的 panel/status 还没上报模型审查计数（guard.stats.reviewed / blocked），上面的「送审 / 审查拦下」按 0 显示。";

      el("sCensor").innerHTML = kv([
        ["样式", escapeHtml(styleLabel(censor.style))],
        ["马赛克块大小", `<span class="mono">${escapeHtml(String(censor.block ?? "—"))}</span>`],
        ["外扩像素", `<span class="mono">${escapeHtml(String(censor.padding ?? "—"))}</span>`],
        ["整张打码阈值", `<span class="mono">${escapeHtml(String(censor.full_area ?? "—"))}</span>`],
      ]);

      const modes = Array.isArray(sendGuard.fail_modes) ? sendGuard.fail_modes : [];
      el("sSendGuard").innerHTML = kv([
        ["单张超时", `<span class="mono">${escapeHtml(String(sendGuard.timeout ?? "—"))}</span> 秒`],
        ["单条最多审", `<span class="mono">${escapeHtml(String(sendGuard.max_images ?? "—"))}</span> 张`],
        ["拦下后补提示", sendGuard.notice ? "开" : "关"],
        ["可选失败策略", modes.length ? modes.map((mode) => escapeHtml(failModeLabel(mode))).join(" · ") : "—"],
      ]);

      el("sCache").innerHTML = kv([
        ["暂存图片", `<span class="mono">${Number(cache.images) || 0}</span> 张`],
        ["占用空间", `<span class="mono">${escapeHtml(fmtBytes(cache.bytes || 0))}</span>`],
        ["临时目录", `<span class="mono">${escapeHtml(cache.temp_dir || "—")}</span>`],
      ]);

      el("sUpdated").textContent = `更新于 ${new Date().toLocaleTimeString()}`;
      el("sUpdated").className = "badge ok";
    }

    async function refresh(manual) {
      if (loading) return;
      loading = true;
      try {
        render(await api.get(EP.status));
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        el("sUpdated").textContent = `读状态失败：${message}`;
        el("sUpdated").className = "badge bad";
        if (!root.querySelector("#sStats").children.length) {
          root.querySelector("#sRuntime").innerHTML =
            `<div class="hint warn">读不到状态：${escapeHtml(message)}。后端可能还没启动完成，稍后点「刷新」再试。</div>`;
        }
        if (manual) toast(`读状态失败：${message}`, true);
      } finally {
        loading = false;
      }
    }

    // 失败策略 / 打码样式的中文标签从 describe 拿；拿不到就退回显示枚举值本身
    ctx.describe()
      .then((describe) => {
        const options = (describe && describe.options) || {};
        labels = {
          fail_mode: Object.fromEntries(
            (options.fail_modes || []).map((item) => [item.value, item.label || item.value]),
          ),
          style: Object.fromEntries(
            (options.styles || []).map((item) => [item.value, item.label || item.value]),
          ),
        };
        llm = describe && describe.llm && typeof describe.llm === "object" ? describe.llm : null;
        return refresh(false);
      })
      .catch(() => refresh(false));

    el("sRefresh").addEventListener("click", () => refresh(true));
    el("sGoSettings").addEventListener("click", () => go("settings"));
  },
};
