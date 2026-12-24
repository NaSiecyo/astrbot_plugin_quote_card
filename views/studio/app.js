/* 语录工坊前端：样式配置 + 实时预览 + 语录管理（按用户筛选）+ 字体上传。 */
(function () {
  "use strict";
  var bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;
  function $(id) { return document.getElementById(id); }
  var STYLE_FIELDS = ["card_width", "card_height", "avatar_ratio", "bg_color", "bg_gradient",
    "text_color", "sig_color", "font_path", "font_size", "font_bold",
    "gradient_blend_px", "avatar_fade", "bg_mode", "auto_text_color"];

  function toast(msg, isErr) {
    var t = $("toast");
    if (!t) return;
    t.textContent = msg;
    t.style.borderColor = isErr ? "#c0392b" : "var(--line)";
    t.classList.add("show");
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.classList.remove("show"); }, 2200);
  }

  // 归一化：Dashboard 桥接层返回的是解包后的内层 data，
  // 原生 fetch 返回完整信封 {status, message, data} —— 统一成信封，避免前端判空错位。
  function normalizeResponse(res) {
    if (res && typeof res === "object" && !("data" in res)) {
      return { status: "ok", message: "", data: res };
    }
    return res;
  }
  async function apiGet(endpoint, params) {
    var res;
    if (bridge && bridge.apiGet) res = await bridge.apiGet(endpoint, params || {});
    else {
      var q = new URLSearchParams(params || {});
      var r = await fetch("/api/v1/plugins/extensions/astrbot_plugin_quote_card/" + endpoint + "?" + q.toString());
      res = await r.json();
    }
    return normalizeResponse(res);
  }
  async function apiPost(endpoint, body) {
    var res;
    if (bridge && bridge.apiPost) res = await bridge.apiPost(endpoint, body || {});
    else {
      var r = await fetch("/api/v1/plugins/extensions/astrbot_plugin_quote_card/" + endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      res = await r.json();
    }
    return normalizeResponse(res);
  }

  function fillForm(cfg) {
    var st = cfg.style || {}, av = cfg.avatar || {};
    STYLE_FIELDS.forEach(function (k) {
      var el = $(k);
      if (!el) return;
      if (el.type === "checkbox") el.checked = st[k] !== false && !!st[k] !== false ? !!st[k] : true;
      else el.value = st[k] == null ? "" : st[k];
    });
    if ($("auto_text_color")) $("auto_text_color").checked = st.auto_text_color !== false;
    $("default_nickname").value = av.default_nickname || "用户";
    $("default_avatar").value = av.default_avatar || "";
  }

  function collect(overrides) {
    var style = {};
    STYLE_FIELDS.forEach(function (k) {
      var el = $(k);
      if (!el) return;
      if (el.type === "checkbox") style[k] = el.checked;
      else if (["card_width", "card_height", "font_size", "gradient_blend_px"].indexOf(k) >= 0)
        style[k] = Number(el.value) || undefined;
      else if (k === "avatar_ratio") style[k] = Number(el.value) || undefined;
      else style[k] = el.value;
    });
    var avatar = {
      default_nickname: $("default_nickname").value,
      default_avatar: $("default_avatar").value,
    };
    return Object.assign({ style: style, avatar: avatar }, overrides || {});
  }

  async function saveConfig() {
    try {
      var res = await apiPost("studio/config", collect());
      if (res && (res.status === "ok" || res.data)) {
        toast("配置已保存并生效");
        fillForm(res.data || res);
      } else toast("保存失败：" + JSON.stringify(res).slice(0, 120), true);
    } catch (e) { toast("保存失败：" + e, true); }
  }

  async function resetConfig() {
    var defaults = {
      style: { card_width: 800, card_height: 450, avatar_ratio: 0.34, bg_color: "#101014",
        bg_gradient: "", text_color: "#FFFFFF", sig_color: "#D2D2D6", font_path: "",
        font_size: 34, font_bold: true, gradient_blend_px: 80, avatar_fade: false,
        bg_mode: "auto", auto_text_color: true },
      avatar: { default_nickname: "用户", default_avatar: "" },
    };
    try {
      var res = await apiPost("studio/config", defaults);
      if (res && (res.status === "ok" || res.data)) { fillForm(res.data || res); toast("已恢复默认"); await preview(); }
      else toast("恢复失败", true);
    } catch (e) { toast("恢复失败：" + e, true); }
  }

  async function preview() {
    try {
      var body = collect({
        __query: true,
        text: $("pvText").value,
        nickname: $("pvNick").value,
      });
      var q = new URLSearchParams();
      q.set("style", JSON.stringify(body.style));
      q.set("avatar", JSON.stringify(body.avatar));
      q.set("text", $("pvText").value);
      q.set("nickname", $("pvNick").value);
      var res = await apiGet("studio/preview", { style: q.get("style"), avatar: q.get("avatar"), text: q.get("text"), nickname: q.get("nickname") });
      var url = res && res.data && res.data.data_url;
      if (url) $("previewImg").src = url;
      else toast("预览失败：" + JSON.stringify(res).slice(0, 120), true);
    } catch (e) { toast("预览失败：" + e, true); }
  }

  async function loadUsers() {
    try {
      var res = await apiGet("studio/quotes", { users: 1 });
      var users = (res && res.data && res.data.users) || [];
      var sel = $("userFilter");
      var cur = sel.value;
      sel.innerHTML = '<option value="">全部用户</option>' + users.map(function (u) {
        return '<option value="' + escapeHtml(u.nick) + '">' +
          escapeHtml(u.nick) + " (" + u.count + ")</option>";
      }).join("");
      if (cur) sel.value = cur;
    } catch (e) { /* 忽略 */ }
  }

  async function loadQuotes() {
    var body = $("quotesBody");
    try {
      var nick = $("userFilter") ? $("userFilter").value : "";
      var res = await apiGet("studio/quotes", nick ? { nick: nick } : {});
      var data = res && res.data ? res.data : {};
      $("quoteTotal").textContent = data.total != null ? ("共 " + data.total + " 条") : "";
      var items = data.items || [];
      body.innerHTML = items.map(function (it) {
        return "<tr><td>" + escapeHtml(it.nickname || "?") + "</td><td>" +
          escapeHtml(String(it.text || "").slice(0, 60)) + "</td><td>" +
          '<button class="btn ghost" data-del-id="' + escapeHtml(it.id || "") +
          '" data-del-idx="' + it._index + '">删除</button></td></tr>';
      }).join("") || '<tr><td colspan="3">暂无语录</td></tr>';
    } catch (e) { body.innerHTML = '<tr><td colspan="3">读取失败</td></tr>'; }
  }

  async function uploadFont() {
    var f = $("fontFile") && $("fontFile").files && $("fontFile").files[0];
    if (!f) { toast("请先选择字体文件（ttf/otf/ttc）", true); return; }
    if (f.size > 20 * 1024 * 1024) { toast("文件超过 20MB", true); return; }
    try {
      var buf = await f.arrayBuffer();
      var bytes = new Uint8Array(buf);
      var bin = "";
      for (var i = 0; i < bytes.length; i += 0x8000)
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      var res = await apiPost("studio/font", {
        filename: f.name, data_b64: btoa(bin),
      });
      if (res && res.status === "ok" && res.data && res.data.font_path) {
        $("font_path").value = res.data.font_path;
        toast("字体已上传并应用（" + Math.round(res.data.size / 1024) + " KB）");
        preview();
      } else toast("上传失败：" + JSON.stringify(res).slice(0, 120), true);
    } catch (e) { toast("上传失败：" + e, true); }
  }

  function escapeHtml(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  async function loadCache() {
    var box = $("cacheBox");
    if (!box) return;
    try {
      var res = await apiGet("studio/cache");
      var d = res && res.data ? res.data : {};
      var total = Number(d.hits || 0) + Number(d.misses || 0);
      var rate = total ? Math.round((Number(d.hits || 0) / total) * 100) + "%" : "—";
      box.textContent = "缓存 " + (d.entries || 0) + " 条 · 累计捕获 " + (d.captured || 0) +
        " · 命中 " + (d.hits || 0) + " / 未命中 " + (d.misses || 0) + "（命中率 " + rate + "）" +
        (d.last_at ? " · 最近捕获 " + new Date(d.last_at * 1000).toLocaleString() : "");
    } catch (e) { box.textContent = "读取缓存统计失败：" + e; }
  }

  function init() {
    $("saveBtn").addEventListener("click", saveConfig);
    $("resetBtn").addEventListener("click", resetConfig);
    $("pvBtn").addEventListener("click", preview);
    $("refreshQuotesBtn").addEventListener("click", loadQuotes);
    if ($("userFilter")) $("userFilter").addEventListener("change", loadQuotes);
    if ($("fontUpBtn")) $("fontUpBtn").addEventListener("click", uploadFont);
    $("clearQuotesBtn").addEventListener("click", async function () {
      if (!confirm("确定清空全部语录？")) return;
      await apiPost("studio/quotes", { action: "clear" });
      toast("已清空"); loadQuotes(); loadUsers();
    });
    $("quotesBody").addEventListener("click", async function (ev) {
      var t = ev.target;
      if (t && t.getAttribute && t.getAttribute("data-del-idx") !== null) {
        var body = { action: "delete" };
        var eid = t.getAttribute("data-del-id");
        if (eid) body.id = eid; else body.index = Number(t.getAttribute("data-del-idx"));
        await apiPost("studio/quotes", body);
        loadQuotes(); loadUsers();
      }
    });
    ["pvText", "pvNick"].forEach(function (id) {
      $(id).addEventListener("keydown", function (ev) { if (ev.key === "Enter") preview(); });
    });
    if ($("refreshCacheBtn")) $("refreshCacheBtn").addEventListener("click", loadCache);
    if ($("clearCacheBtn")) $("clearCacheBtn").addEventListener("click", async function () {
      if (!confirm("确定清空官方资料缓存？")) return;
      try { await apiPost("studio/cache", { action: "clear" }); toast("缓存已清空"); }
      catch (e) { toast("清空失败：" + e, true); }
      loadCache();
    });
    (async function boot() {
      try {
        var res = await apiGet("studio/config");
        if (res && res.data) fillForm(res.data);
      } catch (e) { toast("读取配置失败：" + e, true); }
      preview();
      loadQuotes();
      loadUsers();
      loadCache();
    })();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
