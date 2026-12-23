/**
 * DeepTutor floating quota widget (/vip/widget.js)
 * Injected into DeepTutor pages via Nginx sub_filter; uses Shadow DOM isolation.
 * Accessibility: real button, focus-visible, aria-label, safe-area and mobile/dark support.
 */
(function () {
  "use strict";
  if (window.__DT_QUOTA_WIDGET_LOADED__) return;
  window.__DT_QUOTA_WIDGET_LOADED__ = true;

  var REFRESH_MS = 30000;
  var UNAUTH_REFRESH_MS = 60000;
  var MAX_BACKOFF_MS = 300000;
  var REQUEST_TIMEOUT_MS = 8000;

  var state = {
    timer: null,
    controller: null,
    backoff: REFRESH_MS,
    lastError: false,
    authenticated: false,
  };

  function findNativeJwt() {
    var keys = ["deeptutor_token", "access_token", "auth_token", "token", "pocketbase_auth", "pb_auth"];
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
          var parsed = JSON.parse(raw);
          if (parsed && typeof parsed.token === "string" && parsed.token.split(".").length === 3) {
            return parsed.token;
          }
        } catch (e2) {}
      } else if (raw.split(".").length === 3) {
        return raw;
      }
    }
    return null;
  }

  function formatTokens(n) {
    var value = Number(n || 0);
    if (!Number.isFinite(value)) return "0";
    if (value >= 1000000) return (value / 1000000).toFixed(2) + "M";
    if (value >= 1000) return (value / 1000).toFixed(1) + "K";
    return String(value);
  }

  var host = document.createElement("div");
  host.id = "dt-quota-floating-host";
  host.style.cssText =
    "position:fixed;right:max(20px,env(safe-area-inset-right));bottom:max(20px,env(safe-area-inset-bottom));z-index:9999;";
  if (document.body) {
    document.body.appendChild(host);
  } else {
    document.addEventListener("DOMContentLoaded", function () {
      document.body.appendChild(host);
    });
  }

  var shadow = host.attachShadow({ mode: "open" });
  shadow.innerHTML = [
    "<style>",
    ".pill {",
    "  display:inline-flex; align-items:center; gap:8px; min-height:44px;",
    "  padding:9px 14px; border-radius:999px; border:1px solid rgba(255,255,255,0.18);",
    "  background:rgba(17,24,39,0.94); color:#f9fafb; font:600 13px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;",
    "  cursor:pointer; box-shadow:0 6px 20px rgba(0,0,0,0.25); transition:transform .15s ease, background .15s ease;",
    "  -webkit-appearance:none; appearance:none; margin:0;",
    "}",
    ".pill:hover { transform:translateY(-2px); background:rgba(31,41,55,0.98); }",
    ".pill:focus-visible { outline:3px solid #93c5fd; outline-offset:2px; }",
    ".pill.error { border-color:#f59e0b; }",
    ".dot { width:8px; height:8px; border-radius:50%; background:#22c55e; flex-shrink:0; }",
    ".dot.low { background:#ef4444; }",
    ".dot.idle { background:#9ca3af; }",
    ".dot.error { background:#f59e0b; }",
    ".tier { background:#1d4ed8; color:#fff; font-size:11px; padding:2px 6px; border-radius:6px; font-weight:700; }",
    ".text { white-space:nowrap; }",
    ".action { color:#bfdbfe; font-weight:700; margin-left:2px; }",
    "@media (max-width:480px) {",
    "  .pill { padding:8px 10px; font-size:12px; gap:6px; }",
    "  .action { display:none; }",
    "}",
    "@media (prefers-color-scheme: dark) {",
    "  .pill { background:rgba(243,244,246,0.96); color:#111827; border-color:rgba(17,24,39,0.25); }",
    "  .pill:hover { background:#ffffff; }",
    "  .tier { background:#1d4ed8; color:#fff; }",
    "  .action { color:#1d4ed8; }",
    "  .dot { box-shadow:0 0 0 1px rgba(17,24,39,0.25); }",
    "}",
    "@media (prefers-reduced-motion: reduce) {",
    "  .pill { transition:none; } .pill:hover { transform:none; }",
    "}",
    "</style>",
    '<button type="button" class="pill" id="pill" aria-label="打开会员与额度中心" title="打开会员与额度中心">',
    '  <span class="dot idle" id="dot" aria-hidden="true"></span>',
    '  <span class="tier" id="tier">额度</span>',
    '  <span class="text" id="bal">加载中…</span>',
    '  <span class="action" id="action">充值</span>',
    "</button>",
  ].join("\n");

  var pill = shadow.getElementById("pill");
  var dot = shadow.getElementById("dot");
  var tierEl = shadow.getElementById("tier");
  var balEl = shadow.getElementById("bal");
  var actionEl = shadow.getElementById("action");

  function clearTimer() {
    if (state.timer) {
      clearTimeout(state.timer);
      state.timer = null;
    }
  }

  function schedule(delay) {
    clearTimer();
    if (document.hidden) return;
    state.timer = setTimeout(function () { refresh(); }, delay);
  }

  function setPill(opts) {
    dot.className = "dot" + (opts.dot ? " " + opts.dot : "");
    tierEl.textContent = opts.tier;
    balEl.textContent = opts.text;
    actionEl.textContent = opts.action;
    if (opts.error) {
      pill.classList.add("error");
    } else {
      pill.classList.remove("error");
    }
    pill.setAttribute("aria-label", opts.label);
    pill.title = opts.label;
  }

  async function refresh() {
    clearTimer();
    if (document.hidden) return;
    if (state.controller) state.controller.abort();
    var ctrl = new AbortController();
    state.controller = ctrl;
    var timeout = setTimeout(function () { ctrl.abort(); }, REQUEST_TIMEOUT_MS);
    try {
      var headers = {};
      var jwt = findNativeJwt();
      if (jwt) headers.Authorization = "Bearer " + jwt;
      var resp = await fetch("/api/vip/summary", {
        credentials: "include",
        headers: headers,
        cache: "no-store",
        signal: ctrl.signal,
      });
      clearTimeout(timeout);
      if (!resp.ok) throw new Error("http " + resp.status);
      var data = await resp.json();
      if (!data.authenticated) {
        state.authenticated = false;
        state.lastError = false;
        state.backoff = REFRESH_MS;
        setPill({
          dot: "idle",
          tier: "未登录",
          text: "登录 / 开通",
          action: "登录",
          label: "未登录，点击打开会员与额度中心",
          error: false,
        });
        schedule(UNAUTH_REFRESH_MS);
        return;
      }
      var bal = Number(data.token_balance || 0);
      var threshold = Number(data.low_balance_threshold || 5000);
      var low = bal <= threshold;
      state.authenticated = true;
      state.lastError = false;
      state.backoff = REFRESH_MS;
      setPill({
        dot: low ? "low" : "",
        tier: String(data.tier || "free").toUpperCase(),
        text: "余 " + formatTokens(bal) + (low ? " · 余额不足" : ""),
        action: "充值",
        label: "打开会员与额度中心，当前余额 " + bal + " Token" + (low ? "，余额不足" : ""),
        error: false,
      });
      schedule(REFRESH_MS);
    } catch (err) {
      clearTimeout(timeout);
      if (err && err.name === "AbortError" && document.hidden) return;
      state.lastError = true;
      setPill({
        dot: "error",
        tier: "额度",
        text: "暂不可用 · 点击重试",
        action: "重试",
        label: "额度暂不可用，点击重试",
        error: true,
      });
      state.backoff = Math.min(MAX_BACKOFF_MS, Math.max(REFRESH_MS, state.backoff * 2));
      schedule(state.backoff);
    } finally {
      if (state.controller === ctrl) state.controller = null;
    }
  }

  pill.addEventListener("click", function () {
    if (state.lastError) {
      state.backoff = REFRESH_MS;
      refresh();
      return;
    }
    window.location.href = "/vip";
  });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      clearTimer();
      if (state.controller) state.controller.abort();
      return;
    }
    refresh();
  });

  refresh();
})();
