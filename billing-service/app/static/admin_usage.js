// 批3 管理员用量页脚本（外置文件，CSP script-src 'self' 下可加载；
// 内联脚本会被 CSP 拦截）。Admin Key 只存页面内存，不落 storage。
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function table(title, key, rows) {
  if (!rows.length) return `<h2>${title}</h2><p>无数据</p>`;
  const body = rows.map(r => `<tr><td>${esc(r[key])}</td><td>${r.calls}</td>` +
    `<td>${r.weighted_tokens}</td><td>${(r.weighted_share*100).toFixed(1)}%</td>` +
    `<td>${r.avg_weighted_per_call}</td><td>${(r.min_charge_hit_rate*100).toFixed(1)}%</td></tr>`).join("");
  return `<h2>${title}</h2><table><tr><th>${key}</th><th>调用量</th><th>weighted</th>` +
    `<th>weighted占比</th><th>单次均值</th><th>最低消费命中率</th></tr>${body}</table>`;
}
document.getElementById("load").addEventListener("click", async () => {
  const err = document.getElementById("err"), out = document.getElementById("out");
  err.textContent = ""; out.innerHTML = "";
  const days = Math.min(90, Math.max(1, parseInt(document.getElementById("days").value) || 7));
  const gran = document.getElementById("gran").value;
  const resp = await fetch(`/api/admin/usage_stats?days=${days}&granularity=${gran}`,
    {headers: {"X-Admin-Key": document.getElementById("key").value}});
  if (!resp.ok) { err.textContent = `请求失败：HTTP ${resp.status}`; return; }
  const d = await resp.json();
  out.innerHTML = `<p>近 ${d.days} 天（UTC）：调用 ${d.totals.calls}，weighted ` +
    `${d.totals.weighted_tokens}，用户 ${d.totals.distinct_users}</p>` +
    table("按模型", "model", d.by_model) + table("按功能", "feature", d.by_feature) +
    table("按用户（Top）", "user_id", d.by_user) + table("按时间", "bucket", d.by_time);
});
