/**
 * DeepTutor 零侵入右下角额度悬浮球 (/vip/widget.js)
 * 通过 Nginx sub_filter 自动注入到 DeepTutor 页面，无需修改 Next.js 源码。
 * 自动兼容 DeepTutor 原生账号（Cookie 或 localStorage JWT）。
 */
(function () {
  if (window.__DT_QUOTA_WIDGET_LOADED__) return;
  window.__DT_QUOTA_WIDGET_LOADED__ = true;

  // 自动嗅探 localStorage 中 DeepTutor / PocketBase 原生登录 JWT
  function findNativeJwt() {
    const knownKeys = [
      "deeptutor_token",
      "access_token",
      "auth_token",
      "token",
      "pocketbase_auth",
      "pb_auth",
    ];
    for (const key of knownKeys) {
      const raw = localStorage.getItem(key);
      if (!raw) continue;
      if (raw.startsWith("{")) {
        try {
          const parsed = JSON.parse(raw);
          if (parsed && parsed.token && parsed.token.split(".").length === 3) {
            return parsed.token;
          }
        } catch (e) {}
      } else if (raw.split(".").length === 3) {
        return raw;
      }
    }
    return null;
  }

  function formatTokens(n) {
    if (n >= 1000000) return (n / 1000000).toFixed(2) + "M";
    if (n >= 1000) return (n / 1000).toFixed(1) + "K";
    return String(n);
  }

  // 创建悬浮球样式与 DOM（使用 Shadow DOM 彻底隔离，防止污染 DeepTutor 原生样式）
  const host = document.createElement("div");
  host.id = "dt-quota-floating-host";
  host.style.cssText = "position:fixed;right:20px;bottom:20px;z-index:2147483647;";
  document.body.appendChild(host);

  const shadow = host.attachShadow({ mode: "open" });
  shadow.innerHTML = `
    <style>
      .pill {
        display: flex; align-items: center; gap: 8px;
        background: rgba(17, 24, 39, 0.92); color: #f9fafb;
        padding: 9px 14px; border-radius: 999px;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        font-size: 13px; cursor: pointer; user-select: none;
        box-shadow: 0 6px 20px rgba(0, 0, 0, 0.22);
        border: 1px solid rgba(255, 255, 255, 0.14);
        transition: transform 0.15s ease, background 0.15s ease;
      }
      .pill:hover { transform: translateY(-2px); background: rgba(31, 41, 55, 0.98); }
      .dot { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; flex-shrink: 0; }
      .dot.low { background: #ef4444; }
      .tier { background: #2563eb; color: #fff; font-size: 11px; padding: 1px 6px; border-radius: 6px; font-weight: 600; }
      .btn { color: #93c5fd; font-weight: 600; margin-left: 2px; }
    </style>
    <div class="pill" id="pill" title="点击打开会员与额度中心">
      <span class="dot" id="dot"></span>
      <span class="tier" id="tier">额度</span>
      <span id="bal">加载中...</span>
      <span class="btn">充值</span>
    </div>
  `;

  const pill = shadow.getElementById("pill");
  const dot = shadow.getElementById("dot");
  const tierEl = shadow.getElementById("tier");
  const balEl = shadow.getElementById("bal");

  pill.addEventListener("click", () => {
    window.open("/vip", "_blank");
  });

  async function refreshQuota() {
    try {
      const headers = {};
      const jwt = findNativeJwt();
      if (jwt) headers["Authorization"] = "Bearer " + jwt;

      const resp = await fetch("/api/vip/me", {
        credentials: "include",
        headers,
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data.authenticated) {
        tierEl.textContent = "未登录";
        balEl.textContent = "请先登录";
        dot.classList.add("low");
        return;
      }
      tierEl.textContent = (data.tier || "free").toUpperCase();
      balEl.textContent = "余 " + formatTokens(data.token_balance || 0);
      if ((data.token_balance || 0) <= 5000) {
        dot.classList.add("low");
      } else {
        dot.classList.remove("low");
      }
    } catch (e) {
      balEl.textContent = "额度中心";
    }
  }

  refreshQuota();
  // 每 30 秒静默刷新一次余额，窗口切回前台时也刷新
  setInterval(refreshQuota, 30000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshQuota();
  });
})();
