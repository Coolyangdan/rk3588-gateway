/* 网关控制台 SPA：hash 路由 + fetch 调用 48 个接口。无构建、无依赖。 */
(function () {
  "use strict";

  var state = {
    user: null, csrf: null, schema: null, cfg: null, timers: [],
    rulesDraft: null, slavesDraft: null, auditTab: "actions", db: null,
    dirty: false, lastHash: null, skipGuard: false
  };

  var ROLE_RANK = { viewer: 1, engineer: 2, admin: 3 };
  /* 一级入口 15 个；带 tabs 的入口把原页面收为二级子页，hash 原样保留（深链兼容） */
  var NAV = [
    { group: "监控" },
    { id: "overview", hash: "#/overview", label: "总览", icon: "◧", min: "viewer" },
    { id: "slaves", hash: "#/slaves", label: "从机", icon: "▤", min: "viewer" },
    { id: "alerts", hash: "#/alerts", label: "报警中心", icon: "⚑", min: "viewer" },
    { group: "配置" },
    { id: "cfg-device", label: "设备接入", icon: "◈", min: "engineer", tabs: [
      { hash: "#/config/slaves", label: "从机管理", min: "engineer" },
      { hash: "#/config/polling", label: "采集轮询", min: "engineer" },
      { hash: "#/config/gateway", label: "网关身份", min: "engineer" }
    ] },
    { id: "cfg-uplink", label: "网络与上联", icon: "⇅", min: "viewer", tabs: [
      { hash: "#/config/mqtt", label: "MQTT 上行", min: "engineer" },
      { hash: "#/config/vpn", label: "VPN / IPsec", min: "engineer" },
      { hash: "#/config/security", label: "安全与证书", min: "admin" },
      { hash: "#/config/protocols", label: "协议接入", min: "engineer" },
      { hash: "#/network", label: "网络诊断", min: "viewer" }
    ] },
    { id: "cfg-alarm", label: "报警与检测", icon: "⚑", min: "viewer", tabs: [
      { hash: "#/config/rules", label: "规则与报警", min: "engineer" },
      { hash: "#/config/detect", label: "AI 检测", min: "engineer" },
      { hash: "#/detect", label: "检测画面", min: "viewer" }
    ] },
    { id: "cfg-data", label: "数据与备份", icon: "▥", min: "engineer", tabs: [
      { hash: "#/config/storage", label: "存储与队列", min: "engineer" },
      { hash: "#/config/database", label: "数据库", min: "engineer" },
      { hash: "#/config/backup", label: "配置备份", min: "engineer" }
    ] },
    { group: "系统" },
    { id: "cfg-base", label: "基础设置", icon: "⚙", min: "viewer", tabs: [
      { hash: "#/config/system", label: "系统设置", min: "admin" },
      { hash: "#/system", label: "系统信息", min: "viewer" },
      { hash: "#/config/image", label: "镜像身份", min: "engineer" }
    ] },
    { id: "config/users", hash: "#/config/users", label: "用户与权限", icon: "♟", min: "admin" },
    { id: "audit", hash: "#/audit", label: "审计日志", icon: "▤", min: "admin" },
    { id: "services", hash: "#/services", label: "服务与日志", icon: "▦", min: "viewer" },
    { id: "diagnostics", hash: "#/diagnostics", label: "远程诊断", icon: "✚", min: "viewer" },
    { id: "fleet", hash: "#/fleet", label: "网关集群", icon: "◫", min: "admin" },
    { id: "ota", hash: "#/ota", label: "OTA 升级", icon: "⇪", min: "admin" },
    { id: "meta/apis", hash: "#/meta/apis", label: "API 目录", icon: "⌘", min: "engineer" }
  ];

  var TITLES = {};

  function visibleTabs(item) {
    if (!item.tabs) return null;
    return item.tabs.filter(function (t) {
      return roleOk(state.user && state.user.role, t.min || item.min);
    });
  }

  function findTab(hash) {
    for (var i = 0; i < NAV.length; i++) {
      var item = NAV[i];
      if (!item.tabs) continue;
      for (var j = 0; j < item.tabs.length; j++) {
        if (item.tabs[j].hash === hash) return { parent: item, tab: item.tabs[j] };
      }
    }
    return null;
  }

  function $(sel) { return document.querySelector(sel); }
  function $$(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }
  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function bytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
  }
  function dur(sec) {
    sec = Number(sec) || 0;
    var d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    if (d) return d + " 天 " + h + " 小时";
    if (h) return h + " 小时 " + m + " 分";
    return m + " 分钟";
  }
  function pct(v) {
    if (v === null || v === undefined || v === "") return "—";
    var n = Number(v);
    return isNaN(n) ? "—" : Math.round(n) + "%";
  }
  function gaugeColor(v) {
    var n = Number(v);
    if (!isFinite(n)) return "#2f81f7";
    return n >= 90 ? "#f85149" : n >= 70 ? "#d29922" : "#3fb950";
  }
  function gaugeSvg(percent) {
    var raw = percent;
    var n = Number(raw);
    var ok = raw !== null && raw !== undefined && raw !== "" && isFinite(n);
    var p = ok ? Math.max(0, Math.min(100, n)) : 0;
    var c = 2 * Math.PI * 48;
    var off = c * (1 - p / 100);
    var color = gaugeColor(p);
    return '<svg class="gauge-svg" viewBox="0 0 120 120" role="img" aria-label="' + pct(raw) + '">' +
      '<circle cx="60" cy="60" r="48" fill="none" stroke="#26323d" stroke-width="10"></circle>' +
      (ok ? '<circle cx="60" cy="60" r="48" fill="none" stroke="' + color + '" stroke-width="10" stroke-linecap="round" stroke-dasharray="' + c.toFixed(2) + '" stroke-dashoffset="' + off.toFixed(2) + '" transform="rotate(-90 60 60)"></circle>' : "") +
      '<text x="60" y="68" text-anchor="middle" fill="#e6edf3" font-size="24" font-weight="700">' + pct(raw) + "</text></svg>";
  }
  function slaveBars(slaves) {
    if (!slaves || !slaves.length) return "";
    var rows = slaves.slice(0, 6).map(function (s) {
      var t = s.temperature;
      var n = t === null || t === undefined || t === "" ? null : Number(t);
      var p = n === null || !isFinite(n) ? 0 : Math.max(0, Math.min(100, n));
      var cls = connOf(s) !== "online" ? "muted" : (n !== null && n >= 80 ? "danger" : n !== null && n >= 60 ? "warn" : "ok");
      var val = n === null || !isFinite(n) ? "—" : esc(n) + " °C";
      if (s.pressure !== null && s.pressure !== undefined && s.pressure !== "") val += " · " + esc(s.pressure) + " kPa";
      return '<div class="bar-row"><span class="bar-name" title="' + esc(s.name || s.id) + '">' + esc(s.name || s.id) + "</span>" +
        '<span class="bar-track"><span class="bar-fill ' + cls + '" style="width:' + p + '%"></span></span>' +
        '<span class="bar-val num">' + val + "</span>" +
        '<span class="bar-state">' + connBadge(s) + "</span></div>";
    }).join("");
    return '<div class="bars">' + rows + "</div>";
  }
  function pieCard(stats) {
    var st = stats || {};
    var high = Number(st.high) || 0, medium = Number(st.medium) || 0, low = Number(st.low) || 0;
    var total = Number(st.total);
    if (!isFinite(total)) total = high + medium + low;
    var segs = [["高", high, "#f85149"], ["中", medium, "#d29922"], ["低", low, "#3b82f6"]];
    var r = 42, c = 2 * Math.PI * r, used = 0;
    var circles = segs.map(function (seg) {
      var n = seg[1];
      if (!n) return "";
      var len = c * n / (total || 1);
      var off = -used;
      used += len;
      return '<circle cx="60" cy="60" r="' + r + '" fill="none" stroke="' + seg[2] + '" stroke-width="16" ' +
        'stroke-dasharray="' + len.toFixed(2) + " " + (c - len).toFixed(2) + '" stroke-dashoffset="' + off.toFixed(2) + '" transform="rotate(-90 60 60)"></circle>';
    }).join("");
    if (!total) {
      circles = '<circle cx="60" cy="60" r="' + r + '" fill="none" stroke="#26323d" stroke-width="16"></circle>';
    }
    var legend = segs.map(function (seg) {
      return '<span class="pie-item"><i class="dot" style="background:' + seg[2] + '"></i>' + seg[0] + " " + seg[1] + "</span>";
    }).join("");
    return '<div class="card" style="margin-top:14px"><div class="row between"><h3>未确认报警分布</h3>' +
      '<a class="btn small ghost" href="#/alerts">查看报警</a></div>' +
      '<div class="pie-row"><svg class="pie-svg" viewBox="0 0 120 120" role="img" aria-label="未确认报警 ' + total + ' 条">' +
      circles + '<text x="60" y="68" text-anchor="middle" fill="#e6edf3" font-size="24" font-weight="700">' + total + "</text></svg>" +
      '<div class="pie-legend">' + legend + '<span class="muted small">共 ' + total + " 条未确认</span></div></div></div>";
  }
  function connOf(s) {
    if (!s) return "unreachable";
    return s.connection || (s.online ? "online" : "unreachable");
  }
  function connBadge(s) {
    if (connOf(s) === "online") return badge("ok", "在线");
    var title = s && s.last_ts ? "最后在线 " + String(s.last_ts).replace("T", " ") : "从未成功接入";
    return '<span class="badge warn" title="' + esc(title) + '">未接入</span>';
  }
  function timeText(value) { return value ? esc(String(value).replace("T", " ")) : "—"; }
  function roleOk(role, need) { return (ROLE_RANK[role] || 0) >= (ROLE_RANK[need] || 0); }

  function badge(kind, text) {
    var cls = kind === "ok" ? "ok" : kind === "warn" ? "warn" : kind === "bad" ? "bad" :
      kind === "info" ? "info" : kind;
    return '<span class="badge ' + cls + '">' + esc(text) + "</span>";
  }
  function stateBadge(value) {
    var v = String(value || "").toLowerCase();
    if (v === "active" || v === "connected" || v === "ok" || v === "up" || v === "true" || v === "established" || v === "installed")
      return badge("ok", value);
    if (v === "inactive" || v === "failed" || v === "down" || v === "false" || v === "error")
      return badge("bad", value);
    return badge("warn", value || "unknown");
  }
  /* 与 webui/services.py 的 UNIT_NAMES 保持一致；API 仍返回原始 unit，仅界面展示中文。 */
  var SERVICE_UNIT_NAMES = {
    "gateway-control": "网关主控",
    "gateway-uplink": "上行链路",
    "gateway-detect": "从机检测",
    "gateway-mqtt-ingest": "从机接入",
    "gateway-modbus-slave": "Modbus 从站",
    "gateway-opcua": "OPC UA 服务",
    "gateway-mqtt-cmd": "MQTT 下行",
    "gateway-web": "网页服务",
    "gateway-health": "健康巡检",
    "mysql": "数据库",
    "mosquitto": "消息服务",
    "strongswan": "组网服务"
  };
  function unitLabel(unit) {
    return SERVICE_UNIT_NAMES[unit] || "其他服务";
  }
  function unitName(value) {
    var text = value === null || value === undefined ? "" : String(value);
    return Object.prototype.hasOwnProperty.call(SERVICE_UNIT_NAMES, text) ? SERVICE_UNIT_NAMES[text] : text;
  }
  function serviceName(s) {
    if (s && s.name) return s.name;
    return unitLabel(s && s.unit);
  }
  function serviceStateText(value) {
    return {
      active: "运行中", activating: "启动中", inactive: "已停止",
      failed: "异常", deactivating: "停止中", unknown: "未知"
    }[String(value || "").toLowerCase()] || "未知";
  }
  function serviceStateBadge(value) {
    var v = String(value || "").toLowerCase();
    var tone = (v === "active" || v === "activating") ? "ok" : (v === "failed" ? "bad" : "warn");
    return badge(tone, serviceStateText(v));
  }
  function serviceEnableBadge(value) {
    var v = String(value || "").toLowerCase();
    var text = { enabled: "已启用", disabled: "未启用", static: "静态", masked: "已屏蔽" }[v] || "未知";
    var tone = (v === "enabled" || v === "static") ? "ok" : "warn";
    return badge(tone, text);
  }
  function levelBadge(level) {
    var map = { 0: "info", 1: "warn", 2: "bad", L1: "warn", L2: "bad", L3: "bad" };
    var text = { 0: "正常", 1: "报警", 2: "停机", L1: "报警", L2: "停机", L3: "停机" };
    return badge(map[level] || "info", text[level] || level || "-");
  }
  function severityInt(value, fallback) {
    var v = String(value === undefined || value === null ? "" : value).trim().toLowerCase();
    if (v === "low" || v === "1") return 1;
    if (v === "medium" || v === "2") return 2;
    if (v === "high" || v === "3") return 3;
    return fallback === undefined ? 2 : fallback;
  }
  function severityBadge(value) {
    var sev = severityInt(value, 2);
    var map = { 1: ["sev-low", "低"], 2: ["sev-med", "中"], 3: ["sev-high", "高"] };
    var item = map[sev] || map[2];
    return badge(item[0], item[1]);
  }
  function ruleLevel(value) {
    var v = String(value === undefined || value === null ? "" : value).trim().toLowerCase();
    return (v === "2" || v === "l2" || v === "l3") ? 2 : 1;
  }
  function ruleSeverity(level, severity) {
    if (severity === undefined || severity === null || severity === "") return ruleLevel(level) >= 2 ? 3 : 2;
    return severityInt(severity, 2);
  }
  function severityName(sev) { return { 1: "low", 2: "medium", 3: "high" }[severityInt(sev, 2)]; }

  function toast(message, kind) {
    var el = $("#toast");
    el.textContent = message;
    el.className = "toast " + (kind || "");
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { el.hidden = true; }, 3200);
  }

  function modal(title, html) {
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = html;
    $("#modal").hidden = false;
  }
  function closeModal() { $("#modal").hidden = true; $("#modal-body").innerHTML = ""; }

  function fail(message) {
    var err = new Error(message);
    err.api = true;
    return err;
  }

  function api(path, options) {
    options = options || {};
    var headers = { "Accept": "application/json" };
    var init = { method: options.method || "GET", headers: headers, credentials: "same-origin" };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    if (options.csrf !== false && state.csrf) headers["X-GW-CSRF"] = state.csrf;
    return fetch(path, init).then(function (res) {
      return res.text().then(function (text) {
        var payload = null;
        try { payload = text ? JSON.parse(text) : null; } catch (e) { payload = null; }
        if (!res.ok || !payload || payload.ok !== true) {
          var err = (payload && payload.error) || { code: "HTTP_" + res.status, message: text || res.statusText };
          var exc = new Error(err.message || "请求失败");
          exc.code = err.code; exc.fields = err.fields || []; exc.status = res.status;
          exc.detail = err;
          if (res.status === 401 && path !== "/api/auth/login") {
            state.user = null; state.csrf = null;
            showLogin("会话已过期，请重新登录");
          }
          throw exc;
        }
        if ((init.method || "GET") !== "GET") state.dirty = false;
        return payload.data;
      });
    }, function (netErr) {
      throw fail("网络不可达：" + netErr.message);
    });
  }

  /* ---------------- 会话与外壳 ---------------- */
  function showLogin(message) {
    $("#app").hidden = true;
    $("#login").hidden = false;
    $("#login-error").textContent = message || "";
    stopTimers();
    setTimeout(function () { var u = $("#login-user"); if (u) u.focus(); }, 30);
  }
  function hideLogin() { $("#login").hidden = true; $("#app").hidden = false; }

  function setSession(data) {
    state.user = data.user;
    state.csrf = data.csrf_token || state.csrf;
    renderNav();
    $("#who").hidden = false;
    $("#who").textContent = state.user.display_name || state.user.username + " · " + state.user.role;
    $("#logout").hidden = false;
  }

  function renderNav() {
    var html = "";
    NAV.forEach(function (item) {
      if (item.group) { html += '<div class="nav-group">' + esc(item.group) + "</div>"; return; }
      if (item.tabs) {
        var vis = visibleTabs(item);
        if (!vis.length) return;
        vis.forEach(function (t) { TITLES[t.hash] = t.label; });
        html += '<a href="' + vis[0].hash + '" data-nav="' + item.id + '"><span class="ico">' +
          item.icon + "</span><span>" + esc(item.label) + "</span></a>";
        return;
      }
      if (!roleOk(state.user && state.user.role, item.min)) return;
      TITLES[item.hash] = item.label;
      html += '<a href="' + item.hash + '" data-nav="' + item.id + '"><span class="ico">' +
        item.icon + "</span><span>" + esc(item.label) + "</span></a>";
    });
    $("#nav").innerHTML = html;
  }

  function markNav(hash) {
    var ctx = findTab(hash);
    $$("#nav a").forEach(function (a) {
      var active = a.getAttribute("href") === hash;
      if (!active && ctx && a.getAttribute("data-nav") === ctx.parent.id) active = true;
      a.classList.toggle("active", active);
    });
  }

  function renderTabs(hash) {
    var bar = $("#tabs");
    if (!bar) return;
    var ctx = findTab(hash);
    if (!ctx) { bar.hidden = true; bar.innerHTML = ""; return; }
    var vis = visibleTabs(ctx.parent);
    var html = "";
    vis.forEach(function (t) {
      html += '<a href="' + t.hash + '" class="' + (t.hash === hash ? "active" : "") + '">' +
        esc(t.label) + "</a>";
    });
    bar.innerHTML = html;
    bar.hidden = vis.length < 2;
  }

  function stopTimers() {
    state.timers.forEach(function (t) { clearInterval(t); });
    state.timers = [];
  }
  function every(ms, fn) {
    var id = setInterval(function () {
      if (!document.hidden && !$("#app").hidden) fn();
    }, ms);
    state.timers.push(id);
    return id;
  }

  /* ---------------- 路由 ---------------- */
  function hashPath() {
    // 只取 # 后的路径部分：查询串（?severity=3&ack=0）由具体页面解析，
    // 否则 "alerts?severity=3" 会被当成一个 segment，导致路由找不到页面。
    var raw = (location.hash || "#/overview").replace(/^#\/?/, "").split("?")[0];
    if (!raw) return ["overview"];
    return raw.split("/").filter(Boolean).map(decodeURIComponent);
  }

  function navigate(hash) {
    if (location.hash === hash) route();
    else location.hash = hash;
  }

  async function route() {
    if (state.skipGuard) {
      state.skipGuard = false;
      state.lastHash = "#/" + hashPath().join("/");
      return;
    }
    stopTimers();
    if (!state.user) { showLogin(""); return; }
    if (state.user.must_change_password) {
      var need = hashPath();
      if (!(need[0] === "change-password")) { location.hash = "#/change-password"; return; }
    }
    var seg = hashPath();
    var hash = "#/" + seg.join("/");
    if (hash === "#/login") { location.hash = "#/overview"; return; }
    if (state.dirty && state.lastHash && hash !== state.lastHash && findTab(state.lastHash)) {
      if (!window.confirm("当前页面有未保存的修改，确定离开？")) {
        state.skipGuard = true;
        location.hash = state.lastHash;
        return;
      }
    }
    state.dirty = false;
    state.lastHash = hash;
    hideLogin();
    $("#brand-site").textContent = (state.cfg && state.cfg.gateway && state.cfg.gateway.site) || "—";
    markNav(hash);
    renderTabs(hash);
    var tabCtx = findTab(hash);
    var title = tabCtx ? tabCtx.parent.label + " / " + tabCtx.tab.label :
      (TITLES[hash] || (seg[0] === "slaves" && seg[1] ? "从机详情" : seg[0] === "config" ? "配置" : "控制台"));
    if (seg[0] === "change-password") title = "修改密码";
    $("#crumbs").textContent = title;
    document.title = title + " · 网关控制台";
    var view = $("#view");
    view.innerHTML = '<div class="loading"><span class="spinner"></span>正在加载…</div>';
    try {
      if (seg[0] === "overview") await renderOverview(view);
      else if (seg[0] === "slaves" && seg[1]) await renderSlaveDetail(view, seg[1]);
      else if (seg[0] === "slaves") await renderSlaves(view);
      else if (seg[0] === "alerts") await renderAlerts(view);
      else if (seg[0] === "config") await renderConfig(view, seg[1] || "gateway");
      else if (seg[0] === "services") await renderServices(view);
      else if (seg[0] === "diagnostics") await renderDiagnostics(view);
      else if (seg[0] === "fleet") await renderFleet(view);
      else if (seg[0] === "ota") await renderOta(view);
      else if (seg[0] === "network") await renderNetwork(view);
      else if (seg[0] === "vpn") await renderVpn(view);
      else if (seg[0] === "detect") await renderDetect(view);
      else if (seg[0] === "audit") await renderAudit(view);
      else if (seg[0] === "system") await renderSystem(view);
      else if (seg[0] === "meta" && seg[1] === "apis") await renderApis(view);
      else if (seg[0] === "change-password") await renderChangePassword(view);
      else view.innerHTML = '<div class="card empty">页面不存在：' + esc(hash) + "</div>";
    } catch (err) {
      if (err && err.status === 401) return;
      view.innerHTML = '<div class="card"><div class="notice">加载失败：' + esc(err.message || err) +
        '</div><button class="btn" onclick="location.reload()">重新加载</button></div>';
    }
  }

  /* ---------------- 登录 / 改密 ---------------- */
  async function onLogin(event) {
    event.preventDefault();
    var btn = event.target.querySelector("button[type=submit]");
    btn.disabled = true;
    $("#login-error").textContent = "";
    try {
      var data = await api("/api/auth/login", {
        method: "POST", csrf: false,
        body: { username: $("#login-user").value.trim(), password: $("#login-pass").value }
      });
      state.csrf = data.csrf_token;
      setSession({ user: data.user, csrf_token: data.csrf_token });
      hideLogin();
      $("#login-pass").value = "";
      if (data.must_change_password) {
        navigate("#/change-password");
        toast("首次登录请修改密码", "ok");
      } else {
        navigate("#/overview");
        await route();
      }
    } catch (err) {
      $("#login-error").textContent = err.message || "登录失败";
    } finally {
      btn.disabled = false;
    }
  }

  async function renderChangePassword(view) {
    view.innerHTML = '<div class="card" style="max-width:520px">' +
      '<h2>修改登录密码</h2>' +
      '<p class="muted small">首次登录必须修改初始密码；新密码至少 8 位。</p>' +
      '<form id="pw-form">' +
      '<label class="field"><span>原密码</span><input type="password" name="old" autocomplete="current-password" required></label>' +
      '<label class="field"><span>新密码</span><input type="password" name="new1" autocomplete="new-password" minlength="8" required></label>' +
      '<label class="field"><span>确认新密码</span><input type="password" name="new2" autocomplete="new-password" minlength="8" required></label>' +
      '<p class="error-text" id="pw-error"></p>' +
      '<button class="btn primary" type="submit">保存新密码</button>' +
      "</form></div>";
    $("#pw-form").addEventListener("submit", async function (event) {
      event.preventDefault();
      var form = event.target;
      if (form.new1.value !== form.new2.value) { $("#pw-error").textContent = "两次输入的新密码不一致"; return; }
      try {
        await api("/api/auth/change-password", {
          method: "POST",
          body: { old_password: form.old.value, new_password: form.new1.value }
        });
        state.user.must_change_password = false;
        toast("密码已修改", "ok");
        navigate("#/overview");
      } catch (err) { $("#pw-error").textContent = err.message; }
    });
  }

  /* ---------------- 总览 ---------------- */
  async function renderOverview(view, auto) {
    var data = await api("/api/overview");
    var ver = await api("/api/version");
    state.cfg = state.cfg || {};
    var db = data.db || {};
    var queue = data.queue || {};
    var host = data.host || {};
    var dev = data.device || {};
    var slaves = data.slaves || [];
    var total = data.slaves_total === undefined ? slaves.length : data.slaves_total;
    var online = data.slaves_online === undefined ? slaves.filter(function (s) {
      return connOf(s) === "online";
    }).length : data.slaves_online;
    var missing = Math.max(0, total - online);
    var hostOk = !!host.hostname;
    var cpu = host.cpu || {};
    var mem = host.memory || {};
    var disk = host.disk || {};
    var load = host.loadavg || [];
    var load0 = load.length ? Number(load[0]) : null;
    var cards = '<div class="grid cols-4">' +
      '<div class="card kpi"><span class="label">网关主机</span><span class="value">' +
      (hostOk ? badge("ok", "在线") : badge("warn", "未识别")) +
      '</span><span class="sub">' + esc(host.hostname || "主机资源不可用") + " · 运行 " + dur(host.uptime_seconds) + "</span></div>" +
      '<div class="card kpi"><span class="label">从机</span><span class="value">' +
      esc(online) + " / " + esc(total) +
      '</span><span class="sub">' + (total ? (missing ? missing + " 台未接入" : "全部接入") : "尚未配置从机") + "</span></div>" +
      '<div class="card kpi"><span class="label">业务数据库</span><span class="value">' +
      (db.ok ? badge("ok", "正常") : badge("bad", "不可用")) +
      '</span><span class="sub">' + esc(db.detail || "") + "</span></div>" +
      '<div class="card kpi"><span class="label">断网上传队列</span><span class="value">' +
      esc(queue.rows || 0) + '</span><span class="sub">' + bytes(queue.bytes) +
      (queue.spool && queue.spool.files ? " · spool " + queue.spool.files + " 个文件" : "") + "</span></div></div>";

    var res = '<div class="card" style="margin-top:14px">' +
      '<div class="row between"><h3>主机资源</h3><span class="muted small">' +
      esc(host.kernel || "—") + "</span></div>" +
      '<div class="gauges">' +
      '<div class="gauge"><div class="g-name">CPU</div>' + gaugeSvg(cpu.percent) +
      '<div class="g-sub">' + esc(host.cpu_count || "—") + " 核 · 负载 " +
      (load0 === null ? "—" : load0.toFixed(2)) + "</div></div>" +
      '<div class="gauge"><div class="g-name">内存</div>' + gaugeSvg(mem.used_percent) +
      '<div class="g-sub">' + bytes(mem.used_bytes) + " / " + bytes(mem.total_bytes) + "</div></div>" +
      '<div class="gauge"><div class="g-name">存储</div>' + gaugeSvg(disk.used_percent) +
      '<div class="g-sub">' + bytes(disk.used_bytes) + " / " + bytes(disk.total_bytes) + "</div></div></div>" +
      '<div class="muted small" style="margin-top:12px">设备 ' + esc(dev.id || "—") +
      " · 站点 " + esc(dev.site || "—") + " · 负载 " + (load0 === null ? "—" : load0.toFixed(2)) +
      " · 运行 " + dur(host.uptime_seconds) + " · 内核 " + esc(host.kernel || "—") +
      " · 镜像 " + esc((ver.image && (ver.image.image_version || ver.image.version)) || "未登记") + "</div></div>";

    var slaveRows = (data.slaves || []).map(function (s) {
      return "<tr><td><a href=\"#/slaves/" + esc(s.id) + "\">" + esc(s.id) + "</a></td><td>" + esc(s.name) +
        "</td><td>" + esc(s.mode) + "</td><td>" + connBadge(s) +
        "</td><td>" + levelBadge(s.level) + "</td><td>" + timeText(s.last_ts) + "</td></tr>";
    }).join("");

    var svc = (data.services || []).map(function (s) {
      return "<tr><td>" + esc(serviceName(s)) + "</td><td>" + serviceStateBadge(s.active) +
        "</td><td>" + serviceEnableBadge(s.enabled) + "</td></tr>";
    }).join("");

    var recent = (data.recent || []).map(function (r) {
      return "<tr><td>" + esc(r.slave_id) + "</td><td class=\"num\">" + esc(r.temperature) +
        "</td><td class=\"num\">" + esc(r.pressure) + "</td><td>" + levelBadge(r.level) +
        "</td><td>" + timeText(r.ts) + "</td></tr>";
    }).join("");

    view.innerHTML = cards + res + pieCard(data.alert_stats) +
      '<div class="grid cols-2" style="margin-top:14px">' +
      '<div class="card"><div class="row between"><h3>从机快照</h3><span class="muted small">每 5 秒刷新</span></div>' +
      slaveBars(data.slaves) +
      '<div class="table-wrap"><table><thead><tr><th>ID</th><th>名称</th><th>模式</th><th>状态</th><th>等级</th><th>更新时间</th></tr></thead><tbody>' +
      (slaveRows || '<tr><td colspan="6" class="empty">暂无从机</td></tr>') + "</tbody></table></div></div>" +
      '<div class="card"><h3>服务状态</h3><div class="table-wrap"><table><thead><tr><th>服务</th><th>运行</th><th>开机</th></tr></thead><tbody>' +
      (svc || '<tr><td colspan="3" class="empty">无数据</td></tr>') + "</tbody></table></div>" +
      '<p class="muted small" style="margin-top:8px">队列：' + esc(queue.rows || 0) + " 条 / " + bytes(queue.bytes) +
      "，最早 " + timeText(queue.oldest_ts) + "</p></div></div>" +
      '<div class="card" style="margin-top:14px"><h3>最近采集</h3><div class="table-wrap"><table><thead><tr><th>从机</th><th class="num">温度</th><th class="num">压力</th><th>等级</th><th>时间</th></tr></thead><tbody>' +
      (recent || '<tr><td colspan="5" class="empty">暂无历史数据</td></tr>') + "</tbody></table></div></div>";

    if (!auto) {
      every(5000, async function () {
        if (hashPath()[0] !== "overview") return;
        var v = $("#view");
        if (!v) return;
        var old = document.activeElement;
        if (old && old.tagName === "INPUT") return;
        try { await renderOverview(v, true); } catch (e) { /* 保留下次刷新 */ }
      });
    }
  }

  /* ---------------- 从机 ---------------- */
  async function renderSlaves(view) {
    var data = await api("/api/slaves");
    var rows = (data.items || []).map(function (s) {
      return "<tr><td><a href=\"#/slaves/" + esc(s.id) + "\">" + esc(s.id) + "</a></td><td>" + esc(s.name) +
        "</td><td>" + esc(s.mode) + "</td><td class=\"mono\">" + esc(s.mode === "rtu" ? s.device : (s.host + ":" + s.port)) +
        "</td><td class=\"num\">" + esc(s.unit_id) + "</td><td>" + connBadge(s) +
        "</td><td class=\"num\">" + esc(s.temperature === undefined ? "—" : s.temperature) +
        "</td><td class=\"num\">" + esc(s.pressure === undefined ? "—" : s.pressure) +
        "</td><td>" + levelBadge(s.level) + "</td><td>" + timeText(s.last_ts) + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="card"><div class="row between"><h2>从机列表</h2>' +
      '<a class="btn small ghost" href="#/config/slaves">管理从机配置</a></div>' +
      '<div class="table-wrap"><table><thead><tr><th>ID</th><th>名称</th><th>模式</th><th>地址</th><th class="num">单元号</th><th>状态</th><th class="num">温度</th><th class="num">压力</th><th>等级</th><th>更新时间</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="10" class="empty">暂无从机</td></tr>') + "</tbody></table></div></div>";
  }

  async function renderSlaveDetail(view, id) {
    var slave = await api("/api/slaves/" + encodeURIComponent(id));
    var history = await api("/api/slaves/" + encodeURIComponent(id) + "/history?limit=100");
    var rows = (history.items || []).map(function (r) {
      return "<tr><td class=\"num\">" + esc(r.id) + "</td><td class=\"num\">" + esc(r.temperature) +
        "</td><td class=\"num\">" + esc(r.pressure) + "</td><td>" + levelBadge(r.level) +
        "</td><td class=\"mono\">" + esc(typeof r.raw === "string" ? r.raw : JSON.stringify(r.raw || {})) +
        "</td><td>" + timeText(r.ts) + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="card"><div class="row between"><h2>' + esc(slave.name || slave.id) +
      '</h2><a class="btn small ghost" href="#/slaves">返回列表</a></div><dl class="kv">' +
      "<dt>从机 ID</dt><dd class=\"mono\">" + esc(slave.id) + "</dd>" +
      "<dt>通信模式</dt><dd>" + esc(slave.mode) + "</dd>" +
      "<dt>地址</dt><dd class=\"mono\">" + esc(slave.mode === "rtu" ? (slave.device + " @ " + slave.baudrate) : (slave.host + ":" + slave.port)) + "</dd>" +
      "<dt>单元号</dt><dd>" + esc(slave.unit_id) + "</dd>" +
      "<dt>轮询间隔</dt><dd>" + esc(slave.poll_interval) + " 秒</dd>" +
      "<dt>状态</dt><dd>" + connBadge(slave) + " " +
      (connOf(slave) === "online" ? timeText(slave.last_ts) :
        (slave.last_ts ? "最后在线 " + timeText(slave.last_ts) : "从未成功接入")) + "</dd>" +
      "<dt>温度 / 压力</dt><dd>" + esc(slave.temperature) + " / " + esc(slave.pressure) + "</dd>" +
      "<dt>报警等级</dt><dd>" + levelBadge(slave.level) + "</dd>" +
      "<dt>寄存器</dt><dd class=\"mono\">" + esc(JSON.stringify(slave.regs || {})) + "</dd>" +
      "</dl></div>" +
      '<div class="card"><h3>最近 100 条采集</h3><div class="table-wrap"><table><thead><tr><th class="num">#</th><th class="num">温度</th><th class="num">压力</th><th>等级</th><th>原始值</th><th>时间</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="6" class="empty">暂无历史</td></tr>') + "</tbody></table></div></div>";
  }

  /* ---------------- 报警 ---------------- */
  async function renderAlerts(view) {
    var params = new URLSearchParams(location.hash.split("?")[1] || "");
    var sev = params.get("severity") || "";
    var ack = params.get("ack") || "";
    var canDelete = !!(state.user && roleOk(state.user.role, "admin"));
    var q = "/api/alerts?limit=200" + (sev ? "&severity=" + encodeURIComponent(sev) : "") +
      (ack ? "&ack=" + encodeURIComponent(ack) : "");
    var data = await api(q);
    var pick = function (id) {
      return canDelete ? '<td class="pick"><input type="checkbox" class="alert-pick" value="' +
        esc(id) + '"></td>' : "";
    };
    var rows = (data.items || []).map(function (r) {
      return "<tr>" + pick(r.id) + "<td class=\"num\">" + esc(r.id) + "</td><td>" + esc(r.slave_id) + "</td><td>" + esc(r.rule_name) +
        "</td><td>" + severityBadge(r.severity) + "</td><td>" + esc(r.message) + "</td><td class=\"num\">" + esc(r.value) +
        "</td><td>" + timeText(r.ts) + "</td><td>" + (r.acknowledged_at ? badge("ok", "已确认") : badge("warn", "未确认")) +
        "</td><td>" + esc(r.acknowledged_by || "—") + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="card"><h2>报警中心</h2><div class="toolbar">' +
      '<label class="row small">严重度 <select id="flt-sev" class="input" style="width:auto"><option value="">全部</option><option value="3">高（红）</option><option value="2">中（黄）</option><option value="1">低（蓝）</option></select></label>' +
      '<label class="row small">确认 <select id="flt-ack" class="input" style="width:auto"><option value="">全部</option><option value="0">未确认</option><option value="1">已确认</option></select></label>' +
      '<button class="btn small" id="flt-go">筛选</button>' +
      (canDelete ? '<button class="btn small danger" id="alerts-clear" disabled>清除选中</button>' : "") +
      '</div><div class="table-wrap"><table><thead><tr>' +
      (canDelete ? '<th class="pick"><input type="checkbox" id="alerts-all" title="全选当前页"></th>' : "") +
      '<th class="num">#</th><th>从机</th><th>规则</th><th>严重度</th><th>内容</th><th class="num">值</th><th>时间</th><th>状态</th><th>确认人</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="' + (canDelete ? 10 : 9) + '" class="empty">暂无报警</td></tr>') +
      "</tbody></table></div></div>";
    if (sev) $("#flt-sev").value = sev;
    if (ack) $("#flt-ack").value = ack;
    $("#flt-go").onclick = function () {
      var sv = $("#flt-sev").value, ak = $("#flt-ack").value;
      var suffix = [];
      if (sv) suffix.push("severity=" + sv);
      if (ak) suffix.push("ack=" + ak);
      navigate("#/alerts" + (suffix.length ? "?" + suffix.join("&") : ""));
    };
    if (canDelete) {
      var picks = function () { return $$(".alert-pick"); };
      var selected = function () {
        return picks().filter(function (el) { return el.checked; })
          .map(function (el) { return parseInt(el.value, 10); })
          .filter(function (n) { return n > 0; });
      };
      var syncBtn = function () {
        var n = selected().length, total = picks().length, btn = $("#alerts-clear");
        btn.disabled = !n;
        btn.textContent = n ? "清除选中（" + n + "）" : "清除选中";
        var all = $("#alerts-all");
        all.checked = total > 0 && n === total;
        all.indeterminate = n > 0 && n < total;
      };
      $("#alerts-all").onclick = function () {
        var on = $("#alerts-all").checked;
        picks().forEach(function (el) { el.checked = on; });
        syncBtn();
      };
      picks().forEach(function (el) { el.onchange = syncBtn; });
      syncBtn();
      $("#alerts-clear").onclick = async function () {
        var ids = selected();
        if (!ids.length) return;
        if (!window.confirm("确定清除选中的 " + ids.length + " 条报警？该操作不可恢复。")) return;
        try {
          var res = await api("/api/alerts/delete", { method: "POST", body: { ids: ids } });
          toast("已清除 " + ((res && res.deleted) || 0) + " 条报警");
          navigate(location.hash);
        } catch (err) {
          toast(err.message || "清除失败");
        }
      };
    }
  }

  /* ---------------- 配置 ---------------- */
  async function renderConfig(view, id) {
    if (!state.schema) state.schema = await api("/api/config/schema");
    var page = (state.schema.pages || []).filter(function (p) { return p.id === id; })[0];
    if (!page) { view.innerHTML = '<div class="card empty">未找到配置页：' + esc(id) + "</div>"; return; }
    if (page.special === "users") return renderUsers(view);
    if (page.special === "rules") return renderRules(view, page);
    if (page.special === "slaves") return renderSlavesConfig(view, page);
    if (page.special === "system") return renderSystemConfig(view, page);
    if (page.special === "backup") return renderBackup(view, page);
    if (page.special === "vpn") return renderVpnConfig(view, page);
    return renderGenericConfig(view, page);
  }

  function getPath(obj, path) {
    return path.split(".").reduce(function (acc, key) { return acc && typeof acc === "object" ? acc[key] : undefined; }, obj);
  }
  function setPath(obj, path, value) {
    var parts = path.split("."), cur = obj;
    for (var i = 0; i < parts.length - 1; i++) {
      if (typeof cur[parts[i]] !== "object" || cur[parts[i]] === null) cur[parts[i]] = {};
      cur = cur[parts[i]];
    }
    cur[parts[parts.length - 1]] = value;
  }

  function fieldHtml(field, value) {
    var id = "fp-" + field.path.replace(/[^a-zA-Z0-9]/g, "_");
    var label = '<span>' + esc(field.label || field.path) + (field.unit ? ' <span class="muted">(' + esc(field.unit) + ")</span>" : "") + "</span>";
    var hint = field.help ? '<span class="hint">' + esc(field.help) + "</span>" : "";
    var attrs = ' data-path="' + esc(field.path) + '" data-type="' + esc(field.type) + '"';
    if (field.readonly) attrs += " readonly";
    if (field.type === "bool") {
      return '<label class="field check">' + '<input type="checkbox" id="' + id + '"' + attrs + (value ? " checked" : "") + ">" +
        "<span>" + esc(field.label || field.path) + "</span>" + hint + "</label>";
    }
    if (field.type === "enum") {
      var options = (field.options || []).map(function (o) {
        var v = typeof o === "object" ? o.value : o;
        var t = typeof o === "object" ? (o.label || o.value) : o;
        return '<option value="' + esc(v) + '"' + (String(v) === String(value) ? " selected" : "") + ">" + esc(t) + "</option>";
      }).join("");
      return '<label class="field">' + label + '<select id="' + id + '"' + attrs + ">" + options + "</select>" + hint + "</label>";
    }
    if (field.type === "secret") {
      return '<label class="field">' + label +
        '<div class="secret-wrap"><input type="password" id="' + id + '"' + attrs +
        ' value="" placeholder="留空保持不变" autocomplete="new-password">' +
        '<button type="button" class="btn small ghost" data-eye="' + id + '">显示</button></div>' +
        hint + "</label>";
    }
    var type = (field.type === "int" || field.type === "float") ? "number" : "text";
    var step = field.type === "float" ? ' step="any"' : "";
    var min = field.min !== undefined && field.min !== null ? ' min="' + esc(field.min) + '"' : "";
    var max = field.max !== undefined && field.max !== null ? ' max="' + esc(field.max) + '"' : "";
    return '<label class="field">' + label + '<input type="' + type + '" id="' + id + '"' + attrs + step + min + max +
      ' value="' + esc(value === undefined || value === null ? "" : value) + '">' + hint + "</label>";
  }

  function collectFields(fields) {
    var values = {}, errors = [];
    fields.forEach(function (field) {
      var el = document.querySelector('[data-path="' + field.path.replace(/"/g, '\\"') + '"]');
      if (!el) return;
      if (field.type === "bool") values[field.path] = !!el.checked;
      else if (field.type === "int" || field.type === "float") {
        if (el.value === "") { errors.push({ field: field.path, message: "不能为空" }); return; }
        var n = Number(el.value);
        if (isNaN(n)) { errors.push({ field: field.path, message: "必须是数字" }); return; }
        values[field.path] = n;
      } else values[field.path] = el.value;
    });
    return { values: values, errors: errors };
  }

  function showFieldErrors(form, errors) {
    $$(".field.invalid", form).forEach(function (el) { el.classList.remove("invalid"); });
    $$(".field .err", form).forEach(function (el) { el.remove(); });
    (errors || []).forEach(function (err) {
      var el = document.querySelector('[data-path="' + String(err.field || "").replace(/"/g, '\\"') + '"]');
      if (!el) return;
      var wrap = el.closest(".field");
      if (!wrap) return;
      wrap.classList.add("invalid");
      var tip = document.createElement("span");
      tip.className = "err";
      tip.textContent = err.message;
      wrap.appendChild(tip);
    });
  }

  async function renderGenericConfig(view, page) {
    var cfgData = await api("/api/config");
    state.cfg = cfgData.config;
    var isProtocols = page.id === "protocols";
    var basic = [], advanced = [];
    page.fields.forEach(function (f) {
      // 协议页的 enabled 由上方服务开关管理，表单不重复显示/提交。
      if (isProtocols && /\.enabled$/.test(f.path)) return;
      (f.group === "advanced" ? advanced : basic).push(f);
    });
    function renderFields(list) {
      return list.map(function (f) {
        var value = getPath(cfgData.config, f.path);
        if ((value === undefined || value === null || value === "") &&
            f.default !== undefined && f.type !== "secret") value = f.default;
        return fieldHtml(f, value);
      }).join("");
    }
    var form = renderFields(basic);
    if (advanced.length) {
      form += '<details class="advanced"><summary>高级参数</summary><div class="form-grid">' +
        renderFields(advanced) + "</div></details>";
    }
    var isVpn = page.id === "vpn";
    var isSecurity = page.id === "security";
    var actions = isProtocols
      ? '<button class="btn primary" type="submit">保存配置</button>' +
        '<button class="btn" type="button" id="cfg-apply">应用（重启已启用服务）</button>' +
        '<button class="btn ghost" type="button" id="cfg-reload">重新加载</button>'
      : (isVpn
        ? '<button class="btn" type="submit">仅保存</button>' +
          '<button class="btn primary" type="button" id="cfg-vpn-apply">保存并应用隧道</button>' +
          '<button class="btn" type="button" id="cfg-vpn-dry">预览命令</button>' +
          '<button class="btn ghost" type="button" id="cfg-reload">重新加载</button>'
        : (isSecurity
          ? '<button class="btn" type="submit">仅保存</button>' +
            '<button class="btn primary" type="button" id="cfg-sec-apply">保存并应用安全配置</button>' +
            '<button class="btn" type="button" id="cfg-sec-gen">生成 Web 证书</button>' +
            '<button class="btn ghost" type="button" id="cfg-reload">重新加载</button>'
          : '<button class="btn primary" type="submit">校验并保存</button>' +
            '<button class="btn" type="button" id="cfg-apply">应用（重启服务）</button>' +
            '<button class="btn ghost" type="button" id="cfg-reload">重新加载</button>'));
    view.innerHTML = '<div class="card"><div class="row between"><h2>' + esc(page.title) +
      '</h2><span class="muted small mono">' + esc(page.section || "") + "</span></div>" +
      '<p class="muted small">' + esc(page.desc || "") + "</p>" +
      (page.restart_units && page.restart_units.length ? '<div class="notice info">' +
        (isProtocols
          ? "参数保存后请点击“应用（重启已启用服务）”；卡片开关会自动保存启用状态并启停服务。涉及服务：" + esc(page.restart_units.map(unitLabel).join("、"))
          : "保存后需应用并重启：" + esc(page.restart_units.map(unitLabel).join("、"))) + "</div>" : "") +
      (isProtocols ? '<div class="proto-grid" id="proto-status"><div class="muted">读取协议服务状态…</div></div>' : "") +
      (isProtocols ? '<p class="small muted" id="proto-hint">开关会保存启用状态并启动/停止服务；端口、地址等参数修改请先保存配置，再点击“应用（重启已启用服务）”。</p>' : "") +
      '<form id="cfg-form"><div class="form-grid">' + form + "</div>" +
      (isSecurity ? '<div class="row" style="margin-top:10px"><label class="small">证书 PEM <input type="file" id="cfg-cert-file" accept=".pem,.crt"></label>' +
        '<label class="small">私钥 PEM <input type="file" id="cfg-key-file" accept=".pem,.key"></label>' +
        '<button class="btn" type="button" id="cfg-sec-upload">上传证书</button></div>' : "") +
      (isSecurity ? '<div class="net-policy" id="net-policy"><div class="row between"><h3>管理面 / 业务面隔离</h3>' +
        '<span class="badge" id="net-state">读取中</span></div>' +
        '<p class="muted small">应用后 INPUT 默认拒绝；新策略需在确认超时前点“保持新策略”，否则自动恢复旧规则。管理口 8443/SSH 仍按白名单放行。</p>' +
        '<div class="row"><button class="btn" type="button" id="net-preview">预览规则</button>' +
        '<button class="btn primary" type="button" id="net-apply">应用网络策略</button>' +
        '<button class="btn" type="button" id="net-confirm" hidden>保持新策略</button>' +
        '<button class="btn ghost" type="button" id="net-rollback" hidden>立即回滚</button></div>' +
        '<p class="small muted" id="net-countdown"></p><pre id="net-rules" class="log" hidden></pre></div>' : "") +
      '<p class="error-text" id="cfg-error"></p>' +
      ((isVpn || isSecurity) ? '<pre id="vpn-log" class="log" hidden></pre>' : "") +
      '<div class="row">' + actions + "</div></form></div>";

    $$("[data-eye]").forEach(function (btn) {
      btn.onclick = function () {
        var input = document.getElementById(btn.getAttribute("data-eye"));
        if (!input) return;
        var show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.textContent = show ? "隐藏" : "显示";
      };
    });

    async function saveOnly(quiet) {
      var formEl = $("#cfg-form");
      var got = collectFields(page.fields);
      if (got.errors.length) { showFieldErrors(formEl, got.errors); return null; }
      try {
        var check = await api("/api/config/validate", { method: "POST", body: { page: page.id, values: got.values } });
        if (!check.valid) { showFieldErrors(formEl, check.errors); $("#cfg-error").textContent = "校验未通过"; return null; }
        showFieldErrors(formEl, []);
        var saved = await api("/api/config/save", { method: "POST", body: { page: page.id, values: got.values } });
        state.cfg = (await api("/api/config")).config;
        $("#cfg-error").textContent = "";
        if (!quiet) toast("已保存，备份：" + (saved.backup || "-"), "ok");
        return saved;
      } catch (err) {
        if (err.fields && err.fields.length) showFieldErrors(formEl, err.fields);
        $("#cfg-error").textContent = err.message;
        return null;
      }
    }

    function showVpnLog(result) {
      var box = $("#vpn-log");
      if (!box) return;
      box.hidden = false;
      box.textContent = (result && result.output) || "(无输出)";
    }

    async function loadProtocolStatus() {
      try {
        var p = await api("/api/protocols");
        var ms = p.modbus_slave || {}, op = p.opcua || {}, mq = p.mqtt_cmd || {};
        var canToggle = roleOk(state.user.role, "engineer");
        function active(u) { return ((u && u.status) || {}).active === "active"; }
        function unitState(u) { return ((u && u.status) || {}).active || "unknown"; }
        function runBadge(u) {
          var a = unitState(u);
          return badge(a === "active" ? "ok" : (a === "failed" ? "bad" : "warn"),
            a === "active" ? "运行中" : (a === "failed" ? "启动失败" : "已停止"));
        }
        function cfgBadge(enabled) {
          return badge(enabled ? "ok" : "", enabled ? "配置启用" : "配置停用");
        }
        function switchHtml(unit, u) {
          if (!canToggle) return "";
          var on = active(u);
          return '<button type="button" class="proto-switch' + (on ? " on" : "") +
            '" role="switch" aria-checked="' + (on ? "true" : "false") +
            '" data-proto-unit="' + esc(unit) + '" data-proto-active="' + (on ? "1" : "0") +
            '" title="' + (on ? "停止服务" : "启动服务") + '"><span class="knob"></span><span class="switch-text">' +
            (on ? "服务已开启" : "服务已关闭") + "</span></button>";
        }
        function card(title, unit, u, enabled, body) {
          return '<div class="proto-card"><div class="row between"><h3>' + esc(title) + '</h3><div class="proto-actions">' +
            runBadge(u) + switchHtml(unit, u) + '</div></div>' + body +
            '<p class="small muted">服务状态：<strong>' + esc(serviceStateText(unitState(u))) + '</strong> · ' + cfgBadge(enabled) + "</p></div>";
        }
        var modbusBody = '<p class="small muted">' + esc((ms.host || "0.0.0.0") + ":" + (ms.port || 15020)) +
          " · 单元号 " + esc(ms.unit_id || 1) + " · 寄存器 " + esc((ms.registers || {}).count || 0) +
          " · 写入 " + (ms.allow_write ? "允许" : "拒绝") + '</p><p class="small muted">监听：' +
          badge(ms.listening ? "ok" : "warn", ms.listening ? "监听中" : "未监听") + "</p>";
        var opcBody = '<p class="small muted mono">' + esc(op.endpoint || "-") +
          '</p><p class="small muted">监听：' + badge(op.listening ? "ok" : "warn", op.listening ? "监听中" : "未监听") + "</p>";
        var mqttBody = '<p class="small muted mono">' + esc(mq.topic || "-") +
          '</p><p class="small muted">待处理命令 ' + ((mq.pending || []).length) + " 条</p>";
        $("#proto-status").innerHTML =
          card("Modbus TCP 从站", "gateway-modbus-slave", ms, ms.enabled, modbusBody) +
          card("OPC UA 服务", "gateway-opcua", op, op.enabled, opcBody) +
          card("MQTT 下行控制", "gateway-mqtt-cmd", mq, mq.enabled, mqttBody);
        var hint = $("#proto-hint");
        if (hint) {
          hint.innerHTML = "开关会保存启用状态并启动/停止服务；端口、地址等参数修改请先保存配置，再点击“应用（重启已启用服务）”。" +
            '如启用管理面/业务面隔离，还需在 <a href="#/config/security">安全与证书</a> 中放行对应端口（Modbus 15020 / OPC UA 4840），否则外部客户端可能无法连接。';
        }
        $$("#proto-status .proto-switch").forEach(function (btn) {
          btn.onclick = async function () {
            if (btn.disabled) return;
            var unit = btn.getAttribute("data-proto-unit");
            var wasOn = btn.getAttribute("data-proto-active") === "1";
            var wantOn = !wasOn;
            var label = btn.querySelector(".switch-text");
            btn.disabled = true;
            btn.classList.add("busy");
            if (label) label.textContent = "处理中…";
            try {
              var res = await api("/api/services/" + encodeURIComponent(unit) + (wantOn ? "/start" : "/stop"), { method: "POST", body: {} });
              await loadProtocolStatus();
              toast((res && res.warning) ? res.warning : (wantOn ? "服务已开启" : "服务已停止"), (res && res.warning) ? "err" : "ok");
            } catch (err) {
              await loadProtocolStatus();
              toast(err.message || "服务操作失败", "err");
            }
          };
        });
        return p;
      } catch (err) {
        $("#proto-status").innerHTML = '<p class="error-text">' + esc(err.message) + "</p>";
        return null;
      }
    }
    if (isProtocols) loadProtocolStatus();

    $("#cfg-reload").onclick = function () { renderGenericConfig(view, page); };
    $("#cfg-form").addEventListener("submit", async function (event) {
      event.preventDefault();
      var saved = await saveOnly(isProtocols);
      if (isSecurity) return;
      if (isProtocols) {
        if (saved) {
          await loadProtocolStatus();
          toast("配置已保存；参数修改请点击“应用（重启已启用服务）”生效", "ok");
        }
        return;
      }
      if (saved && saved.restart_units && saved.restart_units.length) {
        var apply = await api("/api/config/apply", { method: "POST", body: { units: saved.restart_units } });
        var bad = (apply.results || []).filter(function (r) { return !r.ok; });
        toast(bad.length ? "保存成功，但部分服务重启失败" : "已保存并应用", bad.length ? "err" : "ok");
      }
    });
    if (isSecurity) {
      $("#cfg-sec-apply").onclick = async function () {
        var saved = await saveOnly();
        if (!saved) return;
        if (!confirm("将生成本地证书、写入 MQTT TLS/ACL 并重启 Web/MQTT 相关服务，管理页可能短暂断开，继续？")) return;
        try {
          var res = await api("/api/security/apply", { method: "POST", body: { dry_run: false } });
          showVpnLog(res);
          toast("安全配置已应用", "ok");
        } catch (err) {
          showVpnLog((err.detail && err.detail.result) || {});
          $("#cfg-error").textContent = err.message;
        }
      };
      $("#cfg-sec-upload").onclick = async function () {
        var cf = $("#cfg-cert-file"), kf = $("#cfg-key-file");
        if (!cf.files.length || !kf.files.length) { $("#cfg-error").textContent = "请选择证书和私钥 PEM"; return; }
        try {
          var cp = await cf.files[0].text(), kp = await kf.files[0].text();
          var res = await api("/api/security/cert", { method: "POST", body: { action: "upload", cert_pem: cp, key_pem: kp } });
          showVpnLog(res);
          toast("证书已上传", "ok");
        } catch (err) { $("#cfg-error").textContent = err.message; }
      };
      $("#cfg-sec-gen").onclick = async function () {
        if (!confirm("将生成/覆盖 Web 自签证书并备份旧证书，继续？")) return;
        try {
          var res = await api("/api/security/cert", { method: "POST", body: { action: "generate", force: true } });
          showVpnLog(res);
          toast("Web 证书已生成", "ok");
        } catch (err) { $("#cfg-error").textContent = err.message; }
      };
      var netTimer = null;
      function netLog(result) {
        var box = $("#net-rules");
        if (!box) return;
        box.hidden = false;
        box.textContent = (result && result.rules) || JSON.stringify(result || {}, null, 2);
      }
      function stopNetTimer() {
        if (netTimer) { clearInterval(netTimer); netTimer = null; }
      }
      function startNetCountdown(expiresAt) {
        stopNetTimer();
        var el = $("#net-countdown");
        function tick() {
          var left = Math.max(0, Math.floor(expiresAt - Date.now() / 1000));
          if (el) el.textContent = left > 0
            ? "待确认：剩余 " + left + " 秒；超时后由独立 systemd 单元自动回滚。"
            : "确认窗口已过，系统应已自动回滚；请刷新状态。";
          if (left <= 0) {
            stopNetTimer();
            $("#net-confirm").hidden = true;
            $("#net-rollback").hidden = true;
          }
        }
        tick();
        netTimer = setInterval(tick, 1000);
      }
      async function loadNetworkPolicy() {
        try {
          var data = await api("/api/network");
          var p = (data && data.policy) || {};
          var badge = $("#net-state");
          if (badge) {
            badge.className = "badge " + (p.pending ? "warn" : (p.enabled ? "ok" : ""));
            badge.textContent = p.pending ? "待确认" : (p.enabled ? "已启用" : "未启用");
          }
          if (p.pending && p.pending.expires_at) {
            state.netToken = p.pending.token;
            $("#net-confirm").hidden = false;
            $("#net-rollback").hidden = false;
            startNetCountdown(p.pending.expires_at);
          } else {
            stopNetTimer();
            state.netToken = null;
            $("#net-confirm").hidden = true;
            $("#net-rollback").hidden = true;
            if ($("#net-countdown")) $("#net-countdown").textContent = p.rules_present
              ? "已持久化规则 SHA256：" + (p.rules_sha256 || "-") : "尚未应用隔离规则。";
          }
        } catch (err) {
          if ($("#net-state")) $("#net-state").textContent = "读取失败";
        }
      }
      $("#net-preview").onclick = async function () {
        try {
          var res = await api("/api/network/apply", { method: "POST", body: { dry_run: true } });
          netLog(res);
          toast("规则预览通过（未应用）", "ok");
        } catch (err) {
          netLog((err.detail && err.detail.result) || { error: err.message });
          $("#cfg-error").textContent = err.message;
        }
      };
      $("#net-apply").onclick = async function () {
        var saved = await saveOnly();
        if (!saved) return;
        if (!confirm("将立即替换防火墙规则，管理页可能短暂断开；120 秒内未确认会自动回滚。继续？")) return;
        try {
          var res = await api("/api/network/apply", { method: "POST", body: { dry_run: false } });
          state.netToken = res.commit_token;
          $("#net-confirm").hidden = false;
          $("#net-rollback").hidden = false;
          startNetCountdown(res.expires_at);
          netLog({ rules: "已应用 SHA256=" + res.sha256 + (res.scheduled ? "" : "（未调度自动回滚，请立即确认）") });
          toast("策略已应用，请在倒计时内确认", "warn");
        } catch (err) {
          netLog((err.detail && err.detail.result) || { error: err.message });
          $("#cfg-error").textContent = err.message;
        }
      };
      $("#net-confirm").onclick = async function () {
        try {
          var res = await api("/api/network/confirm", { method: "POST", body: { token: state.netToken || "" } });
          stopNetTimer();
          toast("新策略已确认并持久化", "ok");
          await loadNetworkPolicy();
        } catch (err) { $("#cfg-error").textContent = err.message; }
      };
      $("#net-rollback").onclick = async function () {
        if (!confirm("立即恢复上一份防火墙规则？")) return;
        try {
          await api("/api/network/rollback", { method: "POST", body: { token: state.netToken || "" } });
          stopNetTimer();
          toast("已回滚", "ok");
          await loadNetworkPolicy();
        } catch (err) { $("#cfg-error").textContent = err.message; }
      };
      loadNetworkPolicy();
    }
    if (isVpn) {
      $("#cfg-vpn-dry").onclick = async function () {
        try {
          var res = await api("/api/vpn/apply", { method: "POST", body: { dry_run: true } });
          showVpnLog(res);
          toast("预览完成（使用已保存配置）", "ok");
        } catch (err) {
          showVpnLog((err.detail && err.detail.result) || {});
          $("#cfg-error").textContent = err.message;
        }
      };
      $("#cfg-vpn-apply").onclick = async function () {
        var saved = await saveOnly();
        if (!saved) return;
        if (!confirm("将按当前参数重建 IPsec 配置并重载 strongSwan，现有隧道会短暂中断，继续？")) return;
        try {
          var res = await api("/api/vpn/apply", { method: "POST", body: { dry_run: false } });
          showVpnLog(res);
          toast("隧道已重建", "ok");
        } catch (err) {
          showVpnLog((err.detail && err.detail.result) || {});
          $("#cfg-error").textContent = err.message;
        }
      };
    }
    if ($("#cfg-apply")) $("#cfg-apply").onclick = async function () {
      try {
        var units = page.restart_units || [];
        if (isProtocols) {
          var enabledPath = {"gateway-modbus-slave": "protocols.modbus_slave.enabled",
                             "gateway-opcua": "protocols.opcua.enabled",
                             "gateway-mqtt-cmd": "protocols.mqtt_cmd.enabled"};
          units = units.filter(function (u) { return !!getPath(state.cfg || {}, enabledPath[u]); });
          if (!units.length) {
            toast("当前没有已启用的协议服务需要重启；如修改了参数请先保存配置", "ok");
            return;
          }
        }
        var res = await api("/api/config/apply", { method: "POST", body: { units: units } });
        var bad = (res.results || []).filter(function (r) { return !r.ok; });
        if (isProtocols) await loadProtocolStatus();
        toast(bad.length ? "部分重启失败：" + bad.map(function (b) { return unitLabel(b.unit); }).join("、") :
          (isProtocols ? "已应用，重启启用的协议服务" : "服务已重启"), bad.length ? "err" : "ok");
      } catch (err) { toast(err.message, "err"); }
    };
  }

  function vpnAuthName(auth) {
    return auth === "psk" ? "PSK" : (auth === "cert" ? "证书" : "EAP-AKA");
  }
  function vpnModeName(mode) {
    return mode === "responder" ? "接受对端连入" : (mode === "both" ? "双向（both）" : "主动连对端");
  }
  function vpnCertLine(name, info) {
    if (!info || !info.present) {
      return '<div class="vpn-cert-item"><span class="muted">' + esc(name) + '</span><span class="badge warn">未配置</span></div>';
    }
    var detail = info.subject || info.mode || "";
    var fp = info.fingerprint ? String(info.fingerprint).slice(0, 23) + "…" : "";
    return '<div class="vpn-cert-item"><span class="muted">' + esc(name) + '</span>' +
      '<span><span class="badge ok">已配置</span> <span class="mono small">' + esc(detail) + '</span></span>' +
      (fp ? '<div class="hint mono">' + esc(fp) + '</div>' : "") + '</div>';
  }

  async function renderVpnConfig(view, page) {
    var data = await api("/api/vpn");
    var cfgData = await api("/api/config");
    state.cfg = cfgData.config;
    var fullCfg = cfgData.config;
    var cfg = fullCfg.vpn || {};
    var certs = data.certs || {};
    var applied = data.applied || {};
    var draft = {};
    page.fields.forEach(function (f) {
      var v = getPath(fullCfg, f.path);
      if ((v === undefined || v === null || v === "") && f.default !== undefined && f.type !== "secret") {
        v = f.default;
      }
      draft[f.path] = v === undefined || v === null ? "" : v;
    });
    draft["vpn.auth"] = draft["vpn.auth"] || "eap-aka";
    draft["vpn.mode"] = draft["vpn.mode"] || "initiator";
    if (draft["vpn.auth"] === "eap-aka") draft["vpn.mode"] = "initiator";

    function field(path) {
      return (page.fields || []).filter(function (f) { return f.path === path; })[0];
    }
    function value(path) {
      var v = draft[path];
      if ((v === undefined || v === null || v === "") && field(path) && field(path).default !== undefined) {
        v = field(path).default;
      }
      return v;
    }
    function renderFields(paths) {
      return paths.map(function (path) {
        var f = field(path);
        return f ? fieldHtml(f, value(path)) : "";
      }).join("");
    }
    function readForm() {
      page.fields.forEach(function (f) {
        var el = document.querySelector('[data-path="' + f.path.replace(/"/g, '\\"') + '"]');
        if (!el) return;
        if (f.type === "bool") draft[f.path] = !!el.checked;
        else if (f.type === "int" || f.type === "float") draft[f.path] = el.value;
        else draft[f.path] = el.value;
      });
      draft["vpn.auth"] = draft["vpn.auth"] || "eap-aka";
      var modeEl = document.querySelector('[data-path="vpn.mode"]');
      if (modeEl) draft["vpn.mode"] = modeEl.value;
    }
    function certsHtml() {
      return '<div class="vpn-certs"><div>' +
        vpnCertLine("本端证书", certs.local) +
        vpnCertLine("本端私钥", certs.key) +
        vpnCertLine("CA 证书", certs.ca) + '</div>' +
        '<div class="vpn-cert-actions">' +
        '<select id="vpn-cert-kind"><option value="local">本端证书</option><option value="key">本端私钥</option><option value="ca">CA 证书</option></select>' +
        '<input type="file" id="vpn-cert-file" accept=".pem,.crt,.key,.cer">' +
        '<button type="button" class="btn small" id="vpn-cert-upload">上传</button>' +
        '<button type="button" class="btn small ghost" id="vpn-cert-generate">板端生成</button>' +
        '</div><p class="hint">PEM 格式；私钥只落盘，不回显。生成会覆盖已有证书，演示环境可直接用。</p></div>';
    }
    function draw() {
      var auth = draft["vpn.auth"];
      var mode = draft["vpn.mode"];
      if (auth === "eap-aka") mode = "initiator";
      var configured = vpnAuthName(auth) + " / " + vpnModeName(mode);
      var appliedText = applied.auth ? vpnAuthName(applied.auth) + " / " + vpnModeName(applied.mode) : configured + "（当前配置）";
      var appliedLabel = applied.auth ? "当前生效" : "当前配置";
      var pending = applied.auth && (applied.auth !== auth || applied.mode !== mode);
      var authButtons = ["eap-aka", "psk", "cert"].map(function (a) {
        return '<button type="button" class="btn small' + (a === auth ? " primary" : "") +
          '" data-vpn-auth="' + a + '">' + vpnAuthName(a) + "</button>";
      }).join("");
      var common = renderFields(["vpn.enabled", "vpn.remote_gw", "vpn.local_id", "vpn.remote_id",
        "vpn.remote_net", "vpn.vendor", "vpn.ike_proposal", "vpn.esp_proposal"]);
      var specific = "";
      if (auth === "eap-aka") {
        specific = renderFields(["vpn.aka_k", "vpn.aka_opc", "vpn.eap_id"]);
      } else if (auth === "psk") {
        specific = renderFields(["vpn.psk"]);
      } else {
        specific = certsHtml() + '<div class="form-grid">' + renderFields(["vpn.pool_cidr"]) + "</div>";
      }
      var advanced = renderFields(["vpn.local_net", "vpn.status_cmd", "vpn.status_timeout", "vpn.status_interval"]);
      view.innerHTML = '<div class="card"><div class="row between"><h2>' + esc(page.title) +
        '</h2><span class="muted small mono">' + esc(page.section || "") + "</span></div>" +
        '<p class="muted small">' + esc(page.desc || "") + "</p>" +
        '<div class="vpn-status">' +
        '<div><span class="muted">' + appliedLabel + '</span> <span class="badge ' + (applied.auth ? "ok" : "muted") + '">' + esc(appliedText) + "</span></div>" +
        '<div><span class="muted">页面配置</span> <span class="badge ' + (pending ? "warn" : "ok") + '">' + esc(configured) +
        (pending ? " · 待切换" : "") + "</span></div></div>" +
        '<div class="vpn-auth"><span class="muted">认证方式</span><div class="seg">' + authButtons + "</div></div>" +
        '<div class="form-grid">' + common + "</div>" +
        '<div class="vpn-auth-block">' + specific + "</div>" +
        '<div class="form-grid">' + renderFields(["vpn.mode"]) + "</div>" +
        '<details class="advanced"><summary>高级参数</summary><div class="form-grid">' + advanced + "</div></details>" +
        '<p class="error-text" id="cfg-error"></p>' +
        '<pre id="vpn-log" class="log" hidden></pre>' +
        '<div class="row"><button class="btn" type="button" id="vpn-save">仅保存</button>' +
        '<button class="btn primary" type="button" id="vpn-apply">保存并切换</button>' +
        '<button class="btn" type="button" id="vpn-dry">预览命令</button>' +
        '<button class="btn ghost" type="button" id="vpn-reload">重新加载</button></div></div>';

      $$("[data-vpn-auth]").forEach(function (btn) {
        btn.onclick = function () {
          readForm();
          draft["vpn.auth"] = btn.getAttribute("data-vpn-auth");
          if (draft["vpn.auth"] === "eap-aka") draft["vpn.mode"] = "initiator";
          draw();
        };
      });
      function showLog(result) {
        var box = $("#vpn-log");
        if (!box) return;
        box.hidden = false;
        box.textContent = (result && result.output) || "(无输出)";
      }
      async function saveVpn() {
        readForm();
        var got = { values: {}, errors: [] };
        page.fields.forEach(function (f) {
          var v = draft[f.path];
          if (f.type === "int" || f.type === "float") {
            if (v === "" || isNaN(Number(v))) { got.errors.push({ field: f.path, message: "必须是数字" }); return; }
            v = Number(v);
          }
          got.values[f.path] = v;
        });
        var formEl = $("#cfg-form") || view;
        if (got.errors.length) { showFieldErrors(formEl, got.errors); return null; }
        try {
          var check = await api("/api/config/validate", { method: "POST", body: { page: page.id, values: got.values } });
          if (!check.valid) { showFieldErrors(formEl, check.errors); $("#cfg-error").textContent = "校验未通过"; return null; }
          showFieldErrors(formEl, []);
          var saved = await api("/api/config/save", { method: "POST", body: { page: page.id, values: got.values } });
          toast("已保存，备份：" + (saved.backup || "-"), "ok");
          return saved;
        } catch (err) {
          if (err.fields && err.fields.length) showFieldErrors(formEl, err.fields);
          $("#cfg-error").textContent = err.message;
          return null;
        }
      }
      $("#vpn-reload").onclick = function () { renderVpnConfig(view, page); };
      $("#vpn-save").onclick = async function () { await saveVpn(); };
      $("#vpn-dry").onclick = async function () {
        try {
          var res = await api("/api/vpn/apply", { method: "POST", body: { dry_run: true } });
          showLog(res);
          toast("预览完成（使用已保存配置）", "ok");
        } catch (err) {
          showLog((err.detail && err.detail.result) || {});
          $("#cfg-error").textContent = err.message;
        }
      };
      $("#vpn-apply").onclick = async function () {
        var saved = await saveVpn();
        if (!saved) return;
        if (!confirm("将切换到 " + vpnAuthName(draft["vpn.auth"]) + " / " + vpnModeName(draft["vpn.mode"]) +
          "，现有隧道会短暂中断；失败会自动回滚。继续？")) return;
        try {
          var res = await api("/api/vpn/apply", { method: "POST", body: { dry_run: false } });
          showLog(res);
          toast("已切换为 " + vpnAuthName(res.active_auth) + " / " + vpnModeName(res.active_mode), "ok");
          setTimeout(function () { renderVpnConfig(view, page); }, 600);
        } catch (err) {
          showLog((err.detail && err.detail.result) || {});
          $("#cfg-error").textContent = err.message;
        }
      };
      var modeEl = document.querySelector('[data-path="vpn.mode"]');
      if (modeEl && auth === "eap-aka") modeEl.disabled = true;
      if ($("#vpn-cert-upload")) {
        $("#vpn-cert-upload").onclick = function () {
          var file = $("#vpn-cert-file").files[0];
          if (!file) { toast("请选择 PEM 文件", "err"); return; }
          var reader = new FileReader();
          reader.onload = async function () {
            try {
              var res = await api("/api/vpn/certs", { method: "POST", body: {
                action: "upload", kind: $("#vpn-cert-kind").value, pem: String(reader.result || "") } });
              certs = (res && res.certs) || certs;
              toast("证书已保存", "ok");
              draw();
            } catch (err) { toast(err.message, "err"); }
          };
          reader.readAsText(file);
        };
        $("#vpn-cert-generate").onclick = async function () {
          if (!confirm("板端生成会覆盖已有证书/私钥（现场请先备份）。继续？")) return;
          try {
            var res = await api("/api/vpn/certs", { method: "POST", body: { action: "generate", force: true } });
            certs = (res && res.cert) || certs;
            toast("证书已生成", "ok");
            draw();
          } catch (err) { toast(err.message, "err"); }
        };
      }
    }
    draw();
  }

  async function renderSlavesConfig(view, page) {
    var cfgData = await api("/api/config");
    state.cfg = cfgData.config;
    var modbus = cfgData.config.modbus || {};
    var list = (modbus.slaves && modbus.slaves.length) ? modbus.slaves : [{
      id: "slave-1", name: "主从机", mode: modbus.mode || "tcp", host: modbus.host || "127.0.0.1",
      port: modbus.port || 502, device: modbus.device || "/dev/ttyS3",
      baudrate: modbus.baudrate || 9600, unit_id: modbus.unit_id || 255, enabled: true
    }];
    state.slavesDraft = JSON.parse(JSON.stringify(list));

    function pointOf(regs, key) {
      var raw = regs && regs[key];
      var fallback = key === "temperature" ? 0 : key === "pressure" ? 1 : 10;
      if (raw && typeof raw === "object") return Object.assign({}, raw);
      return {
        address: typeof raw === "number" ? raw : fallback,
        function: key === "control" ? 6 : 3,
        read_function: key === "control" ? 3 : undefined,
        type: "uint16", order: "ABCD",
        scale: key === "control" ? 1 : 0.1, offset: 0,
        decimals: key === "control" ? 0 : 1,
        unit: key === "temperature" ? "℃" : key === "pressure" ? "kPa" : ""
      };
    }
    function mapField(i, key, field, label, inner) {
      return '<label class="field"><span>' + esc(label) + "</span>" + inner
        .replace(/__I__/g, String(i)).replace(/__K__/g, key).replace(/__F__/g, field) +
        "</label>";
    }
    function mapCard(i, key, title) {
      var s = pointOf(state.slavesDraft[i].regs, key);
      var isControl = key === "control";
      var funcs = isControl
        ? [[5, "05 线圈"], [6, "06 单寄存器"], [16, "16 多寄存器"]]
        : [[3, "03 保持寄存器"], [4, "04 输入寄存器"]];
      var fn = '<select class="input" data-map-i="__I__" data-map-key="__K__" data-map-f="function">' +
        funcs.map(function (p) {
          return '<option value="' + p[0] + '"' + (Number(s.function) === p[0] ? " selected" : "") + ">" + p[1] + "</option>";
        }).join("") + "</select>";
      var rd = isControl
        ? mapField(i, key, "read_function", "回读功能码",
          '<select class="input" data-map-i="__I__" data-map-key="__K__" data-map-f="read_function">' +
          [[3, "03 保持寄存器"], [1, "01 线圈"]].map(function (p) {
            return '<option value="' + p[0] + '"' + (Number(s.read_function || (Number(s.function) === 5 ? 1 : 3)) === p[0] ? " selected" : "") + ">" + p[1] + "</option>";
          }).join("") + "</select>")
        : "";
      var type = '<select class="input" data-map-i="__I__" data-map-key="__K__" data-map-f="type">' +
        ["uint16", "int16", "uint32", "int32", "float32"].map(function (t) {
          return '<option value="' + t + '"' + (s.type === t ? " selected" : "") + ">" + t + "</option>";
        }).join("") + "</select>";
      var order = '<select class="input" data-map-i="__I__" data-map-key="__K__" data-map-f="order">' +
        ["ABCD", "CDAB", "BADC", "DCBA"].map(function (o) {
          return '<option value="' + o + '"' + ((s.order || "ABCD") === o ? " selected" : "") + ">" + o + "</option>";
        }).join("") + "</select>";
      var addr = '<input class="input" type="number" min="0" max="65535" data-map-i="__I__" data-map-key="__K__" data-map-f="address" value="' + esc(s.address) + '">';
      var scale = '<input class="input" type="number" step="any" data-map-i="__I__" data-map-key="__K__" data-map-f="scale" value="' + esc(s.scale) + '">';
      var offset = '<input class="input" type="number" step="any" data-map-i="__I__" data-map-key="__K__" data-map-f="offset" value="' + esc(s.offset) + '">';
      var dec = '<input class="input" type="number" min="0" max="4" data-map-i="__I__" data-map-key="__K__" data-map-f="decimals" value="' + esc(s.decimals) + '">';
      var unit = '<input class="input" data-map-i="__I__" data-map-key="__K__" data-map-f="unit" value="' + esc(s.unit || "") + '">';
      return '<div class="map-card"><h4>' + esc(title) + "</h4><div class=\"form-grid\">" +
        mapField(i, key, "function", isControl ? "写入功能码" : "读功能码", fn) +
        rd +
        mapField(i, key, "address", "寄存器地址", addr) +
        mapField(i, key, "type", "数据类型", type) +
        mapField(i, key, "order", "字节/字序", order) +
        mapField(i, key, "scale", "scale", scale) +
        mapField(i, key, "offset", "offset", offset) +
        mapField(i, key, "decimals", "小数位", dec) +
        mapField(i, key, "unit", "单位", unit) +
        "</div></div>";
    }
    function mapRow(i) {
      return '<tr class="map-row" data-map-row="' + i + '" hidden><td colspan="8">' +
        '<div class="map-grid">' + mapCard(i, "temperature", "温度") +
        mapCard(i, "pressure", "压力") + mapCard(i, "control", "控制输出") + "</div>" +
        '<p class="hint">工程量 = raw × scale + offset。旧整数写法会自动展开为 03/uint16/scale 0.1（控制为 06/scale 1）。</p></td></tr>';
    }

    view.innerHTML = '<div class="card"><h2>从机管理</h2>' +
      '<p class="muted small">单从机配置由「采集轮询」页维护；此处用于多从机列表。未填 slaves 时系统按单从机运行。</p>' +
      '<div id="slaves-editor"></div><p class="error-text" id="cfg-error"></p>' +
      '<div class="row"><button class="btn primary" id="slaves-save">校验并保存</button>' +
      '<button class="btn" id="slaves-add">添加从机</button>' +
      '<button class="btn ghost" id="slaves-reset">重新加载</button></div></div>';
    var topicPrefix = ((cfgData.config.mqtt || {}).topic_prefix || "gateway/rk3588").replace(/\/+$/, "");
    function collect() {
      $$("#slaves-editor [data-s]").forEach(function (el) {
        var i = Number(el.getAttribute("data-i")), key = el.getAttribute("data-s");
        if (!state.slavesDraft[i]) return;
        if (key === "enabled") state.slavesDraft[i][key] = el.checked;
        else if (key === "port" || key === "baudrate" || key === "unit_id") state.slavesDraft[i][key] = Number(el.value);
        else state.slavesDraft[i][key] = el.value;
      });
    }
    function collectMaps() {
      $$("#slaves-editor [data-map-i]").forEach(function (el) {
        var i = Number(el.getAttribute("data-map-i")), key = el.getAttribute("data-map-key");
        var f = el.getAttribute("data-map-f"), s = state.slavesDraft[i];
        if (!s || s.mode === "mqtt") return;
        s.regs = s.regs || {};
        var spec = pointOf(s.regs, key);
        if (f === "function" || f === "read_function" || f === "address" || f === "decimals") spec[f] = Number(el.value);
        else if (f === "scale" || f === "offset") spec[f] = Number(el.value);
        else spec[f] = el.value;
        delete spec.span;
        s.regs[key] = spec;
      });
      state.slavesDraft.forEach(function (s) {
        if (s.mode === "mqtt") { delete s.regs; return; }
        if (!s.regs || !s.regs.temperature || !s.regs.pressure) {
          s.regs = s.regs || {};
          if (!s.regs.temperature) s.regs.temperature = pointOf(s.regs, "temperature");
          if (!s.regs.pressure) s.regs.pressure = pointOf(s.regs, "pressure");
        }
      });
    }
    function draw() {
      var host = '<div class="table-wrap"><table><thead><tr><th>ID</th><th>名称</th><th>模式</th><th>地址/端口</th><th>串口/波特率</th><th class="num">单元号</th><th>启用</th><th></th></tr></thead><tbody>';
      state.slavesDraft.forEach(function (s, i) {
        var isMqtt = s.mode === "mqtt";
        var topic = topicPrefix + "/slave/" + (s.id || "slave-N") + "/telemetry";
        host += "<tr>" +
          '<td><input class="input" data-s="id" data-i="' + i + '" value="' + esc(s.id) + '"></td>' +
          '<td><input class="input" data-s="name" data-i="' + i + '" value="' + esc(s.name) + '"></td>' +
          '<td><select class="input" data-s="mode" data-i="' + i + '"><option value="tcp"' + (s.mode === "tcp" ? " selected" : "") + ">tcp</option><option value=\"rtu\"" + (s.mode === "rtu" ? " selected" : "") + ">rtu</option><option value=\"mqtt\"" + (isMqtt ? " selected" : "") + ">mqtt</option></select></td>" +
          (isMqtt
            ? '<td colspan="3"><div class="muted small">MQTT 上报 · 主题 <span class="mono">' + esc(topic) + '</span></div></td>'
            : '<td class="row"><input class="input" style="min-width:120px" data-s="host" data-i="' + i + '" value="' + esc(s.host || "") + '" placeholder="host"><input class="input" style="width:88px" type="number" data-s="port" data-i="' + i + '" value="' + esc(s.port || 502) + '"></td>' +
              '<td class="row"><input class="input" style="min-width:110px" data-s="device" data-i="' + i + '" value="' + esc(s.device || "") + '" placeholder="/dev/ttyS3"><input class="input" style="width:92px" type="number" data-s="baudrate" data-i="' + i + '" value="' + esc(s.baudrate || 9600) + '"></td>' +
              '<td><input class="input" style="width:80px" type="number" data-s="unit_id" data-i="' + i + '" value="' + esc(s.unit_id) + '"></td>') +
          '<td><input type="checkbox" data-s="enabled" data-i="' + i + '"' + (s.enabled ? " checked" : "") + "></td>" +
          '<td><button class="btn small ghost" data-map-toggle="' + i + '"' + (isMqtt ? " hidden" : "") + ">映射</button>" +
          '<button class="btn small danger" data-del="' + i + '">删除</button></td></tr>' +
          (isMqtt ? "" : mapRow(i));
      });
      host += "</tbody></table></div>";
      $("#slaves-editor").innerHTML = state.slavesDraft.length ? host : '<div class="empty">还没有多从机条目；保存空列表会退回单从机模式。</div>';
      $$("#slaves-editor [data-del]").forEach(function (btn) {
        btn.onclick = function () { collect(); state.slavesDraft.splice(Number(btn.getAttribute("data-del")), 1); draw(); };
      });
      $$("#slaves-editor [data-map-toggle]").forEach(function (btn) {
        btn.onclick = function () {
          var row = document.querySelector('[data-map-row="' + btn.getAttribute("data-map-toggle") + '"]');
          if (!row) return;
          row.hidden = !row.hidden;
          btn.textContent = row.hidden ? "映射" : "收起";
        };
      });
      $$("#slaves-editor [data-s=mode]").forEach(function (el) {
        el.onchange = function () { collect(); var i = Number(el.getAttribute("data-i")); state.slavesDraft[i].mode = el.value; draw(); };
      });
    }
    draw();
    $("#slaves-add").onclick = function () {
      var n = state.slavesDraft.length + 1;
      state.slavesDraft.push({ id: "slave-" + n, name: "从机 " + n, mode: "tcp", host: "127.0.0.1", port: 5020 + n, unit_id: 1, enabled: true });
      draw();
    };
    $("#slaves-reset").onclick = function () { renderSlavesConfig(view, page); };
    $("#slaves-save").onclick = async function () {
      collect(); collectMaps();
      try {
        var check = await api("/api/config/validate", { method: "POST", body: { page: "slaves", values: { slaves: state.slavesDraft } } });
        if (!check.valid) { $("#cfg-error").textContent = check.errors.map(function (e) { return e.message; }).join("；"); return; }
        var saved = await api("/api/config/save", { method: "POST", body: { page: "slaves", values: { slaves: check.clean.slaves } } });
        $("#cfg-error").textContent = "";
        toast("从机配置已保存：" + (saved.backup || ""), "ok");
        var apply = await api("/api/config/apply", { method: "POST", body: { units: saved.restart_units || ["gateway-control", "gateway-mqtt-ingest"] } });
        var bad = (apply.results || []).filter(function (r) { return !r.ok; });
        if (bad.length) toast("保存成功，但服务重启失败：" + bad.map(function (r) { return unitLabel(r.unit); }).join("、"), "err");
      } catch (err) { $("#cfg-error").textContent = err.message; }
    };
  }

  async function renderRules(view, page) {
    var cfgData = await api("/api/config");
    state.cfg = cfgData.config;
    state.rulesDraft = JSON.parse(JSON.stringify(cfgData.config.rules || []));
    view.innerHTML = '<div class="card"><h2>规则与报警</h2>' +
      '<p class="muted small">阈值规则读取 temperature/pressure 寄存器（原始值 ÷10）；连续 NG 规则使用检测流水。</p>' +
      '<div id="rules-editor"></div><p class="error-text" id="cfg-error"></p>' +
      '<div class="row"><button class="btn primary" id="rules-save">校验并保存</button>' +
      '<button class="btn" id="rules-add">添加规则</button>' +
      '<button class="btn ghost" id="rules-reset">重新加载</button></div></div>';
    function draw() {
      var html = '<div class="table-wrap"><table><thead><tr><th>名称</th><th>类型</th><th>寄存器</th><th>比较</th><th>阈值</th><th>窗口</th><th>控制等级</th><th>严重度</th><th></th></tr></thead><tbody>';
      state.rulesDraft.forEach(function (r, i) {
        var lv = ruleLevel(r.level), sev = ruleSeverity(r.level, r.severity);
        html += "<tr>" +
          '<td><input class="input" data-r="name" data-i="' + i + '" value="' + esc(r.name) + '"></td>' +
          '<td><select class="input" data-r="type" data-i="' + i + '"><option value="threshold"' + (r.type === "threshold" ? " selected" : "") + ">阈值</option><option value=\"ng_consecutive\"" + (r.type === "ng_consecutive" ? " selected" : "") + ">连续 NG</option></select></td>" +
          '<td><select class="input" data-r="register" data-i="' + i + '"><option value="temperature"' + (r.register === "temperature" ? " selected" : "") + ">temperature</option><option value=\"pressure\"" + (r.register === "pressure" ? " selected" : "") + ">pressure</option></select></td>" +
          '<td><select class="input" data-r="op" data-i="' + i + '">' + [">", ">=", "<", "<=", "=="].map(function (op) { return '<option value="' + esc(op) + '"' + (r.op === op ? " selected" : "") + ">" + esc(op) + "</option>"; }).join("") + "</select></td>" +
          '<td><input class="input" style="width:100px" type="number" step="any" data-r="value" data-i="' + i + '" value="' + esc(r.value === undefined ? "" : r.value) + '"></td>' +
          '<td><input class="input" style="width:90px" type="number" data-r="window" data-i="' + i + '" value="' + esc(r.window === undefined ? "" : r.window) + '"></td>' +
          '<td><select class="input" data-r="level" data-i="' + i + '"><option value="1"' + (lv === 1 ? " selected" : "") + '>报警</option><option value="2"' + (lv === 2 ? " selected" : "") + '>停机</option></select></td>' +
          '<td><select class="input" data-r="severity" data-i="' + i + '">' + [[1, "低（蓝）"], [2, "中（黄）"], [3, "高（红）"]].map(function (p) { return '<option value="' + p[0] + '"' + (sev === p[0] ? " selected" : "") + ">" + p[1] + "</option>"; }).join("") + "</select></td>" +
          '<td><button class="btn small danger" data-del="' + i + '">删除</button></td></tr>';
      });
      html += "</tbody></table></div>";
      $("#rules-editor").innerHTML = state.rulesDraft.length ? html : '<div class="empty">还没有规则</div>';
      $$("#rules-editor [data-del]").forEach(function (btn) {
        btn.onclick = function () { state.rulesDraft.splice(Number(btn.getAttribute("data-del")), 1); draw(); };
      });
    }
    draw();
    $("#rules-add").onclick = function () {
      state.rulesDraft.push({ name: "新规则", type: "threshold", register: "temperature", op: ">", value: 60, level: 1, severity: "medium" });
      draw();
    };
    $("#rules-reset").onclick = function () { renderRules(view, page); };
    $("#rules-save").onclick = async function () {
      $$("#rules-editor [data-r]").forEach(function (el) {
        var i = Number(el.getAttribute("data-i")), key = el.getAttribute("data-r");
        if (!state.rulesDraft[i]) return;
        if (key === "value" || key === "window") state.rulesDraft[i][key] = el.value === "" ? undefined : Number(el.value);
        else state.rulesDraft[i][key] = el.value;
      });
      state.rulesDraft.forEach(function (r) {
        r.level = ruleLevel(r.level);
        r.severity = severityName(ruleSeverity(r.level, r.severity));
      });
      try {
        var check = await api("/api/config/validate", { method: "POST", body: { page: "rules", values: { rules: state.rulesDraft } } });
        if (!check.valid) { $("#cfg-error").textContent = check.errors.map(function (e) { return e.message; }).join("；"); return; }
        var saved = await api("/api/config/save", { method: "POST", body: { page: "rules", values: { rules: check.clean.rules } } });
        $("#cfg-error").textContent = "";
        toast("规则已保存：" + (saved.backup || ""), "ok");
        await api("/api/config/apply", { method: "POST", body: { units: ["gateway-control"] } });
      } catch (err) { $("#cfg-error").textContent = err.message; }
    };
  }

  async function renderUsers(view) {
    var data = await api("/api/users");
    var rows = (data.items || []).map(function (u) {
      return "<tr><td class=\"mono\">" + esc(u.username) + "</td><td>" + esc(u.display_name || "—") +
        "</td><td>" + esc(u.role) + "</td><td>" + (u.disabled ? badge("bad", "禁用") : badge("ok", "启用")) +
        "</td><td>" + (u.must_change_password ? badge("warn", "待改密") : "—") +
        "</td><td class=\"num\">" + esc(u.failed_attempts || 0) + "</td><td>" + timeText(u.last_login_at) + "</td>" +
        '<td class="row"><select class="input" style="width:110px" data-role="' + esc(u.username) + '">' +
        ["admin", "engineer", "viewer"].map(function (r) { return '<option value="' + r + '"' + (u.role === r ? " selected" : "") + ">" + r + "</option>"; }).join("") +
        "</select>" +
        '<button class="btn small" data-update="' + esc(u.username) + '">保存角色</button>' +
        '<button class="btn small ghost" data-reset="' + esc(u.username) + '">重置密码</button>' +
        '<button class="btn small danger" data-del="' + esc(u.username) + '">删除</button></td></tr>';
    }).join("");
    view.innerHTML = '<div class="card"><h2>用户与权限</h2>' +
      '<div class="table-wrap"><table><thead><tr><th>用户名</th><th>显示名</th><th>角色</th><th>状态</th><th>待改密</th><th class="num">失败次数</th><th>最后登录</th><th>操作</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="8" class="empty">暂无用户</td></tr>') + "</tbody></table></div></div>" +
      '<div class="card"><h3>新建用户</h3><form id="user-form" class="inline-form">' +
      '<label class="field"><span>用户名</span><input name="username" required minlength="3"></label>' +
      '<label class="field"><span>显示名</span><input name="display_name"></label>' +
      '<label class="field"><span>初始密码</span><input name="password" type="password" required minlength="8"></label>' +
      '<label class="field"><span>角色</span><select name="role"><option value="viewer">viewer</option><option value="engineer">engineer</option><option value="admin">admin</option></select></label>' +
      '<button class="btn primary" type="submit">创建</button></form><p class="error-text" id="user-error"></p></div>';

    $$("[data-update]").forEach(function (btn) {
      btn.onclick = async function () {
        var name = btn.getAttribute("data-update");
        var role = document.querySelector('[data-role="' + name + '"]').value;
        try { await api("/api/users/" + encodeURIComponent(name), { method: "PUT", body: { role: role } }); toast("已更新 " + name, "ok"); renderUsers(view); }
        catch (err) { toast(err.message, "err"); }
      };
    });
    $$("[data-reset]").forEach(function (btn) {
      btn.onclick = async function () {
        var name = btn.getAttribute("data-reset");
        var pw = prompt("输入 " + name + " 的新初始密码（至少 8 位）");
        if (!pw) return;
        try { await api("/api/users/" + encodeURIComponent(name) + "/reset-password", { method: "POST", body: { new_password: pw } }); toast("已重置", "ok"); }
        catch (err) { toast(err.message, "err"); }
      };
    });
    $$("[data-del]").forEach(function (btn) {
      btn.onclick = async function () {
        var name = btn.getAttribute("data-del");
        if (!confirm("删除用户 " + name + "？此操作不可撤销。")) return;
        try { await api("/api/users/" + encodeURIComponent(name), { method: "DELETE" }); toast("已删除", "ok"); renderUsers(view); }
        catch (err) { toast(err.message, "err"); }
      };
    });
    $("#user-form").addEventListener("submit", async function (event) {
      event.preventDefault();
      var form = event.target;
      try {
        await api("/api/users", { method: "POST", body: {
          username: form.username.value.trim(), display_name: form.display_name.value,
          password: form.password.value, role: form.role.value } });
        toast("用户已创建", "ok"); renderUsers(view);
      } catch (err) { $("#user-error").textContent = err.message; }
    });
  }

  async function renderBackup(view) {
    var data = await api("/api/config/backups");
    var rows = (data.items || []).map(function (b) {
      return "<tr><td class=\"mono\">" + esc(b.file) + "</td><td class=\"num\">" + bytes(b.bytes) +
        "</td><td>" + esc(b.mtime) + '</td><td><button class="btn small" data-restore="' + esc(b.file) + '">恢复此备份</button></td></tr>';
    }).join("");
    view.innerHTML = '<div class="card"><h2>配置备份</h2>' +
      '<p class="muted small">保存配置时自动生成备份，目录 <span class="mono">' + esc(data.dir || "/etc/gateway/backups") + "</span>。</p>" +
      '<div class="table-wrap"><table><thead><tr><th>文件</th><th class="num">大小</th><th>时间</th><th>操作</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="4" class="empty">暂无备份</td></tr>') + "</tbody></table></div></div>";
    $$("[data-restore]").forEach(function (btn) {
      btn.onclick = async function () {
        var name = btn.getAttribute("data-restore");
        if (!confirm("用 " + name + " 覆盖当前配置？当前配置会先自动备份。")) return;
        try {
          var res = await api("/api/config/restore", { method: "POST", body: { file: name } });
          toast("已恢复：" + name, "ok");
          if (res.restart_units) await api("/api/config/apply", { method: "POST", body: { units: res.restart_units } });
        } catch (err) { toast(err.message, "err"); }
      };
    });
  }

  async function renderSystemConfig(view) {
    var info = await api("/api/system");
    var tz = info.timezone || "UTC";
    view.innerHTML = '<div class="card"><h2>系统设置</h2>' +
      '<p class="muted small">主机 ' + esc(info.hostname) + " · " + esc(info.kernel) + " · 当前时区 " + esc(tz) + "</p>" +
      '<div class="form-grid">' +
      '<form id="host-form"><h3>主机名</h3><label class="field"><span>hostname</span><input name="hostname" value="' + esc(info.hostname) + '"></label><button class="btn" type="submit">修改主机名</button></form>' +
      '<form id="tz-form"><h3>时区</h3><label class="field"><span>IANA 时区</span><input name="timezone" value="Asia/Shanghai"></label><button class="btn" type="submit">修改时区</button></form>' +
      "</div><hr class=\"sep\"><form id=\"ntp-form\"><h3>时间同步</h3>" +
      '<label class="field check"><input type="checkbox" name="enabled" checked><span>启用 NTP</span></label>' +
      '<label class="field"><span>NTP 服务器（空格分隔，可留空）</span><input name="servers" placeholder="ntp.aliyun.com"></label>' +
      '<button class="btn" type="submit">应用时间设置</button></form><hr class="sep">' +
      '<div class="row between"><div><h3>重启网关</h3><p class="muted small">重启将中断采集与页面约 30~60 秒。</p></div>' +
      '<button class="btn danger" id="reboot">重启设备</button></div></div>';
    $("#host-form").onsubmit = async function (e) {
      e.preventDefault();
      try { await api("/api/system/hostname", { method: "POST", body: { hostname: e.target.hostname.value } }); toast("主机名已修改", "ok"); }
      catch (err) { toast(err.message, "err"); }
    };
    $("#tz-form").onsubmit = async function (e) {
      e.preventDefault();
      try { await api("/api/system/timezone", { method: "POST", body: { timezone: e.target.timezone.value } }); toast("时区已修改", "ok"); }
      catch (err) { toast(err.message, "err"); }
    };
    $("#ntp-form").onsubmit = async function (e) {
      e.preventDefault();
      try {
        await api("/api/system/ntp", { method: "POST", body: { enabled: e.target.enabled.checked,
          servers: e.target.servers.value.trim() ? e.target.servers.value.trim().split(/\s+/) : [] } });
        toast("时间设置已应用", "ok");
      } catch (err) { toast(err.message, "err"); }
    };
    $("#reboot").onclick = async function () {
      if (!confirm("确认重启网关？页面会短暂不可用。")) return;
      try { await api("/api/system/reboot", { method: "POST" }); toast("已下发重启指令", "warn"); }
      catch (err) { toast(err.message, "err"); }
    };
  }

  /* ---------------- 服务 / 网络 / VPN / 检测 / 审计 / 系统 / API ---------------- */
  /* ---------------- 远程诊断 ---------------- */
  function queueHtml(q) {
    q = q || {};
    var spool = q.spool || {};
    var levelText = q.level === "critical" ? "严重" : q.level === "warn" ? "预警" : "正常";
    var rows = Number(q.rows) || 0, maxRows = Number(q.max_rows) || 0;
    return '<p class="small muted mono" style="margin:0 0 8px">文件 ' + esc(q.path || "—") + "</p>" +
      metricGrid([
        ["行数", rows.toLocaleString("zh-CN") + " / " + maxRows.toLocaleString("zh-CN")],
        ["水位", unit2(q.percent, "%")],
        ["状态", levelText],
        ["大小", bytes(q.bytes)],
        ["最老事件", q.oldest_ts ? timeText(q.oldest_ts) : "—"],
        ["最新事件", q.newest_ts ? timeText(q.newest_ts) : "—"],
        ["缓存", (Number(spool.files) || 0) + " 个 / " + bytes(spool.bytes)]
      ]);
  }

  async function renderDiagnostics(view) {
    var d = await api("/api/diagnostics");
    var m = null;
    try { m = await api("/api/metrics"); } catch (err) { m = null; }
    var checks = d.checks || [];
    var bad = checks.filter(function (c) { return !c.ok; });
    function metricsHtml() {
      if (!m) return '<div class="notice">指标接口不可用（可能未登录或服务未启动）</div>';
      var q = m.queue || {}, mem = m.memory || {}, disk = m.disk || {};
      var b = m.backups || {}, s = m.slaves || {};
      function age(v) { return (v === null || v === undefined) ? "—" : dur(v); }
      return '<div class="grid2"><div><p class="small mono">CPU ' + esc(m.cpu_percent) +
        "% · 内存 " + pct(mem.percent) + " (" + bytes(mem.used_bytes) + "/" + bytes(mem.total_bytes) +
        ") · 磁盘 " + pct(disk.used_percent) + "（剩余 " + bytes(disk.free_bytes) + "）</p>" +
        '<p class="small mono">队列 ' + esc(q.rows) + " 条 · 最老 " + age(q.oldest_age_seconds) +
        " · 水位 " + pct(q.percent) + " · 从机 " + esc(s.online) + "/" + esc(s.total) + "</p>" +
        '<p class="small mono">备份 ' + esc(b.count) + " 份 · 最近 " + age(b.last_age_seconds) +
        " · 证书 " + esc((m.certs || []).length) + " 张</p></div>" +
        '<div><pre class="mono small" style="white-space:pre-wrap">' +
        esc(METRICS_HELP) + "</pre></div></div>";
    }
    function checksHtml(rows) {
      rows = rows || checks;
      return '<div class="table-wrap"><table><thead><tr><th>检查项</th><th>结果</th><th>说明</th></tr></thead><tbody>' +
        rows.map(function (c) {
          return "<tr><td class=\"mono\">" + esc(c.key) + "</td><td>" +
            (c.ok ? badge("ok", "通过") : badge(c.severity >= 3 ? "bad" : "warn", "异常")) +
            "</td><td>" + esc(c.message) + "</td></tr>";
        }).join("") + "</tbody></table></div>";
    }
    function slavesHtml(rows) {
      rows = rows || d.slaves || [];
      return '<div class="table-wrap"><table><thead><tr><th>从机</th><th>模式</th><th>状态</th><th>最后数据</th><th>数据</th><th></th></tr></thead><tbody>' +
        rows.map(function (s) {
          return "<tr><td>" + esc(s.name || s.id) + " <span class=\"muted small mono\">" + esc(s.id) + "</span></td>" +
            "<td>" + esc(s.mode) + "</td><td>" + (s.online ? badge("ok", "在线") : badge("warn", s.error || "未接入")) + "</td>" +
            "<td>" + timeText(s.last_ts) + "</td>" +
            "<td class=\"small\">温度 " + num2(s.temperature) + " / 压力 " + num2(s.pressure) + "</td>" +
            '<td><button class="btn small" data-probe="' + esc(s.id) + '">探测</button></td></tr>';
        }).join("") + "</tbody></table></div>";
    }
    function probeValuesHtml(p) {
      var values = (p && p.values) || {};
      var keys = Object.keys(values);
      if (!keys.length) return "—";
      var labels = { temperature: ["温度", "℃"], pressure: ["压力", "kPa"] };
      return keys.map(function (key) {
        var meta = labels[key] || [key, ""];
        var value = values[key];
        var text = (value === null || value === undefined) ? "—" :
          (typeof value === "number" ? num2(value) : String(value));
        return esc(meta[0]) + " " + esc(text) + (meta[1] && text !== "—" ? " " + esc(meta[1]) : "");
      }).join(" / ");
    }
    function probeNote(p) {
      var note = (p && p.error) || "";
      if (p && p.mode === "mqtt") {
        var parts = [];
        if (p.last_ts) parts.push("最后数据 " + timeText(p.last_ts));
        if (p.age_seconds !== null && p.age_seconds !== undefined) parts.push("数据龄 " + p.age_seconds + " 秒");
        if (parts.length) note = (note ? note + " · " : "") + parts.join(" · ");
      }
      return note;
    }
    function probeRowsHtml(probes) {
      probes = probes || [];
      if (!probes.length) return '<div class="notice info">没有可探测的从机</div>';
      return '<div class="table-wrap"><table><thead><tr><th>从机</th><th>模式</th><th>结果</th><th>耗时</th><th>数据</th><th>说明</th></tr></thead><tbody>' +
        probes.map(function (p) {
          var ok = !!(p && p.ok);
          var latency = (p && p.latency_ms !== null && p.latency_ms !== undefined) ? p.latency_ms + " ms" : "—";
          var note = probeNote(p || {});
          return '<tr><td class="mono">' + esc((p && p.slave_id) || "—") + "</td><td>" + esc((p && p.mode) || "—") +
            "</td><td>" + (ok ? badge("ok", "成功") : badge("bad", "失败")) +
            '</td><td class="num">' + esc(latency) + '</td><td class="small">' + probeValuesHtml(p || {}) +
            '</td><td class="small">' + (note ? esc(note) : "—") + "</td></tr>";
        }).join("") + "</tbody></table></div>";
    }
    function showProbeResult(probes, title) {
      probes = probes || [];
      var okCount = probes.filter(function (p) { return p && p.ok; }).length;
      var box = $("#diag-result");
      box.hidden = false;
      box.innerHTML = "<h3>" + esc(title) + '</h3><p class="small muted diag-probe-summary">共 ' +
        esc(probes.length) + " 台 · 成功 " + esc(okCount) + " 台 · 失败 " + esc(probes.length - okCount) +
        " 台</p>" + probeRowsHtml(probes);
    }
    function pingResultHtml(r) {
      r = r || {};
      var replies = r.replies || [];
      var ok = !!r.ok;
      function num(v) { return (v === null || v === undefined) ? "—" : num2(v); }
      function ms(v) { return (v === null || v === undefined) ? "—" : num2(v) + " ms"; }
      var summary = "目标 <span class=\"mono\">" + esc(r.target || "—") + "</span>";
      if (r.address) summary += " · 解析地址 <span class=\"mono\">" + esc(r.address) + "</span>";
      summary += " · 发送 " + esc(r.sent === null || r.sent === undefined ? "—" : r.sent) +
        " · 接收 " + esc(r.received === null || r.received === undefined ? "—" : r.received) +
        " · 丢包 " + (r.packet_loss === null || r.packet_loss === undefined ? "—" : num(r.packet_loss) + "%");
      var latency = "延迟（最小/平均/最大）" + ms(r.min_ms) + " / " + ms(r.avg_ms) + " / " + ms(r.max_ms);
      var html = "<h3>Ping 结果 " + (ok ? badge("ok", "成功") : badge("bad", "失败")) + "</h3>" +
        '<p class="small muted diag-probe-summary">' + summary + "</p>" +
        '<p class="small muted diag-probe-summary">' + latency + "</p>";
      if (!ok) {
        html += '<div class="notice">' + esc(r.error || "Ping 未成功") + "</div>";
      }
      if (replies.length) {
        html += '<div class="table-wrap"><table><thead><tr><th>序号</th><th>来源</th><th>TTL</th><th>耗时</th></tr></thead><tbody>' +
          replies.map(function (row) {
            return '<tr><td class="num">' + esc(row.seq === null || row.seq === undefined ? "—" : row.seq) +
              '</td><td class="mono">' + esc(row.from || "—") +
              '</td><td class="num">' + esc(row.ttl === null || row.ttl === undefined ? "—" : row.ttl) +
              '</td><td class="num">' + esc(row.time_ms === null || row.time_ms === undefined ? "—" : num2(row.time_ms) + " ms") +
              "</td></tr>";
          }).join("") + "</tbody></table></div>";
      } else {
        html += '<div class="notice info">没有收到回复</div>';
      }
      return html;
    }
    view.innerHTML = '<div class="card"><div class="row between"><h2>远程诊断</h2><div class="row">' +
      '<button class="btn" id="diag-refresh">刷新</button>' +
      '<button class="btn" id="diag-probe-all">批量探测</button>' +
      '<button class="btn ghost" id="diag-export">导出诊断</button></div></div>' +
      '<p class="muted small">只读检查，不会写寄存器或切换控制输出。设备 ' + esc(d.device || "-") + " / " + esc(d.site || "-") +
      '，版本 <span class="mono">' + esc(d.version || "-") + "</span>，生成于 " + timeText(d.time) + "</p>" +
      '<div class="notice ' + (bad.length ? "warn" : "info") + '" id="diag-notice">' +
      (bad.length ? bad.length + " 项需要关注" : "全部检查通过") + "</div>" +
      '<h3>运行指标</h3><div id="diag-metrics">' + metricsHtml() + "</div>" +
      '<h3>检查结果</h3><div id="diag-checks">' + checksHtml() + "</div>" +
      '<div style="margin-top:14px"><h3>主机</h3><p class="small mono">' +
      esc((d.host && d.host.hostname) || "-") + " · CPU " + unit2((d.host && d.host.cpu && d.host.cpu.percent), "%") +
      " · 内存 " + unit2((d.host && d.host.memory && d.host.memory.used_percent), "%") + "</p></div>" +
      '<div style="margin-top:14px"><h3>队列</h3>' + queueHtml(d.queue || {}) + "</div>" +
      '<h3>Ping 测试</h3><div class="row diag-ping-row">' +
      '<input id="ping-target" class="input mono" type="text" maxlength="253" ' +
      'placeholder="IP 或主机名，如 192.168.10.48" autocomplete="off" aria-label="Ping 目标">' +
      '<button class="btn" id="diag-ping" type="button">Ping</button></div>' +
      '<div id="ping-result" class="diag-result" hidden></div>' +
      '<h3>从机探测</h3><div id="diag-slaves">' + slavesHtml() + "</div>" +
      '<div id="diag-result" class="diag-result" hidden></div></div>';
    function bindProbe() {
      $$("#diag-slaves [data-probe]").forEach(function (btn) {
        btn.onclick = async function () {
          var id = btn.getAttribute("data-probe");
          var box = $("#diag-result");
          btn.disabled = true;
          box.hidden = false;
          box.innerHTML = '<div class="notice info">探测中…</div>';
          try {
            var r = await api("/api/diagnostics/probe", { method: "POST", body: { slave_id: id } });
            showProbeResult([r], "单台探测结果");
            toast(r.ok ? "探测成功：" + id : "探测失败：" + (r.error || id), r.ok ? "ok" : "err");
          } catch (err) {
            box.innerHTML = '<div class="notice">探测失败：' + esc(err.message) + "</div>";
            toast(err.message, "err");
          } finally { btn.disabled = false; }
        };
      });
    }
    function bindPing() {
      var input = $("#ping-target"), btn = $("#diag-ping"), box = $("#ping-result");
      if (!input || !btn || !box) return;
      async function run() {
        var target = input.value.trim();
        if (!target) {
          box.hidden = false;
          box.innerHTML = '<div class="notice">请输入 IP 或主机名</div>';
          input.focus();
          return;
        }
        var label = btn.textContent;
        btn.disabled = true;
        btn.textContent = "Ping 中…";
        box.hidden = false;
        box.innerHTML = '<div class="notice info">Ping 中…（最多 4 个包）</div>';
        try {
          var r = await api("/api/diagnostics/ping", { method: "POST", body: { target: target } });
          box.innerHTML = pingResultHtml(r);
          toast(r.ok ? "Ping 成功：" + target : "Ping 失败：" + (r.error || target), r.ok ? "ok" : "err");
        } catch (err) {
          box.innerHTML = '<div class="notice">Ping 失败：' + esc(err.message) + "</div>";
          toast(err.message, "err");
        } finally {
          btn.disabled = false;
          btn.textContent = label;
        }
      }
      btn.onclick = run;
      input.onkeydown = function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          run();
        } else if (ev.key === "Escape") {
          input.value = "";
        }
      };
    }
    bindProbe();
    bindPing();
    $("#diag-refresh").onclick = function () { renderDiagnostics(view); };
    $("#diag-probe-all").onclick = async function () {
      var btn = this;
      var box = $("#diag-result");
      btn.disabled = true;
      box.hidden = false;
      box.innerHTML = '<div class="notice info">探测中…</div>';
      try {
        var r = await api("/api/diagnostics/check", { method: "POST", body: { probe_all: true } });
        var probes = r.probes || [];
        var okCount = probes.filter(function (p) { return p && p.ok; }).length;
        showProbeResult(probes, "批量探测结果");
        if (r.checks) {
          checks = r.checks;
          bad = checks.filter(function (c) { return !c.ok; });
          var checksBox = $("#diag-checks");
          if (checksBox) checksBox.innerHTML = checksHtml(checks);
          var notice = $("#diag-notice");
          if (notice) {
            notice.className = "notice " + (bad.length ? "warn" : "info");
            notice.textContent = bad.length ? bad.length + " 项需要关注" : "全部检查通过";
          }
        }
        toast("批量探测完成：成功 " + okCount + " 台，失败 " + (probes.length - okCount) + " 台", "ok");
      } catch (err) {
        box.innerHTML = '<div class="notice">批量探测失败：' + esc(err.message) + "</div>";
        toast(err.message, "err");
      } finally { btn.disabled = false; }
    };
    $("#diag-export").onclick = async function () {
      try {
        var r = await api("/api/diagnostics/export");
        var blob = new Blob([JSON.stringify(r.data, null, 2)], { type: "application/json" });
        var a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = r.filename || "gateway-diagnostics.json";
        document.body.appendChild(a); a.click(); document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
        toast("诊断已导出", "ok");
      } catch (err) { toast(err.message, "err"); }
    };
  }

  var METRICS_HELP = "Prometheus 只读端点：/metrics\n有 token 时需 Authorization: Bearer <token>\n无 token 时仅回环地址可读。";

  /* ---------------- OTA 升级 ---------------- */
  async function renderOta(view) {
    var data = await api("/api/ota");
    var st = data.state || {};
    var hist = data.history || [];
    var statusText = {
      idle: "空闲", verified: "已校验待重启", restarting: "等待重启",
      installing: "重启/健康检查中", healthy: "升级成功", rolled_back: "已回滚",
      failed: "失败"
    }[st.status] || (st.status || "空闲");
    var tone = st.status === "healthy" ? "ok" : (st.status === "failed" ? "bad" : "warn");
    view.innerHTML = '<div class="card"><div class="row between"><h2>OTA 升级</h2>' +
      '<button class="btn ghost" id="ota-refresh">刷新状态</button></div>' +
      '<p class="muted small">升级包必须是 RSA 签名的 tar.gz；只替换 <span class="mono">/opt/gateway</span>，写入后延迟重启并做健康检查，失败自动回滚。</p>' +
      '<div class="kv-grid"><div><span class="muted small">当前版本</span><div class="mono">' + esc(data.current || "-") + '</div></div>' +
      '<div><span class="muted small">最近状态</span><div>' + badge(tone, statusText) +
      (st.version ? ' <span class="mono">' + esc(st.version) + "</span>" : "") + '</div></div>' +
      '<div><span class="muted small">签名公钥</span><div>' + (data.has_public_key ? badge("ok", "已配置") : badge("bad", "未配置")) +
      '<div class="muted small mono">' + esc(data.public_key || "") + '</div></div></div>' +
      '<div><span class="muted small">备份目录</span><div class="mono small">' + esc(data.backup_dir || "") + '</div></div></div>' +
      (st.message ? '<div class="notice info">' + esc(st.message) + '</div>' : "") +
      '<h3>安装升级包</h3><div class="row"><input type="file" id="ota-file" accept=".gz,.tgz,application/gzip">' +
      '<label class="field check" style="margin:0"><input type="checkbox" id="ota-restart" checked><span>写入后重启</span></label>' +
      '<button class="btn primary" id="ota-upload">上传并安装</button></div>' +
      '<p class="muted small">升级期间 Web 可能短暂断开；页面会自动轮询状态。签名私钥只放在打包机，不上传。</p>' +
      '<h3>历史</h3><div class="table-wrap"><table><thead><tr><th>时间</th><th>事件</th><th>版本</th><th>说明</th></tr></thead><tbody>' +
      (hist.length ? hist.map(function (h) {
        return "<tr><td class=\"mono small\">" + esc(h.ts || "") + "</td><td>" + esc(h.event || "") +
          "</td><td class=\"mono\">" + esc(h.version || "") + "</td><td class=\"small\">" +
          esc(h.error || h.backup || "") + "</td></tr>";
      }).join("") : '<tr><td colspan="4" class="muted">暂无升级记录</td></tr>') +
      '</tbody></table></div>' +
      '<div class="row" style="margin-top:12px"><button class="btn danger" id="ota-rollback"' +
      (st.backup ? "" : " disabled") + '>回滚上次安装</button></div>' +
      '<pre id="ota-log" class="log" hidden></pre></div>';

    function log(text) {
      var box = $("#ota-log");
      box.hidden = false;
      box.textContent = text;
    }
    $("#ota-refresh").onclick = function () { renderOta(view); };
    $("#ota-upload").onclick = async function () {
      var file = $("#ota-file").files && $("#ota-file").files[0];
      if (!file) { toast("请选择升级包", "err"); return; }
      if (file.size > 16 * 1024 * 1024) { toast("升级包超过 16 MB", "err"); return; }
      var btn = this;
      btn.disabled = true;
      try {
        var b64 = await new Promise(function (resolve, reject) {
          var reader = new FileReader();
          reader.onload = function () { resolve(String(reader.result).split(",")[1] || ""); };
          reader.onerror = function () { reject(new Error("读取文件失败")); };
          reader.readAsDataURL(file);
        });
        log("正在上传并校验 " + file.name + " …");
        var r = await api("/api/ota/upload", { method: "POST", body: {
          data_b64: b64, restart: $("#ota-restart").checked
        } });
        log(JSON.stringify(r, null, 2));
        toast("升级包已校验，等待重启/健康检查", "ok");
        setTimeout(function () { renderOta(view); }, 4000);
      } catch (err) {
        log("失败：" + err.message);
        toast(err.message, "err");
      } finally { btn.disabled = false; }
    };
    $("#ota-rollback").onclick = async function () {
      if (!confirm("确认回滚到上一次安装的备份？服务会重启。")) return;
      try {
        var r = await api("/api/ota/rollback", { method: "POST", body: {} });
        toast("已回滚，服务重启中", "ok");
        log(JSON.stringify(r, null, 2));
        setTimeout(function () { renderOta(view); }, 4000);
      } catch (err) { toast(err.message, "err"); }
    };
  }

  /* ---------------- 网关集群 ---------------- */
  async function renderFleet(view) {
    var data = await Promise.all([api("/api/config"), api("/api/fleet/status")]);
    var cfg = data[0].config || {};
    var fleet = cfg.fleet || {};
    var peers = (fleet.peers || []).map(function (p) { return Object.assign({}, p); });
    var status = data[1] || { peers: [] };
    var byId = {};
    (status.peers || []).forEach(function (s) { byId[s.id] = s; });
    function statusCell(id) {
      var s = byId[id];
      if (!s) return '<span class="muted small">未检测</span>';
      return s.online ? badge("ok", "在线") + ' <span class="muted small">' + esc(s.latency_ms || 0) + " ms</span>" :
        badge("bad", "离线") + ' <span class="muted small">' + esc(s.error || "") + "</span>";
    }
    view.innerHTML = '<div class="card"><div class="row between"><h2>网关集群</h2><div class="row">' +
      '<button class="btn ghost" id="fleet-refresh">刷新状态</button>' +
      '<button class="btn primary" id="fleet-save">保存集群配置</button></div></div>' +
      '<p class="muted small">当前网关作为主控，通过 <span class="mono">X-Fleet-Token</span> 纳管其它网关；批量下发仅限从机/轮询/规则三页。</p>' +
      '<div class="form-grid"><label class="field check"><input type="checkbox" id="fleet-enabled"' + (fleet.enabled ? " checked" : "") + "><span>启用集群</span></label>" +
      '<label class="field"><span>集群名称</span><input class="input" id="fleet-name" value="' + esc(fleet.cluster_name || "factory-A") + '"></label>' +
      '<label class="field"><span>共享令牌（32~128 位）</span><div class="secret-wrap"><input class="input" type="password" id="fleet-token" value="" placeholder="' +
      (fleet.token ? "已配置，留空保持不变" : "留空保持不变（已配置时）") + '"><button type="button" class="btn small ghost" id="fleet-token-eye">显示</button>' +
      '<button type="button" class="btn small" id="fleet-token-gen">生成</button></div></label></div>' +
      '<div class="notice info">所有被管网关需填写相同令牌，并允许主控访问其管理地址；HTTP 会明文传输令牌，生产建议 HTTPS。</div>' +
      '<h3>Peer 列表</h3><div class="table-wrap"><table><thead><tr><th>ID</th><th>名称</th><th>管理地址</th><th>校验 TLS</th><th>启用</th><th>状态</th><th></th></tr></thead><tbody id="fleet-rows">' +
      peers.map(function (p, i) {
        return "<tr data-pi=\"" + i + "\"><td><input class=\"input\" style=\"width:100px\" data-pf=\"id\" value=\"" + esc(p.id) + "\"></td>" +
          "<td><input class=\"input\" data-pf=\"name\" value=\"" + esc(p.name || "") + "\"></td>" +
          "<td><input class=\"input\" data-pf=\"base_url\" value=\"" + esc(p.base_url || "") + "\" placeholder=\"https://192.168.10.49:8443\"></td>" +
          "<td><input type=\"checkbox\" data-pf=\"verify_tls\"" + (p.verify_tls !== false ? " checked" : "") + "></td>" +
          "<td><input type=\"checkbox\" data-pf=\"enabled\"" + (p.enabled !== false ? " checked" : "") + "></td>" +
          "<td>" + statusCell(p.id) + "</td>" +
          '<td><button class="btn small danger" data-pdel="' + i + '">删除</button></td></tr>';
      }).join("") + "</tbody></table></div>" +
      '<div class="row"><button class="btn" id="fleet-add">添加 peer</button></div>' +
      '<h3>批量操作</h3><p class="muted small">按当前启用的 peer 执行；禁用项会自动跳过。</p>' +
      '<div class="row">' +
      '<button class="btn" id="fleet-diag">批量诊断</button>' +
      '<select class="input" id="fleet-unit" style="max-width:240px">' +
      '<option value="gateway-control">网关主控</option><option value="gateway-uplink">上行链路</option>' +
      '<option value="gateway-mqtt-ingest">从机接入</option><option value="gateway-detect">从机检测</option></select>' +
      '<button class="btn" id="fleet-restart">批量重启</button></div>' +
      '<div class="row" style="margin-top:8px"><select class="input" id="fleet-page" style="max-width:220px">' +
      '<option value="slaves">从机管理</option><option value="polling">采集轮询</option><option value="rules">规则与报警</option></select>' +
      '<button class="btn" id="fleet-plan">预览配置差异</button>' +
      '<button class="btn primary" id="fleet-push">批量下发</button>' +
      '<button class="btn ghost" id="fleet-rollback">回滚上次下发</button></div>' +
      '<pre id="fleet-log" class="log" hidden></pre></div>';

    var backups = {};
    function collectPeers() {
      var rows = [];
      $$("#fleet-rows tr[data-pi]").forEach(function (tr) {
        var p = {};
        $$("[data-pf]", tr).forEach(function (el) {
          var f = el.getAttribute("data-pf");
          p[f] = el.type === "checkbox" ? el.checked : el.value;
        });
        p.id = p.id || ("peer-" + (rows.length + 1));
        p.name = p.name || p.id;
        p.verify_tls = p.verify_tls !== false;
        p.enabled = p.enabled !== false;
        rows.push(p);
      });
      return rows;
    }
    function currentIds() {
      var rows = collectPeers();
      var ids = [];
      $$("#fleet-rows tr[data-pi]").forEach(function (tr, i) {
        if (rows[i] && rows[i].enabled !== false) ids.push(rows[i].id);
      });
      return ids;
    }
    function log(obj) {
      var box = $("#fleet-log");
      box.hidden = false;
      box.textContent = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
    }
    function bind() {
      $$("#fleet-rows [data-pdel]").forEach(function (btn) {
        btn.onclick = function () {
          peers = collectPeers();
          peers.splice(Number(btn.getAttribute("data-pdel")), 1);
          drawRows();
        };
      });
    }
    function drawRows() {
      var tbody = $("#fleet-rows");
      if (!tbody) return;
      tbody.innerHTML = peers.map(function (p, i) {
        return "<tr data-pi=\"" + i + "\"><td><input class=\"input\" style=\"width:100px\" data-pf=\"id\" value=\"" + esc(p.id) + "\"></td>" +
          "<td><input class=\"input\" data-pf=\"name\" value=\"" + esc(p.name || "") + "\"></td>" +
          "<td><input class=\"input\" data-pf=\"base_url\" value=\"" + esc(p.base_url || "") + "\"></td>" +
          "<td><input type=\"checkbox\" data-pf=\"verify_tls\"" + (p.verify_tls !== false ? " checked" : "") + "></td>" +
          "<td><input type=\"checkbox\" data-pf=\"enabled\"" + (p.enabled !== false ? " checked" : "") + "></td>" +
          "<td>" + statusCell(p.id) + "</td>" +
          '<td><button class="btn small danger" data-pdel="' + i + '">删除</button></td></tr>';
      }).join("");
      bind();
    }
    bind();
    $("#fleet-token-eye").onclick = function () {
      var el = $("#fleet-token");
      var show = el.type === "password";
      el.type = show ? "text" : "password";
      this.textContent = show ? "隐藏" : "显示";
    };
    $("#fleet-token-gen").onclick = function () {
      var raw = new Uint8Array(32);
      crypto.getRandomValues(raw);
      $("#fleet-token").value = btoa(String.fromCharCode.apply(null, raw))
        .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    };
    $("#fleet-add").onclick = function () {
      peers = collectPeers();
      peers.push({ id: "peer-" + (peers.length + 1), name: "新网关", base_url: "https://192.168.10.49:8443", enabled: true, verify_tls: true });
      drawRows();
    };
    $("#fleet-refresh").onclick = function () { renderFleet(view); };
    $("#fleet-save").onclick = async function () {
      var rows = collectPeers();
      var values = { fleet: { enabled: !!$("#fleet-enabled").checked, cluster_name: $("#fleet-name").value, token: $("#fleet-token").value, peers: rows } };
      try {
        var check = await api("/api/config/validate", { method: "POST", body: { page: "fleet", values: values } });
        if (!check.valid) { log(check.errors); toast("集群配置校验失败", "err"); return; }
        await api("/api/config/save", { method: "POST", body: { page: "fleet", values: values } });
        toast("集群配置已保存", "ok");
        renderFleet(view);
      } catch (err) { log(err.fields || err.message); toast(err.message, "err"); }
    };
    $("#fleet-diag").onclick = async function () {
      try {
        log("诊断中…");
        var r = await api("/api/fleet/action", { method: "POST", body: { action: "diagnostics", peers: currentIds() } });
        log(r);
      } catch (err) { log(err.message); }
    };
    $("#fleet-restart").onclick = async function () {
      if (!confirm("确认批量重启 " + unitLabel($("#fleet-unit").value) + "？")) return;
      try {
        var r = await api("/api/fleet/action", { method: "POST", body: { action: "restart", peers: currentIds(), unit: $("#fleet-unit").value } });
        log(r);
      } catch (err) { log(err.message); }
    };
    $("#fleet-plan").onclick = async function () {
      try {
        var r = await api("/api/fleet/action", { method: "POST", body: { action: "config_plan", peers: currentIds(), page: $("#fleet-page").value } });
        log(r);
        toast("差异预览完成", "ok");
      } catch (err) { log(err.message); }
    };
    $("#fleet-push").onclick = async function () {
      if (!confirm("将把主网关当前页配置下发到 " + currentIds().length + " 台 peer，并重启相关服务。继续？")) return;
      try {
        var r = await api("/api/fleet/action", { method: "POST", body: { action: "config_push", peers: currentIds(), page: $("#fleet-page").value } });
        (r.peers || []).forEach(function (p) { if (p.backup) backups[p.id] = p.backup; });
        log(r);
        toast("批量下发完成，失败项见输出", "ok");
      } catch (err) { log(err.message); }
    };
    $("#fleet-rollback").onclick = async function () {
      if (!Object.keys(backups).length) { toast("没有可回滚的本次下发记录", "err"); return; }
      if (!confirm("按本次下发的备份回滚并重启？")) return;
      try {
        var r = await api("/api/fleet/action", { method: "POST", body: { action: "config_rollback", peers: Object.keys(backups), backups: backups } });
        log(r);
        toast("回滚完成", "ok");
      } catch (err) { log(err.message); }
    };
  }

  async function renderServices(view, auto) {
    var [data, queue] = await Promise.all([api("/api/services"), api("/api/queue")]);
    var toggleable = ["strongswan", "gateway-detect", "gateway-uplink",
                      "gateway-modbus-slave", "gateway-opcua", "gateway-mqtt-cmd"];
    var rows = (data.items || []).map(function (s) {
      var running = String(s.active).toLowerCase() === "active";
      var detectService = s.unit === "gateway-detect";
      var canToggle = toggleable.indexOf(s.unit) >= 0 && roleOk(state.user.role, "engineer") &&
        !(detectService && running);
      var toggle = canToggle
        ? '<button class="btn small ' + (running ? "danger" : "primary") + '" data-toggle="' + (running ? "stop" : "start") +
          '" data-unit="' + esc(s.unit) + '">' + (running ? "停止" : "启动") + "</button> "
        : "";
      return "<tr><td>" + esc(serviceName(s)) + '</td><td>' + serviceStateBadge(s.active) +
        "</td><td>" + serviceEnableBadge(s.enabled) + '</td><td><button class="btn small ghost" data-logs="' + esc(s.unit) +
        '">日志</button> ' + toggle + (roleOk(state.user.role, "engineer") ? '<button class="btn small" data-restart="' + esc(s.unit) + '">重启</button>' : "") + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="card"><div class="row between"><h2>服务与日志</h2><span class="muted small">数据来自系统服务</span></div>' +
      '<div class="table-wrap"><table><thead><tr><th>服务</th><th>运行状态</th><th>开机自启</th><th>操作</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="4" class="empty">无数据</td></tr>') + "</tbody></table></div></div>" +
      '<div class="card"><h3>断网上传队列</h3><dl class="kv">' +
      "<dt>队列文件</dt><dd class=\"mono\">" + esc(queue.path) + "</dd>" +
      "<dt>条数 / 大小</dt><dd>" + esc(queue.rows || 0) + " 条 / " + bytes(queue.bytes) + "</dd>" +
      "<dt>最早 / 最新</dt><dd>" + timeText(queue.oldest_ts) + " → " + timeText(queue.newest_ts) + "</dd>" +
      "<dt>故障 spool</dt><dd>" + esc((queue.spool && queue.spool.files) || 0) + " 个文件 / " + bytes((queue.spool && queue.spool.bytes) || 0) + "</dd>" +
      "</dl></div>";
    $$("[data-logs]").forEach(function (btn) {
      btn.onclick = async function () {
        var unit = btn.getAttribute("data-logs");
        modal(unitLabel(unit) + " 日志", '<div class="loading">读取中…</div>');
        try {
          var res = await api("/api/services/" + encodeURIComponent(unit) + "/logs?limit=200");
          modal(unitLabel(unit) + " 日志", '<pre class="log">' + esc((res.lines || []).join("\n") || "暂无日志") + "</pre>");
        } catch (err) { modal(unitLabel(unit) + " 日志", '<div class="notice">' + esc(err.message) + "</div>"); }
      };
    });
    $$("[data-restart]").forEach(function (btn) {
      btn.onclick = async function () {
        var unit = btn.getAttribute("data-restart");
        if (!confirm("重启 " + unitLabel(unit) + "？")) return;
        try { await api("/api/services/" + encodeURIComponent(unit) + "/restart", { method: "POST" }); toast(unitLabel(unit) + " 已重启", "ok"); renderServices(view, true); }
        catch (err) { toast(err.message, "err"); }
      };
    });
    $$("[data-toggle]").forEach(function (btn) {
      btn.onclick = async function () {
        var unit = btn.getAttribute("data-unit"), action = btn.getAttribute("data-toggle");
        if (!confirm((action === "stop" ? "停止 " : "启动 ") + unitLabel(unit) + "？" + (action === "stop" ? "相关业务会立即中断。" : ""))) return;
        try { await api("/api/services/" + encodeURIComponent(unit) + "/" + action, { method: "POST" }); toast(unitLabel(unit) + (action === "stop" ? " 已停止" : " 已启动"), "ok"); renderServices(view, true); }
        catch (err) { toast(err.message, "err"); }
      };
    });
    if (!auto) {
      every(10000, function () {
        if (hashPath()[0] === "services") renderServices($("#view"), true);
      });
    }
  }

  async function renderNetwork(view) {
    var data = await api("/api/network");
    var ifaces = (data.interfaces || []).map(function (i) {
      return "<tr><td class=\"mono\">" + esc(i.name) + "</td><td>" + stateBadge(i.state) + "</td><td class=\"mono\">" +
        esc(i.mac) + "</td><td class=\"mono\">" + esc((i.addresses || []).join("<br>")) + "</td></tr>";
    }).join("");
    var routes = (data.routes || []).map(function (r) {
      return "<tr><td class=\"mono\">" + esc(r.dst) + "</td><td>" + esc(r.dev) + "</td><td class=\"mono\">" + esc(r.gateway || "—") + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="notice info">网络为只读诊断页；如需修改 LAN/WiFi，请在板端使用 netcfg 脚本或联系管理员。</div>' +
      '<div class="card"><h2>网络接口</h2><div class="table-wrap"><table><thead><tr><th>接口</th><th>状态</th><th>MAC</th><th>地址</th></tr></thead><tbody>' +
      (ifaces || '<tr><td colspan="4" class="empty">未读取到接口</td></tr>') + "</tbody></table></div></div>" +
      '<div class="card"><h2>路由与 DNS</h2><div class="table-wrap"><table><thead><tr><th>目标</th><th>接口</th><th>网关</th></tr></thead><tbody>' +
      (routes || '<tr><td colspan="3" class="empty">无路由数据</td></tr>') + "</tbody></table></div>" +
      '<p class="muted small">DNS：' + esc((data.dns || []).join("，") || "—") + " · 主机名：" + esc(data.hostname) + "</p></div>";
  }

  async function renderVpn(view) {
    var [data, cat] = await Promise.all([api("/api/vpn"), api("/api/vpn/catalog")]);
    var st = data.status || {};
    var svc = data.service || {};
    var svcRunning = String(svc.active).toLowerCase() === "active";
    var svcToggle = roleOk(state.user.role, "engineer")
      ? '<button class="btn small ' + (svcRunning ? "danger" : "primary") + '" id="vpn-toggle" data-act="' +
        (svcRunning ? "stop" : "start") + '">' + (svcRunning ? "关闭 IPsec" : "开启 IPsec") + "</button>"
      : "";
    var profiles = Object.keys(cat.profiles || {}).map(function (key) {
      var p = cat.profiles[key];
      return '<div class="card"><div class="row between"><h3>' + esc(p.name) + " · " + esc(key) +
        "</h3>" + (cat.current === key ? badge("ok", "当前档位") : "") + '</div><p class="muted small">' + esc(p.desc) + "</p>" +
        '<p class="mono small">IKE: ' + esc((p.ike || []).join(", ")) + "</p>" +
        '<p class="mono small">ESP: ' + esc((p.esp || []).join(", ")) + "</p>" +
        (roleOk(state.user.role, "admin") ? '<button class="btn small" data-profile="' + esc(key) + '">应用此档位</button>' : "") + "</div>";
    }).join("");
    view.innerHTML = '<div class="grid cols-2"><div class="card"><h2>VPN 状态</h2><dl class="kv">' +
      "<dt>状态</dt><dd>" + stateBadge(st.state || "unknown") + "</dd>" +
      "<dt>strongSwan</dt><dd>" + stateBadge(svc.active || "unknown") + " " + svcToggle + "</dd>" +
      "<dt>认证方式</dt><dd>" + esc(data.auth_mode || "—") + "</dd>" +
      "<dt>IKE SA / 已建立</dt><dd>" + esc(st.sas || 0) + " / " + esc(st.established || 0) + "</dd>" +
      "<dt>子 SA</dt><dd>" + esc(st.children || 0) + "</dd>" +
      "<dt>流量（入/出）</dt><dd>" + bytes(st.bytes_in) + " / " + bytes(st.bytes_out) + "</dd>" +
      "<dt>远端网段</dt><dd class=\"mono\">" + esc((data.config && data.config.remote_net) || "—") + "</dd>" +
      "</dl>" + (st.hint ? '<p class="muted small">' + esc(st.hint) + "</p>" : "") +
      (roleOk(state.user.role, "admin") ? '<form id="term-form" class="inline-form" style="margin-top:12px"><label class="field"><span>强制断开 IKE SA</span><input name="ike" placeholder="gateway-tunnel"></label><button class="btn danger" type="submit">断开</button></form>' : "") +
      "</div><div class=\"card\"><h2>加密档位</h2><p class=\"muted small\">当前：" + esc(cat.current || "compat") + "（切换会重生成 strongSwan 配置）</p></div></div>" +
      '<div class="grid cols-3" style="margin-top:14px">' + profiles + "</div>";
    $$("[data-profile]").forEach(function (btn) {
      btn.onclick = async function () {
        var key = btn.getAttribute("data-profile");
        if (!confirm("应用加密档位 " + key + "？现有隧道会重建。")) return;
        try {
          var res = await api("/api/vpn/profile", { method: "POST", body: { profile: key } });
          toast(res.hint || ("已应用 " + key), res.hint ? "warn" : "ok");
          renderVpn(view);
        } catch (err) { toast(err.message, "err"); }
      };
    });
    if ($("#term-form")) $("#term-form").onsubmit = async function (e) {
      e.preventDefault();
      try { await api("/api/vpn/terminate", { method: "POST", body: { ike: e.target.ike.value.trim() } }); toast("已断开", "ok"); renderVpn(view); }
      catch (err) { toast(err.message, "err"); }
    };
    if ($("#vpn-toggle")) $("#vpn-toggle").onclick = async function () {
      var act = $("#vpn-toggle").getAttribute("data-act");
      if (!confirm((act === "stop" ? "关闭" : "开启") + " IPsec 服务 strongSwan？" + (act === "stop" ? "现有隧道会立即断开。" : ""))) return;
      try {
        var res = await api("/api/services/strongswan/" + act, { method: "POST" });
        toast("strongSwan " + (act === "stop" ? "已关闭" : "已开启"), "ok");
        if (res.warning) toast(res.warning, "warn");
        renderVpn(view);
      } catch (err) { toast(err.message, "err"); }
    };
  }

  function cameraMetricsHtml(cam, detectEnabled, cameraEnabled, running) {
    cam = cam || {};
    var detectOn = detectEnabled !== false;
    var cameraOn = cameraEnabled !== false;
    var runningOn = running !== false;
    var ok = runningOn && cameraOn && !!cam.ok;
    function value(v, suffix) {
      return (v === null || v === undefined || v === "") ? "—" : (num2(v) + (suffix || ""));
    }
    var conn = !runningOn ? badge("warn", "服务未运行") : (!cameraOn ? badge("warn", "已关闭") :
      (ok ? badge("ok", "已连接") : badge("warn", "未连接")));
    var infer = (!runningOn || !cameraOn) ? "—" :
      (detectOn ? value(cam.infer_ms, " ms") : badge("warn", "检测已关闭"));
    var result = "—";
    if (runningOn && cameraOn && detectOn && cam.last_result) {
      result = badge(cam.last_result === "NG" ? "err" : "ok", cam.last_result);
    }
    var defects = (runningOn && cameraOn && detectOn) ? value(cam.defects) : "—";
    return metricGrid([
      ["连接", conn, true],
      ["采集分辨率", ok ? (esc(cam.width) + "×" + esc(cam.height)) : "—"],
      ["采集帧率", ok ? value(cam.capture_fps, " fps") : "—"],
      ["最新帧", ok && cam.last_frame_ts ? timeText(cam.last_frame_ts) : "—"],
      ["推理耗时", infer, true],
      ["当前结果", result, true],
      ["缺陷数", defects],
      ["帧龄", ok ? value(cam.frame_age, " 秒") : "—"]
    ]);
  }

  function cameraLiveHtml(cam, detectEnabled, cameraEnabled, running) {
    cam = cam || {};
    var runningOn = running !== false;
    var error = !runningOn ? "检测服务未运行" : (cameraEnabled === false ? "相机已关闭" :
      (cam.error ? String(cam.error) : "等待相机画面"));
    return '<div class="camera-live"><div class="camera-frame"><div class="camera-empty" id="camera-empty">' +
      esc(error) + '</div><img id="detect-live" alt="实时相机画面" style="display:none"></div>' +
      '<div id="camera-meta">' + cameraMetricsHtml(cam, detectEnabled, cameraEnabled, running) + "</div></div>";
  }

  function detectStateHtml(state) {
    state = state || {};
    var slaves = state.slaves || {};
    var ids = Object.keys(slaves);
    var alertCount = Object.keys(state.alert_active || {}).length;
    var summary = metricGrid([
      ["最近更新", state.last_ts ? timeText(state.last_ts) : "—"],
      ["连续不良", num2(state.ng_streak)],
      ["活动报警", String(alertCount)]
    ]);
    if (!ids.length) return summary + '<p class="muted small" style="margin-top:10px">暂无从机运行数据</p>';
    var rows = ids.map(function (id) {
      var s = slaves[id] || {};
      var alarmCount = Array.isArray(s.alarms) ? s.alarms.length : 0;
      var level = (s.level === null || s.level === undefined || s.level === "") ? "—" : s.level;
      var err = s.error ? String(s.error) : "";
      return "<tr><td class=\"mono\">" + esc(id) + "</td>" +
        "<td>" + (s.online ? badge("ok", "在线") : badge("warn", "离线")) + "</td>" +
        "<td class=\"num\">" + num2(s.temperature) + "</td>" +
        "<td class=\"num\">" + num2(s.pressure) + "</td>" +
        "<td class=\"num\">" + esc(level) + "</td>" +
        "<td class=\"num\">" + esc(alarmCount) + "</td>" +
        "<td class=\"small\">" + (err ? '<span class="ellipsis" title="' + esc(err) + '">' + esc(err) + "</span>" : "—") + "</td>" +
        "<td class=\"small\">" + timeText(s.last_ts || s.ts) + "</td></tr>";
    }).join("");
    return summary + '<div class="table-wrap" style="margin-top:10px"><table><thead><tr>' +
      '<th>从机</th><th>在线</th><th class="num">温度</th><th class="num">压力</th><th class="num">等级</th>' +
      '<th class="num">报警</th><th>异常</th><th>更新时间</th></tr></thead><tbody>' + rows + "</tbody></table></div>";
  }

  function switchHtml(id, on, onText, offText) {
    return '<button type="button" class="proto-switch' + (on ? " on" : "") + '" id="' + id +
      '" role="switch" aria-checked="' + (on ? "true" : "false") + '" data-on="' + (on ? "1" : "0") + '">' +
      '<span class="knob"></span><span class="switch-text">' + (on ? onText : offText) + "</span></button>";
  }

  async function renderDetect(view) {
    var data = await api("/api/detect");
    var cfg = data.config || {};
    var svc = data.service || {};
    var running = String(svc.active).toLowerCase() === "active";
    var detectOn = !!cfg.enabled;
    var cameraOn = cfg.camera_enabled !== false;
    var isCamera = String(cfg.source) === "camera";
    var canEdit = roleOk(state.user.role, "engineer");
    var detectSwitch = canEdit ? switchHtml("detect-enabled-switch", detectOn, "检测已开启", "检测已关闭") : "";
    var cameraSwitch = canEdit ? switchHtml("camera-enabled-switch", cameraOn, "相机已开启", "相机已关闭") : "";
    var startBtn = canEdit && !running ? '<button class="btn small primary" id="detect-start" type="button">启动服务</button>' : "";
    var images = (data.recent_images || []).map(function (img) {
      return '<div class="thumb"><img src="/api/detect/images/' + encodeURIComponent(img.name) + '" alt="' + esc(img.name) +
        '" loading="lazy" data-img="' + esc(img.name) + '"><div class="cap">' + esc(img.name) + " · " + bytes(img.bytes) + "</div></div>";
    }).join("");
    var cameraCard = isCamera
      ? '<div class="card"><h3>实时相机</h3>' + cameraLiveHtml(data.camera, detectOn, cameraOn, running) + "</div>"
      : "";
    view.innerHTML = '<div class="card"><h2>AI 检测</h2><dl class="kv">' +
      "<dt>AI 检测</dt><dd>" + (detectOn ? badge("ok", "开启") : badge("warn", "关闭")) +
        (detectSwitch ? " " + detectSwitch : "") + "</dd>" +
      (isCamera ? "<dt>相机采集</dt><dd>" + (cameraOn ? badge("ok", "开启") : badge("warn", "关闭")) +
        (cameraSwitch ? " " + cameraSwitch : "") + "</dd>" : "") +
      "<dt>检测服务</dt><dd>" + stateBadge(svc.active || "unknown") + (startBtn ? " " + startBtn : "") + "</dd>" +
      '<dt>模型</dt><dd class="mono">' + esc(cfg.model) + "</dd>" +
      "<dt>置信度 / NMS</dt><dd>" + esc(cfg.conf_thres) + " / " + esc(cfg.nms_thres) + "</dd>" +
      "<dt>输入源</dt><dd>" + esc(cfg.source) + (isCamera ?
        " · " + esc(cfg.camera_device || "相机") : " · 轮询 " + esc(cfg.poll_interval) + " 秒") + "</dd></dl></div>" +
      cameraCard +
      '<div class="card"><h3>从机运行状态</h3>' + detectStateHtml(data.state) + "</div>" +
      '<div class="card"><h3>最近检测图</h3>' + (images ? '<div class="thumbs">' + images + "</div>" : '<div class="empty">暂无输出图片</div>') + "</div>";
    if (isCamera) {
      var live = $("#detect-live");
      var empty = $("#camera-empty");
      var meta = $("#camera-meta");
      if (live) {
        var hasFrame = false;
        var frameTimer = null;
        var stateTimer = null;
        var stateBusy = false;
        var FRAME_GAP_MS = 40;
        var FRAME_ERROR_MS = 500;
        var flags = { detectOn: detectOn, cameraOn: cameraOn, running: running };
        var frameAllowed = function () { return flags.cameraOn && flags.running; };
        var showPlaceholder = function (text) {
          if (empty) { empty.style.display = ""; empty.textContent = text; }
        };
        var stopFrame = function () {
          clearTimeout(frameTimer);
          live.style.display = "none";
          if (!flags.running) showPlaceholder("检测服务未运行");
          else if (!flags.cameraOn) showPlaceholder("相机已关闭");
          else showPlaceholder("相机画面未就绪");
        };
        var requestFrame = function () {
          if (!document.body.contains(live)) return;
          if (!frameAllowed()) { stopFrame(); return; }
          live.src = "/api/detect/frame?t=" + Date.now();
        };
        var scheduleFrame = function (delay) {
          if (!document.body.contains(live)) return;
          if (!frameAllowed()) { stopFrame(); return; }
          clearTimeout(frameTimer);
          frameTimer = setTimeout(requestFrame, delay === undefined ? FRAME_GAP_MS : delay);
        };
        var refreshState = async function () {
          var fresh = await api("/api/detect");
          if (!document.body.contains(live)) return;
          var fcfg = fresh.config || {};
          var fsvc = fresh.service || {};
          var next = {
            detectOn: !!fcfg.enabled,
            cameraOn: fcfg.camera_enabled !== false,
            running: String(fsvc.active).toLowerCase() === "active"
          };
          if (next.detectOn !== flags.detectOn || next.cameraOn !== flags.cameraOn || next.running !== flags.running) {
            renderDetect(view);
            return;
          }
          if (meta) meta.innerHTML = cameraMetricsHtml(fresh.camera || {}, next.detectOn, next.cameraOn, next.running);
        };
        var scheduleState = function () {
          if (!document.body.contains(live)) return;
          stateTimer = setTimeout(async function () {
            if (!document.body.contains(live)) return;
            if (!stateBusy) {
              stateBusy = true;
              try { await refreshState(); }
              catch (err) { /* 保留上一帧和上一组指标 */ }
              finally { stateBusy = false; }
            }
            if (document.body.contains(live)) scheduleState();
          }, 1000);
        };
        live.onload = function () {
          if (!document.body.contains(live)) return;
          hasFrame = true;
          if (frameAllowed()) {
            live.style.display = "block";
            if (empty) empty.style.display = "none";
          } else {
            stopFrame();
          }
          scheduleFrame(FRAME_GAP_MS);
        };
        live.onerror = function () {
          if (!document.body.contains(live)) return;
          if (!hasFrame && empty) {
            empty.style.display = "";
            empty.textContent = "相机画面未就绪";
          }
          scheduleFrame(FRAME_ERROR_MS);
        };
        if (frameAllowed()) requestFrame();
        else stopFrame();
        scheduleState();
      }
    }
    $$("[data-img]").forEach(function (img) {
      img.onclick = function () {
        modal(img.getAttribute("data-img"), '<img style="max-width:100%" src="/api/detect/images/' + encodeURIComponent(img.getAttribute("data-img")) + '">');
      };
    });
    var bindSwitch = function (id, key, currentOn) {
      var btn = $("#" + id);
      if (!btn) return;
      btn.onclick = async function () {
        if (btn.disabled) return;
        var next = !currentOn;
        var label = key === "enabled" ? "AI 检测" : "相机采集";
        var hint = "";
        if (key === "enabled" && !next) hint = "\n关闭后停止推理与 NG 判定，相机模式实时预览继续。";
        if (key === "camera_enabled" && !next) hint = "\n关闭后停止取流与实时预览，检测服务保持运行。";
        if (!confirm((next ? "开启" : "关闭") + label + "？" + hint)) return;
        btn.disabled = true;
        try {
          var values = {};
          values["detect." + key] = next;
          await api("/api/config/save", { method: "POST", body: { page: "detect", values: values } });
          if (running) {
            var res = await api("/api/config/apply", { method: "POST", body: { units: ["gateway-detect"] } });
            var results = res.results || [];
            var failed = results.filter(function (r) { return r.ok === false; });
            if (failed.length) throw new Error((failed[0] && failed[0].message) || "检测服务应用失败");
          } else {
            await api("/api/services/gateway-detect/start", { method: "POST" });
          }
          toast(label + "已" + (next ? "开启" : "关闭") + "并应用", "ok");
          renderDetect(view);
        } catch (err) {
          toast(err.message, "err");
          btn.disabled = false;
        }
      };
    };
    bindSwitch("detect-enabled-switch", "enabled", detectOn);
    if (isCamera) bindSwitch("camera-enabled-switch", "camera_enabled", cameraOn);
    var start = $("#detect-start");
    if (start) start.onclick = async function () {
      if (start.disabled) return;
      start.disabled = true;
      try {
        await api("/api/services/gateway-detect/start", { method: "POST" });
        toast("检测服务已启动", "ok");
        renderDetect(view);
      } catch (err) {
        toast(err.message, "err");
        start.disabled = false;
      }
    };
  }
  var AUDIT_FIELD_LABELS = {
    active: "服务状态", config_synced: "配置同步", config_rolled_back: "配置回滚",
    requested: "请求数", acked: "已确认", deleted: "已删除", changed: "变更项",
    units: "服务", backup: "备份", results: "执行结果", removed: "移除项",
    error: "错误", code: "错误码", reason: "原因", fails: "失败次数",
    role: "角色", ok: "结果", dry_run: "演练", latency_ms: "耗时",
    applied: "已应用", probe_all: "全量探测", version: "版本", files: "文件",
    status: "状态", rolled_back: "已回滚", exit_code: "退出码", unit: "服务",
    page: "页面", peers: "节点", action: "操作", display_name: "显示名",
    disabled: "已禁用", hint: "提示", out: "输出"
  };

  function auditFieldLabel(key) {
    return AUDIT_FIELD_LABELS[key] || String(key);
  }

  function parseAuditDetail(detail) {
    if (detail === null || detail === undefined) return null;
    if (typeof detail === "object") return detail;
    var text = String(detail).trim();
    if (!text) return null;
    if (text.charAt(0) === "{" || text.charAt(0) === "[") {
      try { return JSON.parse(text); } catch (err) { return text; }
    }
    return text;
  }

  function auditBoolText(key, value) {
    if (key === "config_synced") return value ? "已同步" : "未同步";
    if (key === "config_rolled_back" || key === "rolled_back") return value ? "已回滚" : "未回滚";
    if (key === "ok") return value ? "成功" : "失败";
    return value ? "是" : "否";
  }

  function auditValueText(key, value) {
    if (value === null || value === undefined) return "";
    if (typeof value === "boolean") return auditBoolText(key, value);
    if (Array.isArray(value)) {
      if (key === "unit" || key === "units") {
        return value.map(function (item) { return unitLabel(String(item)); }).join("、");
      }
      return value.map(function (item) {
        return auditValueText("", item);
      }).filter(function (text) { return text !== ""; }).join("、");
    }
    if (typeof value === "object") {
      return Object.keys(value).map(function (k) {
        var text = auditValueText(k, value[k]);
        return text ? auditFieldLabel(k) + " " + text : "";
      }).filter(function (text) { return text !== ""; }).join("；");
    }
    var text = String(value).replace(/\s+/g, " ").trim();
    if (!text) return "";
    if (key === "active") {
      var activeLabels = { active: "运行中", inactive: "已停止", failed: "失败" };
      return activeLabels[text] || text;
    }
    if (key === "latency_ms") return text + " ms";
    if (key === "unit" || key === "units") return unitLabel(text);
    return text;
  }

  function auditDetailHtml(detail) {
    var parsed = parseAuditDetail(detail);
    if (parsed === null || parsed === "") return '<span class="muted">—</span>';
    if (typeof parsed === "string") {
      var plain = parsed.replace(/\s+/g, " ").trim();
      if (!plain) return '<span class="muted">—</span>';
      if (plain.length > 80) {
        return '<div class="audit-detail"><span class="ellipsis" title="' + esc(plain) + '">' +
          esc(plain) + "</span></div>";
      }
      return '<div class="audit-detail"><span>' + esc(plain) + "</span></div>";
    }
    var entries = [];
    if (Array.isArray(parsed)) {
      var joined = auditValueText("", parsed);
      if (joined) entries.push({ label: "内容", text: joined });
    } else {
      Object.keys(parsed).forEach(function (key) {
        var text = auditValueText(key, parsed[key]);
        if (text) entries.push({ label: auditFieldLabel(key), text: text });
      });
    }
    if (!entries.length) return '<span class="muted">—</span>';
    return '<div class="audit-detail">' + entries.map(function (item) {
      var value = item.text.length > 80
        ? '<span class="ellipsis" title="' + esc(item.text) + '">' + esc(item.text) + "</span>"
        : "<span>" + esc(item.text) + "</span>";
      return '<span class="audit-kv"><em>' + esc(item.label) + "</em>" + value + "</span>";
    }).join("") + "</div>";
  }

  async function renderAudit(view) {
    var q = "/api/audit?limit=200&type=" + state.auditTab;
    var data = await api(q);
    var rows;
    if (state.auditTab === "calls") {
      rows = (data.items || []).map(function (r) {
        return "<tr><td class=\"num\">" + esc(r.id) + "</td><td>" + esc(r.method) + "</td><td class=\"mono\">" + esc(r.path) +
          "</td><td>" + esc(r.api_name || "—") + "</td><td class=\"num\">" + esc(r.status) + "</td><td class=\"num\">" +
          esc(r.duration_ms) + "ms</td><td>" + esc(r.error_code || "—") + "</td><td>" + esc(r.ip || "—") + "</td><td>" + timeText(r.ts) + "</td></tr>";
      }).join("");
    } else {
      rows = (data.items || []).map(function (r) {
        return "<tr><td class=\"num\">" + esc(r.id) + "</td><td>" + esc(r.username || "—") + "</td><td>" + esc(r.action) +
          "</td><td>" + esc(unitName(r.target) || "—") + "</td><td>" + stateBadge(r.result) + "</td><td>" + esc(r.ip || "—") +
          "</td><td class=\"audit-detail-cell\">" + auditDetailHtml(r.detail) + "</td><td>" + timeText(r.ts) + "</td></tr>";
      }).join("");
    }
    view.innerHTML = '<div class="card"><h2>审计日志</h2><div class="tabs">' +
      '<button data-tab="actions" class="' + (state.auditTab === "actions" ? "active" : "") + '">操作审计</button>' +
      '<button data-tab="calls" class="' + (state.auditTab === "calls" ? "active" : "") + '">接口调用</button></div>' +
      '<div class="table-wrap"><table><thead>' +
      (state.auditTab === "calls"
        ? '<tr><th class="num">#</th><th>方法</th><th>路径</th><th>接口</th><th class="num">状态</th><th class="num">耗时</th><th>错误码</th><th>IP</th><th>时间</th></tr>'
        : '<tr><th class="num">#</th><th>用户</th><th>动作</th><th>对象</th><th>结果</th><th>IP</th><th>详情</th><th>时间</th></tr>') +
      "</thead><tbody>" + (rows || '<tr><td colspan="9" class="empty">暂无记录</td></tr>') + "</tbody></table></div></div>";
    $$("[data-tab]").forEach(function (btn) {
      btn.onclick = function () { state.auditTab = btn.getAttribute("data-tab"); renderAudit(view); };
    });
  }

  var DB_TABLE_ORDER = ["users", "sessions", "alerts", "slave_history", "audit_logs", "api_calls", "api_catalog", "schema_migrations"];
  var DB_TABLE_LABELS = {
    users: "用户", sessions: "会话", alerts: "报警", slave_history: "从机历史",
    audit_logs: "审计日志", api_calls: "接口调用", api_catalog: "接口目录", schema_migrations: "迁移记录"
  };
  var DB_RETENTION_ORDER = ["history_retention_days", "alerts_retention_days",
    "api_calls_retention_days", "audit_retention_days"];
  var DB_RETENTION_LABELS = {
    history_retention_days: "从机历史", alerts_retention_days: "报警",
    api_calls_retention_days: "接口调用", audit_retention_days: "审计"
  };

  function num2(value) {
    if (value === null || value === undefined || value === "") return "—";
    var n = Number(value);
    return isNaN(n) ? "—" : n.toFixed(2);
  }

  function unit2(value, suffix) {
    var text = num2(value);
    return text === "—" ? text : text + suffix;
  }

  function dbItem(label, value, raw) {
    return '<div class="db-item"><span>' + esc(label) + "</span><b>" + (raw ? String(value) : esc(value)) + "</b></div>";
  }

  function metricGrid(items) {
    if (!items || !items.length) return '<p class="muted small">暂无数据</p>';
    return '<div class="db-grid">' + items.map(function (item) {
      return dbItem(item[0], item[1], item[2]);
    }).join("") + "</div>";
  }

  function dbCounts(counts) {
    counts = counts || {};
    var keys = DB_TABLE_ORDER.filter(function (key) {
      return Object.prototype.hasOwnProperty.call(counts, key);
    });
    Object.keys(counts).forEach(function (key) {
      if (keys.indexOf(key) < 0) keys.push(key);
    });
    if (!keys.length) return '<p class="muted small">暂无数据</p>';
    return '<div class="db-grid">' + keys.map(function (key) {
      var n = Number(counts[key]);
      return dbItem(DB_TABLE_LABELS[key] || key, isFinite(n) ? n.toLocaleString("zh-CN") : "—");
    }).join("") + "</div>";
  }

  function dbRetention(retention) {
    retention = retention || {};
    var keys = DB_RETENTION_ORDER.filter(function (key) {
      return Object.prototype.hasOwnProperty.call(retention, key);
    });
    Object.keys(retention).forEach(function (key) {
      if (keys.indexOf(key) < 0) keys.push(key);
    });
    if (!keys.length) return '<p class="muted small">未配置</p>';
    return '<div class="db-grid">' + keys.map(function (key) {
      var value = retention[key];
      var text = (value === null || value === undefined || value === "") ? "—" : value + " 天";
      return dbItem(DB_RETENTION_LABELS[key] || key, text);
    }).join("") + "</div>";
  }

  async function renderSystem(view) {
    var [info, dbinfo, backups] = await Promise.all([api("/api/system"),
      api("/api/system/db").catch(function (e) { return { error: e.message }; }),
      api("/api/system/backups").catch(function (e) { return { error: e.message, backups: [] }; })]);
    var mem = info.memory || {}, disk = info.disk || {};
    var dbCard = dbinfo.error ? '<div class="notice">' + esc(dbinfo.error) + "</div>" :
      '<dl class="kv"><dt>状态</dt><dd>' + (dbinfo.ok ? badge("ok", "正常") : badge("bad", "异常")) + " " + esc(dbinfo.detail || "") + "</dd>" +
      "<dt>表行数</dt><dd>" + dbCounts(dbinfo.counts) + "</dd>" +
      "<dt>spool</dt><dd>" + esc(((dbinfo.spool || {}).files) || 0) + " 个 / " + bytes(((dbinfo.spool || {}).bytes) || 0) + "</dd>" +
      "<dt>保留策略</dt><dd>" + dbRetention(dbinfo.retention) + "</dd>" +
      "</dl>" + (roleOk(state.user.role, "admin") ? '<button class="btn small" id="db-backup" style="margin-top:10px">立即备份数据库</button>' : "");
    var backupList = (backups.backups || []).slice(0, 5);
    var backupCard = '<div class="card"><h2>全量备份</h2>' +
      (backups.error ? '<div class="notice">' + esc(backups.error) + "</div>" :
        '<p class="muted small">保留最近 ' + esc(backups.keep || 7) + " 份；含配置、状态、公开证书与 MySQL，私钥不打包。</p>" +
        (backupList.length ? backupList.map(function (b) {
          return '<div class="backup-row"><span class="mono muted">' + esc(b.mtime) + "</span><span class=\"mono name\" title=\"" + esc(b.name) + "\">" + esc(b.name) + " · " + bytes(b.bytes) + "</span></div>";
        }).join("") : '<p class="muted small">还没有全量备份。</p>') +
        (roleOk(state.user.role, "admin") ? '<button class="btn" id="full-backup" style="margin-top:10px">立即全量备份</button>' : "") + "</div>");
    var pin = info.hmi_pin || {};
    var pinCard = '<div class="card"><h2>板端 HMI PIN</h2><dl class="kv">' +
      "<dt>状态</dt><dd>" + (pin.enabled ? badge("ok", "已设置") : badge("bad", "未设置")) + "</dd>" +
      "<dt>锁屏开关</dt><dd>" + (pin.view_required ? "开启（查看页面也需 PIN）" : "关闭（仅设置与确认报警需 PIN）") + "</dd>" +
      "<dt>自动锁定</dt><dd>" + esc(pin.autolock_minutes || 0) + " 分钟空闲后锁定（0 = 不自动锁）</dd>" +
      "<dt>更新时间</dt><dd class=\"mono\">" + esc(pin.updated_at || "—") + "</dd></dl>" +
      (roleOk(state.user.role, "admin") ?
        '<form id="pin-set"><div class="row">' + (pin.enabled ? '<input type="password" name="current" maxlength="6" inputmode="numeric" placeholder="当前 PIN" style="max-width:140px">' : "") +
        '<input type="password" name="pin" maxlength="6" inputmode="numeric" placeholder="4~6 位数字" style="max-width:180px">' +
        '<button class="btn" type="submit">' + (pin.enabled ? "修改 PIN" : "设置 PIN") + "</button></div></form>" +
        '<div class="row" style="margin-top:8px;align-items:flex-end"><label class="field check" style="flex:1"><input type="checkbox" id="pin-view" ' +
        (pin.view_required ? "checked" : "") + '><span>锁屏</span></label>' +
        '<label class="field" style="max-width:160px"><span>自动锁（分钟）</span><input id="pin-autolock" inputmode="numeric" value="' + esc(pin.autolock_minutes || 0) + '"></label>' +
        '<button class="btn small" id="pin-opts" type="button">应用选项</button></div>' +
        (pin.enabled ? '<form id="pin-clear" style="margin-top:8px"><div class="row"><input type="password" name="current" maxlength="6" inputmode="numeric" placeholder="当前 PIN" style="max-width:180px">' +
          '<button class="btn danger small" type="submit">清除 PIN</button></div></form>' : "")
        : '<p class="muted small">仅 admin 可修改 PIN 与锁屏选项</p>') +
      (pin.enabled ? '<p class="muted small">勾选「锁屏」后，板端 HMI 开机需输入此 PIN；连续输错 5 次锁定 5 分钟。</p>' : "") + "</div>";
    view.innerHTML = '<div class="grid cols-2"><div class="card"><h2>系统信息</h2><dl class="kv">' +
      "<dt>主机名</dt><dd>" + esc(info.hostname) + "</dd>" +
      "<dt>内核 / 架构</dt><dd>" + esc(info.kernel) + " · " + esc(info.machine) + "</dd>" +
      "<dt>Python</dt><dd>" + esc(info.python) + "</dd>" +
      "<dt>运行时长</dt><dd>" + dur(info.uptime_seconds) + "</dd>" +
      "<dt>负载</dt><dd>" + esc((info.loadavg || []).length ? info.loadavg.map(num2).join(" / ") : "—") + " · " + esc(info.cpu_count) + " 核 · CPU " + unit2((info.cpu || {}).percent, "%") + "</dd>" +
      "<dt>内存</dt><dd>" + bytes(mem.total_bytes) + "（可用 " + bytes(mem.available_bytes) + "，" + unit2(mem.used_percent, "%") + " 已用）</dd>" +
      "<dt>磁盘</dt><dd>" + bytes(disk.total_bytes) + "（剩余 " + bytes(disk.free_bytes) + "，" + unit2(disk.used_percent, "%") + " 已用）</dd>" +
      "<dt>SoC 温度</dt><dd>" + unit2(info.temperature_c, " °C") + "</dd>" +
      "<dt>时区 / 时间</dt><dd>" + esc(info.timezone) + " · " + esc(info.time) + "</dd></dl></div>" +
      '<div class="card"><h2>数据库</h2>' + dbCard + "</div>" + backupCard + pinCard + "</div>";
    if ($("#db-backup")) $("#db-backup").onclick = async function () {
      try { var res = await api("/api/system/db/backup", { method: "POST" }); toast("已备份：" + res.file, "ok"); }
      catch (err) { toast(err.message, "err"); }
    };
    if ($("#full-backup")) $("#full-backup").onclick = async function () {
      var btn = this; btn.disabled = true; btn.textContent = "备份中…";
      try { var res = await api("/api/system/backup", { method: "POST", body: { include_db: true } });
        toast("全量备份完成：" + res.file, "ok"); renderSystem(view); }
      catch (err) { toast(err.message, "err"); btn.disabled = false; btn.textContent = "立即全量备份"; }
    };
    if ($("#pin-set")) $("#pin-set").onsubmit = async function (e) {
      e.preventDefault();
      var wantLock = $("#pin-view") ? $("#pin-view").checked : false;
      try {
        await api("/api/system/hmi-pin", { method: "PUT", body: {
          action: "set",
          current: e.target.current ? e.target.current.value.trim() : "",
          pin: e.target.pin.value.trim(),
          view_required: wantLock,
          autolock_minutes: parseInt($("#pin-autolock").value || "0", 10) || 0 } });
        toast(wantLock ? "PIN 已设置：板端 HMI 开机需输入" : "PIN 已设置", "ok");
        renderSystem(view);
      } catch (err) { toast(err.message, "err"); }
    };
    if ($("#pin-opts")) $("#pin-opts").onclick = async function () {
      try {
        await api("/api/system/hmi-pin", { method: "PUT", body: { action: "options",
          view_required: $("#pin-view").checked,
          autolock_minutes: parseInt($("#pin-autolock").value || "0", 10) || 0 } });
        toast("PIN 选项已应用", "ok"); renderSystem(view);
      } catch (err) { toast(err.message, "err"); }
    };
    if ($("#pin-clear")) $("#pin-clear").onsubmit = async function (e) {
      e.preventDefault();
      if (!confirm("清除后板端不再需要 PIN，确认清除？")) return;
      try {
        await api("/api/system/hmi-pin", { method: "PUT", body: { action: "clear", current: e.target.current.value.trim() } });
        toast("PIN 已清除", "ok"); renderSystem(view);
      } catch (err) { toast(err.message, "err"); }
    };
  }

  async function renderApis(view) {
    var data = await api("/api/meta/apis");
    var rows = (data.items || []).map(function (r) {
      return "<tr><td class=\"mono\">" + esc(r.name) + "</td><td>" + esc(r.method) + "</td><td class=\"mono\">" + esc(r.path) +
        "</td><td>" + esc(r.permission) + "</td><td>" + esc(r.description) + "</td></tr>";
    }).join("");
    view.innerHTML = '<div class="card"><div class="row between"><h2>API 目录</h2><span class="muted small">共 ' + esc(data.total || 0) + ' 条（只读）</span></div>' +
      '<div class="table-wrap"><table><thead><tr><th>名称</th><th>方法</th><th>路径</th><th>权限</th><th>说明</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="5" class="empty">暂无目录数据</td></tr>') + "</tbody></table></div></div>";
  }

  /* ---------------- 启动 ---------------- */
  function markDirty(event) {
    var el = event && event.target;
    if (el && el.closest && el.closest("#view")) state.dirty = true;
  }

  function bindShell() {
    $("#logout").onclick = async function () {
      try { await api("/api/auth/logout", { method: "POST" }); } catch (e) { /* 已失效也退出 */ }
      state.user = null; state.csrf = null;
      state.dirty = false; state.lastHash = null;
      showLogin("");
    };
    $("#refresh").onclick = function () {
      if (state.dirty && !window.confirm("有未保存的修改，刷新会丢失，继续？")) return;
      state.dirty = false;
      route();
    };
    $("#modal-close").onclick = closeModal;
    $("#modal").onclick = function (e) { if (e.target === $("#modal")) closeModal(); };
    $("#menu-toggle").onclick = function () { $("#sidebar").classList.toggle("open"); };
    document.addEventListener("input", markDirty);
    document.addEventListener("change", markDirty);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") closeModal();
    });
    setInterval(function () {
      var now = new Date();
      $("#clock").textContent = now.toLocaleString("zh-CN", { hour12: false });
    }, 1000);
    window.addEventListener("hashchange", route);
  }

  async function boot() {
    bindShell();
    $("#login-form").addEventListener("submit", onLogin);
    try {
      var me = await api("/api/me", { csrf: false });
      setSession({ user: me.user, csrf_token: me.csrf_token });
      await route();
    } catch (err) {
      showLogin("");
      if (location.hash !== "#/login") location.hash = "#/login";
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
