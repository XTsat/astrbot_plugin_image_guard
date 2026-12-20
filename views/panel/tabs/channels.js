// 发送渠道页：插件接管了哪些出图入口、每个入口现在是否真的生效、对应平台是否支持。
// 接口：GET panel/channels。数据来自运行时真实的包装状态（哪些类真的包上了、平台实例是否加载），
// 不是写死的清单：适配器没加载 / 总开关关掉 / 平台不支持，都按实际显示。
let onActivate = null;

// 状态 → 徽标配色；后端给 state，颜色只在前端按语义映射
const STATE_TONE = { on: "ok", partial: "warn", off: "", unsupported: "bad", na: "" };
const COUNTED_CHANNELS = new Set(["event_send", "context_send_message", "platform_send_by_session"]);

export default {
  id: "channels",
  title: "发送渠道",

  activate() {
    if (onActivate) onActivate();
  },

  mount(root, ctx) {
    const { el, api, toast, escapeHtml, EP } = ctx;
    let loading = false;
    let timer = 0;
    let auto = true;

    root.innerHTML = `
      <div class="page">
        <div class="page-head">
          <div>
            <h2>发送渠道</h2>
            <p class="hint">
              插件接管了哪些出图入口、每个入口现在是否真的生效。状态取自运行时实际的包装结果与已加载的平台，
              「不支持」的渠道按实际显示，不会假装已接管。每 5 秒自动刷新一次。
            </p>
          </div>
          <div class="row-actions">
            <span id="chUpdated" class="state"></span>
            <button id="chAuto" class="ghost" type="button">停止自动刷新</button>
            <button id="chRefresh" class="primary" type="button">立即刷新</button>
          </div>
        </div>

        <div class="stats" id="chStats"></div>
        <div class="stack" id="chList"></div>
      </div>`;

    const stat = (label, value, tone) =>
      `<div class="stat"><span>${escapeHtml(label)}</span><b class="${tone || ""}">${escapeHtml(value)}</b></div>`;

    const stateText = (state, text) =>
      `<span class="state ${STATE_TONE[state] || ""}">${escapeHtml(text || state || "")}</span>`;

    const when = (seconds) => {
      const value = Number(seconds) || 0;
      if (!value) return "—";
      return new Date(value * 1000).toLocaleTimeString();
    };

    function countersText(counters) {
      const c = counters || {};
      if (!Number(c.calls)) return "本进程还没有图片经这个渠道（刚启用，或还没流量）";
      return `本进程已审 ${Number(c.calls) || 0} 条消息：放行 ${Number(c.passed) || 0} · 打码 ${
        Number(c.censored) || 0
      } · 失败 ${Number(c.failed) || 0} · 拦下 ${Number(c.dropped) || 0} · 最近 ${when(c.last_at)}`;
    }

    function itemsTable(items) {
      const list = Array.isArray(items) ? items : [];
      if (!list.length) return "";
      return `<details class="collapse" style="margin-top: var(--sp-3)">
        <summary>涉及的类（${list.length} 个）</summary>
        <div class="collapse-body">
          <table class="data-table">
            <thead><tr><th>类 / 方法</th><th>状态</th><th>说明</th></tr></thead>
            <tbody>${list
              .map(
                (item) => `<tr>
                  <td class="mono">${escapeHtml(item.name || "")}</td>
                  <td>${stateText(item.state, item.state_text)}</td>
                  <td class="muted">${escapeHtml(item.note || "")}</td>
                </tr>`,
              )
              .join("")}</tbody>
          </table>
        </div>
      </details>`;
    }

    function platformsTable(platforms) {
      const list = Array.isArray(platforms) ? platforms : [];
      if (!list.length) return "";
      return `<div class="table-scroll" style="margin-top: var(--sp-3)">
        <table class="data-table">
          <thead><tr><th>当前加载的平台</th><th>适配器</th><th>send_by_session</th><th>说明</th></tr></thead>
          <tbody>${list
            .map(
              (item) => `<tr>
                <td>${escapeHtml(item.id || "—")} <span class="muted mono">${escapeHtml(item.name || "")}</span></td>
                <td class="mono">${escapeHtml(item.class || "")}</td>
                <td>${item.wrapped ? stateText("on", "已接管") : stateText("off", "未接管")}</td>
                <td class="muted">${escapeHtml(item.support_text || "")}</td>
              </tr>`,
            )
            .join("")}</tbody>
        </table>
      </div>`;
    }

    function channelCard(channel) {
      const key = String(channel.key || "");
      const rows = [
        `<div class="def"><span>覆盖范围</span><div>${escapeHtml(channel.scope || "")}</div></div>`,
        `<div class="def"><span>检查结果</span><div>${escapeHtml(channel.detail || "")}</div></div>`,
      ];
      if (COUNTED_CHANNELS.has(key)) {
        rows.push(
          `<div class="def"><span>实际调用</span><div>${escapeHtml(countersText(channel.counters))}</div></div>`,
        );
      }
      if (channel.note) {
        rows.push(`<div class="def"><span>说明</span><div>${escapeHtml(channel.note)}</div></div>`);
      }
      return `<div class="card">
        <div class="card-head">
          <h2>${escapeHtml(channel.name || key)} <span class="mono muted">${escapeHtml(channel.entry || "")}</span></h2>
          <span class="row-actions">${stateText(channel.state, channel.state_text)}</span>
        </div>
        <div class="defs">${rows.join("")}</div>
        ${itemsTable(channel.items)}
        ${platformsTable(channel.platforms)}
      </div>`;
    }

    function render(data) {
      const summary = data.summary || {};
      const channels = Array.isArray(data.channels) ? data.channels : [];
      el("chStats").innerHTML = [
        stat("已接管", String(summary.on || 0), "ok"),
        stat("部分接管", String(summary.partial || 0), ""),
        stat("未接管", String(summary.off || 0), ""),
        stat("不支持", String(summary.unsupported || 0), "bad"),
        stat("审核开关", data.enabled ? "开着" : "关闭", data.enabled ? "ok" : "bad"),
      ].join("");
      el("chList").innerHTML = channels.length
        ? channels.map(channelCard).join("")
        : '<div class="card"><h2>没有读到渠道清单</h2><div class="hint">后端这一版还没上报 panel/channels，稍后刷新再试。</div></div>';
      el("chUpdated").textContent = `更新于 ${new Date().toLocaleTimeString()}`;
      el("chUpdated").className = "state ok";
    }

    async function refresh(manual) {
      if (loading) return;
      loading = true;
      try {
        render(await api.get(EP.channels));
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        el("chUpdated").textContent = `读渠道失败：${message}`;
        el("chUpdated").className = "state bad";
        if (manual) toast(`读渠道失败：${message}`, true);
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
        if (!root.hidden) await refresh(false);
        schedule();
      }, 5000);
    }

    el("chRefresh").addEventListener("click", () => refresh(true));
    el("chAuto").addEventListener("click", () => {
      auto = !auto;
      el("chAuto").textContent = auto ? "停止自动刷新" : "开启自动刷新";
      if (auto) refresh(false).then(schedule);
      else stopAuto();
    });

    onActivate = () => {
      refresh(false).then(schedule);
    };

    refresh(false)
      .then(schedule)
      .catch((err) => {
        el("chUpdated").textContent = `初始化失败：${err && err.message ? err.message : err}`;
        el("chUpdated").className = "state bad";
      });
  },
};
