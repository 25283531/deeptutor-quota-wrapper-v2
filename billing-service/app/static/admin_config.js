"use strict";
// 批N3 管理配置页：Admin Key 只存页面内存；写操作先取 CSRF token。
let version = 0;
const $ = (id) => document.getElementById(id);
function headers(extra) {
  return Object.assign({"X-Admin-Key": $("key").value,
                        "Content-Type": "application/json"}, extra || {});
}
async function call(method, path, body, csrf) {
  const h = headers(csrf ? {"X-CSRF-Token": csrf} : null);
  const resp = await fetch(path, {method, headers: h,
    body: body === undefined ? undefined : JSON.stringify(body)});
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || ("HTTP " + resp.status));
  return data;
}
async function csrf() {
  return (await call("POST", "/api/admin/config/csrf", {})).csrf_token;
}
function showErr(e) { $("err").textContent = String(e.message || e); $("ok").textContent = ""; }
function showOk(t) { $("ok").textContent = t; $("err").textContent = ""; }

$("load").addEventListener("click", async () => {
  try {
    const data = await call("GET", "/api/admin/config");
    version = data.version;
    $("state").value = JSON.stringify(data.state, null, 2);
    $("meta").textContent = "version=" + version +
      " reload=" + (data.reload_configured ? "已配置端点" : "未配置（生成后待重启）");
    const box = $("keys"); box.textContent = "";
    for (const p of data.state.providers) {
      const st = data.key_status[p.name] || {};
      const label = document.createElement("label");
      label.textContent = p.name + " key（" +
        (st.key_set ? "已设置 " + (st.key_updated_at || "") : "未设置") +
        "，留空保留） ";
      const input = document.createElement("input");
      input.type = "password"; input.autocomplete = "off";
      input.dataset.provider = p.name; input.className = "provider-key";
      label.appendChild(input); box.appendChild(label);
    }
    showOk("已加载");
  } catch (e) { showErr(e); }
});

$("save").addEventListener("click", async () => {
  try {
    const state = JSON.parse($("state").value);
    const providerKeys = {};
    document.querySelectorAll(".provider-key").forEach((el) => {
      if (el.value) providerKeys[el.dataset.provider] = el.value;
    });
    const data = await call("PUT", "/api/admin/config",
      {expected_version: version, state, provider_keys: providerKeys},
      await csrf());
    version = data.version;
    showOk("已保存 version=" + version + " pricing=" + data.pricing_version +
           " reload=" + data.reload_status);
  } catch (e) { showErr(e); }
});

$("test").addEventListener("click", async () => {
  try {
    const data = await call("POST", "/api/admin/config/test-connection",
      {api_base: $("test-base").value, api_key: $("test-key").value,
       provider_name: $("test-provider").value}, await csrf());
    showOk("测试 " + data.host + " status=" + data.status_code +
           " ok=" + data.ok);
  } catch (e) { showErr(e); }
});
