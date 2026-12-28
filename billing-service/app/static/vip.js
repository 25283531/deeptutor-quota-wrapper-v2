/**
 * DeepTutor membership & quota center (/vip/vip.js)
 * Security: all server data is rendered with DOM APIs / textContent only.
 */
(function () {
  "use strict";

  var STATUS_VALUES = { pending: 1, paid: 1, failed: 1, closed: 1, refunded: 1 };
  var STATUS_LABELS = {
    pending: "待支付",
    paid: "已支付",
    failed: "支付失败",
    closed: "已关闭",
    refunded: "已退款",
  };

  var state = {
    authenticated: null,
    quota: null,
    skus: [],
    skusError: false,
    busySku: null,
    idempotencyKeys: {},
    busyOrder: null,
    paidTimer: null,
    pendingTimer: null,
    toastTimer: null,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function num(value) {
    var n = Number(value || 0);
    return Number.isFinite(n) ? n.toLocaleString("zh-CN") : "0";
  }

  function formatDateTime(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "—";
    try {
      return new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai",
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).format(d);
    } catch (e) {
      return "—";
    }
  }

  function daysLeft(iso) {
    if (!iso) return null;
    var t = new Date(iso).getTime();
    if (isNaN(t)) return null;
    return Math.ceil((t - Date.now()) / 86400000);
  }

  function statusKey(status) {
    return STATUS_VALUES[status] ? status : "closed";
  }

  function statusText(order) {
    if (order && order.status_label) return String(order.status_label);
    return STATUS_LABELS[statusKey(order && order.status)] || "未知";
  }

  function findNativeJwt() {
    var keys = ["dt_token", "deeptutor_token", "access_token", "auth_token", "token", "pocketbase_auth", "pb_auth"];
    for (var i = 0; i < keys.length; i++) {
      var raw = null;
      try {
        raw = localStorage.getItem(keys[i]);
      } catch (e) {
        continue;
      }
      if (!raw) continue;
      if (raw.charAt(0) === "{") {
        try {
          var obj = JSON.parse(raw);
          if (obj && typeof obj.token === "string" && obj.token.split(".").length === 3) {
            return obj.token;
          }
        } catch (e2) {}
      } else if (raw.split(".").length === 3) {
        return raw;
      }
    }
    return null;
  }

  function authHeaders() {
    var headers = { "X-DT-Requested-With": "fetch" }; // CSRF 自定义头（批H2）
    var jwt = findNativeJwt();
    if (jwt) headers.Authorization = "Bearer " + jwt;
    return headers;
  }

  async function api(url, options, timeoutMs) {
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, timeoutMs || 12000);
    try {
      var opts = Object.assign(
        { credentials: "include", cache: "no-store", signal: controller.signal },
        options || {}
      );
      var resp = await fetch(url, opts);
      var data = null;
      try { data = await resp.json(); } catch (e) {}
      if (!resp.ok) {
        var err = new Error((data && (data.detail || data.message)) || "请求失败");
        err.status = resp.status;
        throw err;
      }
      return data || {};
    } finally {
      clearTimeout(timer);
    }
  }

  function setBanner(text) {
    var node = $("user-banner");
    if (node) node.textContent = String(text || "");
  }

  function showAlert(message, kind) {
    var node = $("state-alert");
    if (!node) return;
    node.className = "alert" + (kind ? " " + kind : "");
    node.textContent = String(message || "");
    node.hidden = false;
  }

  function hideAlert() {
    var node = $("state-alert");
    if (!node) return;
    node.hidden = true;
    node.textContent = "";
  }

  function showToast(message, kind) {
    var node = $("toast");
    if (!node) return;
    node.className = "toast" + (kind ? " " + kind : "");
    node.textContent = String(message || "");
    node.hidden = false;
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () {
      node.hidden = true;
      state.toastTimer = null;
    }, 5000);
  }

  function renderSummarySkeleton() {
    var box = $("summary");
    if (!box) return;
    clear(box);
    for (var i = 0; i < 4; i++) {
      var card = el("div", "metric");
      card.appendChild(el("div", "label", "加载中"));
      var value = el("div", "value");
      value.appendChild(el("span", "skeleton", "加载中"));
      card.appendChild(value);
      box.appendChild(card);
    }
  }

  function renderSkusSkeleton() {
    var box = $("sku-list");
    if (!box) return;
    clear(box);
    for (var i = 0; i < 3; i++) {
      var card = el("div", "skeleton-card");
      card.appendChild(el("div", "skeleton-line"));
      card.appendChild(el("div", "skeleton-line"));
      card.appendChild(el("div", "skeleton-line"));
      box.appendChild(card);
    }
  }

  function renderSummary(data) {
    var box = $("summary");
    if (!box) return;
    clear(box);
    var items = [
      ["当前等级", data.tier_display || data.tier || "free"],
      ["剩余 Token 余额", num(data.token_balance)],
      ["累计消耗（折算 Token）", num(data.total_used_tokens)],
      ["最大并发请求数", num(data.max_concurrency)],
    ];
    if (Number(data.debt_tokens || 0) > 0) {
      items.push(["退款欠账（后续发放先抵扣）", num(data.debt_tokens)]);
    }
    items.forEach(function (pair) {
      var card = el("div", "metric");
      card.appendChild(el("div", "label", pair[0]));
      card.appendChild(el("div", "value", pair[1]));
      box.appendChild(card);
    });
  }

  function recommendedSku() {
    var data = state.quota;
    if (!data || !data.authenticated) return null;
    if (data.tier === "free" || data.tier_status === "expired") return "pro_monthly";
    return "max_monthly";
  }

  function skuButtonLabel(sku, data) {
    if (!data || !data.authenticated) return "请先登录后购买";
    if (sku.sku_id === "pro_monthly") {
      if (data.tier === "pro") return "续费专业版 (+30 天)";
      if (data.tier === "max") return "加购专业版 Token（保留 Max 等级）";
      return "立即升级 Pro";
    }
    if (sku.sku_id === "max_monthly") {
      if (data.tier === "max") return "续费旗舰版 (+30 天)";
      if (data.tier === "pro") return "升级旗舰版（保留剩余天数）";
      return "升级旗舰版 Max";
    }
    return "购买 50 万 Token 加油包";
  }

  function renderSkus() {
    var box = $("sku-list");
    if (!box) return;
    clear(box);
    if (state.skusError) {
      var errBox = el("div", "error-box", "套餐加载失败，请检查网络后重试。");
      var retry = el("button", "", "重新加载套餐");
      retry.type = "button";
      retry.dataset.action = "retry-skus";
      errBox.appendChild(retry);
      box.appendChild(errBox);
      return;
    }
    if (!state.skus.length) {
      box.appendChild(el("p", "hint", "暂无可购买套餐，请稍后重试。"));
      return;
    }
    var rec = recommendedSku();
    state.skus.forEach(function (sku) {
      var card = el("div", "sku" + (sku.sku_id === rec ? " recommended" : ""));
      if (sku.sku_id === rec) card.appendChild(el("span", "sku-badge", "推荐"));
      var body = el("div");
      body.appendChild(el("div", "title", sku.title));
      body.appendChild(el("div", "price", "¥" + String(sku.price_yuan || "0.00")));
      body.appendChild(
        el(
          "div",
          "unit",
          "约 ¥" + String(sku.unit_price_per_million_yuan || "—") + " / 百万 Token · 发放 " + num(sku.grant_tokens) + " Token"
        )
      );
      body.appendChild(el("div", "desc", sku.description || ""));
      card.appendChild(body);
      var btn = el("button", "", skuButtonLabel(sku, state.quota));
      btn.type = "button";
      btn.dataset.action = "buy";
      btn.dataset.sku = String(sku.sku_id);
      if (state.authenticated !== true || state.busySku) btn.disabled = true;
      if (state.busySku === sku.sku_id) btn.textContent = "跳转支付中…";
      card.appendChild(btn);
      box.appendChild(card);
    });
  }

  function renderQuotaError() {
    setBanner("额度信息加载失败，请重试");
    showAlert("无法获取会员与额度信息，请检查网络后点击重试。", "error");
    var box = $("summary");
    if (box) {
      clear(box);
      var card = el("div", "error-box", "额度加载失败");
      var retry = el("button", "", "重试加载额度");
      retry.type = "button";
      retry.dataset.action = "retry-quota";
      card.appendChild(retry);
      box.appendChild(card);
    }
    var orders = $("orders");
    if (orders) {
      clear(orders);
      var row = document.createElement("tr");
      var cell = el("td", "empty-cell", "加载失败，请重试");
      cell.colSpan = 6;
      row.appendChild(cell);
      orders.appendChild(row);
    }
    var ledger = $("ledger");
    if (ledger) {
      clear(ledger);
      var lrow = document.createElement("tr");
      var lcell = el("td", "empty-cell", "加载失败，请重试");
      lcell.colSpan = 5;
      lrow.appendChild(lcell);
      ledger.appendChild(lrow);
    }
  }

  function orderExpiryHint(order) {
    // L-17：待支付倒计时与服务端 expire_at（ORDER_TTL_MINUTES，默认 120 分钟）一致，
    // 以服务端返回的 expire_at 为准，不在前端写死分钟数
    if (!order.expire_at) return "";
    var ms = new Date(order.expire_at).getTime() - Date.now();
    if (order.status === "pending" && ms > 0) {
      var mins = Math.ceil(ms / 60000);
      return mins >= 60
        ? "约 " + Math.floor(mins / 60) + " 小时 " + (mins % 60) + " 分钟后过期"
        : "约 " + mins + " 分钟后过期";
    }
    if (order.status === "pending" || order.status === "closed") {
      return "已过期，请重新下单";
    }
    return "";
  }

  function renderOrders(data) {
    var body = $("orders");
    if (!body) return;
    clear(body);
    var orders = data.recent_orders || [];
    if (!orders.length) {
      var row = document.createElement("tr");
      var cell = el("td", "empty-cell", "暂无订单");
      cell.colSpan = 6;
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    orders.forEach(function (order) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "order-no", order.order_no || "—"));
      tr.appendChild(el("td", "", order.title || "—"));
      tr.appendChild(el("td", "", "¥" + String(order.amount_yuan || "0.00")));
      var st = statusKey(order.status);
      var statusCell = el("td", "status-" + st, statusText(order));
      var hint = orderExpiryHint(order);
      if (hint) statusCell.appendChild(el("div", "cell-muted", hint));
      tr.appendChild(statusCell);
      tr.appendChild(el("td", "", formatDateTime(order.created_at)));
      var actionCell = el("td", "order-action");
      var expired = order.expire_at && new Date(order.expire_at).getTime() <= Date.now();
      if (order.status === "pending" && !expired) {
        var btn = el("button", "", state.busyOrder === order.order_no ? "获取支付链接…" : "去支付");
        btn.type = "button";
        btn.dataset.action = "resume";
        btn.dataset.orderNo = String(order.order_no);
        if (state.busyOrder) btn.disabled = true;
        actionCell.appendChild(btn);
      } else {
        actionCell.appendChild(el("span", "cell-muted", "—"));
      }
      tr.appendChild(actionCell);
      body.appendChild(tr);
    });
  }

  function renderLedger(data) {
    var body = $("ledger");
    if (!body) return;
    clear(body);
    var rows = data.recent_usage || [];
    if (!rows.length) {
      var row = document.createElement("tr");
      var cell = el("td", "empty-cell", "暂无消费记录");
      cell.colSpan = 5;
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    rows.forEach(function (item) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "", formatDateTime(item.created_at)));
      tr.appendChild(el("td", "", item.model || "—"));
      tr.appendChild(el("td", "", num(item.prompt_tokens)));
      tr.appendChild(el("td", "", num(item.completion_tokens)));
      tr.appendChild(el("td", "", "-" + num(item.weighted_tokens)));
      body.appendChild(tr);
    });
  }

  function renderAlerts(data) {
    hideAlert();
    if (!data || !data.authenticated) return;
    var messages = [];
    var kind = "warning";
    var threshold = Number(data.low_balance_threshold || 5000);
    var balance = Number(data.token_balance || 0);
    var left = daysLeft(data.tier_expires_at);
    if ((data.tier === "free" || data.tier_status === "expired")) {
      messages.push("当前为体验版，仅可使用 tutor-fast；升级会员可解锁 tutor-pro 并保留已有 Token。");
    } else if (left !== null && left <= 3) {
      messages.push("会员将在 " + Math.max(left, 0) + " 天后到期（" + formatDateTime(data.tier_expires_at) + "），续费可顺延有效期。");
    }
    if (balance <= threshold) {
      kind = "error";
      messages.push("Token 余额不足 " + num(threshold) + "（当前 " + num(balance) + "），请及时充值或升级会员，避免请求被拒绝。");
    }
    if (messages.length) {
      showAlert(messages.join(" "), kind);
    }
  }

  function stopPendingPolling() {
    if (state.pendingTimer) {
      clearTimeout(state.pendingTimer);
      state.pendingTimer = null;
    }
  }

  function schedulePendingPolling() {
    stopPendingPolling();
    if (document.hidden || state.authenticated !== true || !state.quota) return;
    var orders = state.quota.recent_orders || [];
    var hasPending = orders.some(function (o) {
      return o.status === "pending" && (!o.expire_at || new Date(o.expire_at).getTime() > Date.now());
    });
    if (!hasPending) return;
    state.pendingTimer = setTimeout(async function () {
      if (document.hidden) return;
      await loadQuota({ silent: true });
      schedulePendingPolling();
    }, 10000);
  }

  function renderSignedOut() {
    state.authenticated = false;
    state.quota = null;
    stopPendingPolling();
    setBanner("未检测到有效的 DeepTutor 登录态，请先登录原生账号后刷新本页。");
    hideAlert();
    var summary = $("summary");
    if (summary) clear(summary);
    var panel = $("login-panel");
    if (panel) panel.hidden = false;
    var orders = $("orders");
    if (orders) {
      clear(orders);
      var row = document.createElement("tr");
      var cell = el("td", "empty-cell", "登录后查看订单");
      cell.colSpan = 6;
      row.appendChild(cell);
      orders.appendChild(row);
    }
    var ledger = $("ledger");
    if (ledger) {
      clear(ledger);
      var lrow = document.createElement("tr");
      var lcell = el("td", "empty-cell", "登录后查看消费流水");
      lcell.colSpan = 5;
      lrow.appendChild(lcell);
      ledger.appendChild(lrow);
    }
    renderSkus();
  }

  function renderAll(data) {
    state.authenticated = true;
    state.quota = data;
    var panel = $("login-panel");
    if (panel) panel.hidden = true;
    var exp = data.tier_expires_at ? " | 会员到期：" + formatDateTime(data.tier_expires_at) : "";
    setBanner("当前账号：" + String(data.user_id || "") + exp);
    renderSummary(data);
    renderSkus();
    renderOrders(data);
    renderLedger(data);
    renderAlerts(data);
    schedulePendingPolling();
  }

  async function loadQuota(opts) {
    opts = opts || {};
    if (!opts.silent) renderSummarySkeleton();
    try {
      var data = await api("/api/vip/me", { headers: authHeaders() });
      if (!data.authenticated) {
        renderSignedOut();
        return;
      }
      renderAll(data);
    } catch (err) {
      if (opts.silent) return;
      state.authenticated = null;
      renderQuotaError();
      renderSkus();
    }
  }

  async function loadSkus(opts) {
    opts = opts || {};
    if (!opts.silent) {
      state.skusError = false;
      renderSkusSkeleton();
    }
    try {
      var data = await api("/api/vip/skus");
      state.skus = data.skus || [];
      state.skusError = false;
    } catch (err) {
      state.skusError = true;
    }
    renderSkus();
  }

  function idempotencyKeyFor(skuId) {
    // 同一 SKU 的重试复用同一 Idempotency-Key，避免网络重试重复建单；
    // 成功跳转后页面离开，失败保留 key 供重试（服务端终态释放）
    if (!state.idempotencyKeys[skuId]) {
      var rand = "";
      if (window.crypto && window.crypto.randomUUID) {
        rand = window.crypto.randomUUID();
      } else {
        rand = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 14);
      }
      state.idempotencyKeys[skuId] = "vip-" + rand;
    }
    return state.idempotencyKeys[skuId];
  }

  async function buySku(skuId) {
    if (state.busySku) return;
    state.busySku = skuId;
    renderSkus();
    try {
      var data = await api("/api/pay/create", {
        method: "POST",
        headers: Object.assign(
          { "Content-Type": "application/json", "Idempotency-Key": idempotencyKeyFor(skuId) },
          authHeaders()
        ),
        body: JSON.stringify({ sku_id: skuId }),
      });
      if (!data.pay_url) throw new Error("未获取到支付链接");
      window.location.assign(data.pay_url);
    } catch (err) {
      state.busySku = null;
      if (err.status === 401) {
        renderSignedOut();
        showAlert("登录态已失效，请先重新登录 DeepTutor 账号后再购买。", "error");
        return;
      }
      renderSkus();
      showAlert(err.message || "下单失败，请稍后重试。", "error");
    }
  }

  async function resumeOrder(orderNo) {
    if (state.busyOrder) return;
    state.busyOrder = orderNo;
    renderOrders(state.quota || {});
    try {
      var data = await api("/api/pay/resume", {
        method: "POST",
        headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
        body: JSON.stringify({ order_no: orderNo }),
      });
      if (!data.pay_url) throw new Error("未获取到支付链接");
      window.location.assign(data.pay_url);
    } catch (err) {
      state.busyOrder = null;
      renderOrders(state.quota || {});
      if (err.status === 401) {
        renderSignedOut();
        return;
      }
      showAlert(err.message || "获取支付链接失败，请稍后重试。", "error");
      await loadQuota({ silent: true });
    }
  }

  function cleanPaidParam() {
    if (!window.history || !window.history.replaceState) return;
    try {
      var url = new URL(window.location.href);
      url.searchParams.delete("paid");
      window.history.replaceState({}, "", url.pathname + url.search);
    } catch (e) {}
  }

  async function handlePaidReturn() {
    var params = new URLSearchParams(window.location.search);
    var paidOrderNo = params.get("paid");
    if (!paidOrderNo) return;
    stopPendingPolling();
    showAlert("正在确认订单 " + paidOrderNo + " 的支付结果，请稍候…", "info");
    var attempts = 0;

    async function checkOnce() {
      attempts += 1;
      try {
        var data = await api("/api/vip/me", { headers: authHeaders() });
        if (data.authenticated) {
          renderAll(data);
          var order = (data.recent_orders || []).filter(function (o) {
            return o.order_no === paidOrderNo;
          })[0];
          if (order && order.status === "paid") {
            showToast("支付成功，Token 额度已到账。", "success");
            hideAlert();
            cleanPaidParam();
            return true;
          }
          if (order && (order.status === "closed" || order.status === "failed" || order.status === "refunded")) {
            showAlert("订单状态：" + statusText(order) + "。", "warning");
            cleanPaidParam();
            return true;
          }
        } else {
          renderSignedOut();
          return true;
        }
      } catch (e) {}
      if (attempts >= 8) {
        showAlert("支付结果确认中，请稍后刷新页面查看，或到支付渠道确认订单状态。", "info");
        return true;
      }
      return false;
    }

    if (await checkOnce()) return;
    state.paidTimer = setInterval(async function () {
      if (document.hidden) return;
      var done = await checkOnce();
      if (done && state.paidTimer) {
        clearInterval(state.paidTimer);
        state.paidTimer = null;
        schedulePendingPolling();
      }
    }, 2000);
  }

  document.addEventListener("click", function (event) {
    var target = event.target && event.target.closest ? event.target.closest("button[data-action]") : null;
    if (!target || target.disabled) return;
    var action = target.dataset.action;
    if (action === "buy") {
      buySku(target.dataset.sku);
    } else if (action === "resume") {
      resumeOrder(target.dataset.orderNo);
    } else if (action === "retry-skus") {
      loadSkus();
    } else if (action === "retry-quota") {
      loadQuota();
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      stopPendingPolling();
      return;
    }
    if (!state.paidTimer) {
      loadQuota({ silent: true }).then(schedulePendingPolling);
    }
  });

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      loadSkus({ silent: true });
      loadQuota({ silent: true });
    }
  });

  async function init() {
    renderSummarySkeleton();
    renderSkusSkeleton();
    await Promise.all([loadQuota(), loadSkus()]);
    await handlePaidReturn();
    schedulePendingPolling();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
