import { attachKeyboardWedge, beep, canLiveCamera, canSerial, connectSerial, detectFile, startCamera } from "/static/scanner.js";
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const state = { items: [], results: [], active: -1, health: null, ctrl: null, unknown: [], assign: null,
                stopCam: null, pairCtrl: null, stopSerial: null };
const SRC = { phone: "手機", pos: "POS", "serial-bridge": "序列埠橋接", device: "外部裝置" };
const short = c => c.length > 40 ? c.slice(0, 40) + "…" : c;
const SEV = {major:"重大", moderate:"中度", minor:"輕微"};

localStorage.removeItem("twddi_key");  // 舊版把存取碼存在 localStorage，改用 HttpOnly cookie 後清掉
const JSON_HDR = {"Content-Type":"application/json"};
let loginP = null;
// 存取碼只送一次給伺服器換 HttpOnly cookie；JavaScript 讀不到，也不存在瀏覽器儲存區
function login(){
  return loginP ??= (async () => {
    try {
      for (let i = 0; i < 3; i++) {
        const k = prompt(i ? "存取碼錯誤，請重新輸入" : "請輸入存取碼"); if (!k) return false;
        const r = await fetch("/api/session", { method: "POST", headers: JSON_HDR, body: JSON.stringify({ key: k }) });
        if (r.ok) return true;
        if (r.status === 429) { toast("嘗試太頻繁，請稍後再試", true); return false; }
      }
      return false;
    } finally { setTimeout(() => { loginP = null; }, 0); }
  })();
}
async function call(path, opts={}){
  let r = await fetch(path, { ...opts, headers: JSON_HDR });
  if (r.status === 401 && await login()) r = await fetch(path, { ...opts, headers: JSON_HDR });
  return r;
}
async function api(path, opts={}){
  const r = await call(path, opts);
  if (!r.ok) {
    let msg = await r.text();
    try { msg = JSON.parse(msg).detail || msg; } catch (e) { /* 純文字 */ }
    throw new Error(`${r.status} ${typeof msg === "string" ? msg : JSON.stringify(msg)}`);
  }
  return r.json();
}

async function loadHealth(){
  try {
    const h = state.health = await api("/api/health");
    const p = h.provider, MODE = { mock: "模擬資料", token: "Token 驗證", key: "API key", table: `${p.rows ?? ""} 組` };
    // 資料來源名稱依 DDI_PROVIDER 顯示（textContent，不經 innerHTML）
    for (const [cls, v] of [["srcName", p.name], ["srcLabel", p.label], ["srcMissing", p.missing_phrase], ["srcCover", p.coverage_phrase]])
      document.querySelectorAll("." + cls).forEach(el => { el.textContent = v; });
    $("#pills").innerHTML = [
      `<span class="pill ${p.mode==="mock"?"off":"ok"}">${esc(p.name)} ${esc(MODE[p.mode] ?? p.mode)}${p.scope ? " · " + esc(p.scope) : ""}</span>`,
      `<span class="pill ${h.medgemma?"ok":"off"}">MedGemma ${h.medgemma?"已連線設定":"未啟用"}</span>`,
      `<span class="pill">台灣藥品 ${h.tw_drugs.toLocaleString()} 筆</span>`,
    ].join("");
    $("#aiBtn").disabled = !h.medgemma; $("#tr").disabled = !h.medgemma;
    if (h.access_key_required && !h.signed_in) await login();  // 開頁就先登入，避免打到一半才問
  } catch(e) { $("#pills").innerHTML = `<span class="pill off">伺服器未連線</span>`; }
}

/* ---------- 搜尋 ---------- */
let timer;
$("#q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => search(false), 120); });
$("#aiBtn").addEventListener("click", () => search(true));
async function search(ai){
  const q = $("#q").value.trim();
  if (!q) { hideDD(); return; }
  state.ctrl?.abort(); state.ctrl = new AbortController();
  if (ai) $("#dd").innerHTML = `<div class="opt">MedGemma 解析中…</div>`, $("#dd").classList.add("show");
  try {
    const r = await call(`/api/search?q=${encodeURIComponent(q.slice(0, 100))}&ai=${ai?1:0}`, {signal: state.ctrl.signal});
    if (!r.ok) throw new Error(`${r.status}`);
    const data = await r.json();
    state.results = data.results || []; state.active = state.results.length ? 0 : -1;
    renderDD(q, ai);
  } catch(e) { if (e.name !== "AbortError") { state.results = []; hideDD(); toast("搜尋失敗：" + e.message, true); } }
}
function renderDD(q, ai){
  const dd = $("#dd");
  if (!state.results.length) {
    dd.innerHTML = `<div class="opt" data-free="1">找不到「${esc(q)}」${state.health?.medgemma && !ai ? "，可按「AI 解析」" : ""}<div class="en">Enter：仍以文字「${esc(q)}」加入，由伺服器解析</div></div>`;
  } else {
    dd.innerHTML = state.results.map((r, i) => `
      <div class="opt ${i===state.active?"active":""}" data-i="${i}" role="option">
        <span class="score">${r.ai ? '<span class="tag">AI</span>' : esc(r.score)}</span>
        <div class="zh">${esc(r.name_zh || r.label)}</div>
        ${r.name_en ? `<div class="en">${esc(r.name_en)}</div>` : ""}
        <div class="meta">${esc((r.ingredients||[]).join(" + "))}${r.atc ? " · " + esc(r.atc) : ""}</div>
      </div>`).join("");
  }
  dd.classList.add("show");
}
function hideDD(){ $("#dd").classList.remove("show"); }
$("#dd").addEventListener("mousedown", e => {
  const o = e.target.closest(".opt"); if (!o) return; e.preventDefault();
  if (o.dataset.free) addFree($("#q").value.trim()); else pick(+o.dataset.i);
});
$("#q").addEventListener("keydown", e => {
  const n = state.results.length;
  if (e.key === "ArrowDown" && n) { state.active = (state.active + 1) % n; renderDD($("#q").value, false); e.preventDefault(); }
  else if (e.key === "ArrowUp" && n) { state.active = (state.active - 1 + n) % n; renderDD($("#q").value, false); e.preventDefault(); }
  else if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { run(); }
  else if (e.key === "Enter") { e.preventDefault(); if (state.active >= 0 && n) pick(state.active); else if ($("#q").value.trim()) addFree($("#q").value.trim()); }
  else if (e.key === "Escape") hideDD();
});
$("#q").addEventListener("blur", () => setTimeout(hideDD, 150));

// auto：不是使用者從下拉選單親自選的（批次貼上、條碼品名比對）→ 帶原始輸入給伺服器評估，必要時要求確認
function itemFrom(r, auto=null){
  return { id: r.id, query: r.id ? null : (r.query || r.label), label: r.name_zh || r.label, en: r.name_en || "",
           ingredients: r.ingredients || [], atc: r.atc || "", ai: !!r.ai,
           input: auto ? auto.input : "", low: !!(auto && auto.low), why: auto ? auto.why || "" : "", confirmed: false };
}
async function pick(i){
  const r = state.results[i];
  if (state.assign) {
    const a = state.assign;
    if (!r.id) { toast("AI 推測項目沒有對應的藥品檔資料，無法記住條碼", true); }
    else {
      try {
        await api("/api/barcode/learn", { method: "POST", body: JSON.stringify({ code: a.code, id: r.id }) });
        toast(`已記住：條碼 ${short(a.code)} → ${r.name_zh || r.label}，下次自動對應`);
        state.unknown = state.unknown.filter(u => u.code !== a.code); renderUnknown();
      } catch (e) { toast("無法記住此條碼：" + e.message, true); }
    }
    setAssign(null);
    add({ ...itemFrom(r), barcode: a.parsed?.gtin ? `GTIN ${a.parsed.gtin}` : a.code, expiry: a.parsed?.expiry || "" });
    return;
  }
  add(itemFrom(state.results[i]));
}
function addFree(q){ add({ id: null, query: q, label: q, en: "", ingredients: [], atc: "", ai: false, low: false, free: true, input: q }); }
function add(it, resetInput=true){
  if (it.id && state.items.some(x => x.id === it.id)) { if (resetInput) reset(); return false; }
  state.items.push(it); if (resetInput) reset(); renderSel(); return true;
}
function reset(){ $("#q").value = ""; state.results = []; hideDD(); $("#q").focus(); }
function renderSel(){
  $("#selEmpty").style.display = state.items.length ? "none" : "";
  $("#sel").innerHTML = state.items.map((it, i) => `
    <li class="sel"><div class="body">
      <div><b>${esc(it.label)}</b>${it.ai ? '<span class="tag">AI</span>' : ""}${it.free ? '<span class="tag low">待伺服器解析</span>' : it.low && !it.confirmed ? '<span class="tag low">請確認</span>' : it.confirmed ? '<span class="tag">已確認</span>' : ""}</div>
      ${it.input && it.input !== it.label ? `<div class="en">輸入「${esc(it.input)}」${it.why ? "：" + esc(it.why) : ""}</div>` : ""}
      ${it.low && !it.confirmed ? `<div><button class="link" data-ok="${i}">對應正確，確認</button></div>` : ""}
      ${it.en ? `<div class="en">${esc(it.en)}</div>` : ""}
      ${it.ingredients.length ? `<div class="meta">${esc(it.ingredients.join(" + "))}${it.atc ? " · " + esc(it.atc) : ""}</div>` : ""}
      ${it.barcode ? `<div class="bc">條碼 ${esc(short(it.barcode))}${it.expiry ? " · 效期 " + esc(it.expiry) : ""}${it.expiry && it.expiry < new Date().toISOString().slice(0, 7) ? ' <span class="tag low">已過效期</span>' : ""}</div>` : ""}
    </div><button class="x" data-i="${i}" title="移除">×</button></li>`).join("");
}
$("#sel").addEventListener("click", e => {
  const b = e.target.closest(".x"); if (b) { state.items.splice(+b.dataset.i, 1); renderSel(); return; }
  const ok = e.target.closest("[data-ok]"); if (ok) { state.items[+ok.dataset.ok].confirmed = true; renderSel(); }
});
$("#clear").addEventListener("click", () => { state.items = []; state.unknown = []; renderUnknown(); setAssign(null); renderSel(); $("#out").innerHTML = '<div class="placeholder">加入兩個以上藥品後按「檢查交互作用」</div>'; });

/* ---------- 批次加入 ---------- */
$("#bulkBtn").addEventListener("click", async () => {
  const lines = $("#bulk").value.split(/\n+/).map(s => s.trim()).filter(Boolean);
  let ok = 0, unsure = 0;
  await Promise.all(lines.map(async (line, k) => {
    const data = await api(`/api/search?q=${encodeURIComponent(line.slice(0, 100))}&limit=5`);
    const r = (data.results || [])[0];
    if (r && r.id && r.score >= 70) {
      const low = r.confirm || r.score < 88;
      return {k, it: itemFrom(r, { input: line, low, why: r.confirm_reason || (low ? `比對分數 ${r.score}` : "") })};
    }
    return {k, it: { id: null, query: line, label: line, en: "", ingredients: [], atc: "", free: true, input: line }};
  })).then(list => list.sort((a, b) => a.k - b.k).forEach(({it}) => { if (add(it, false)) it.low || it.free ? unsure++ : ok++; }));
  reset();
  $("#bulkMsg").textContent = `已加入 ${ok + unsure} 項${unsure ? `，其中 ${unsure} 項為自動對應，請逐項確認` : ""}`;
  $("#bulk").value = "";
});

/* ---------- 查詢 ---------- */
$("#go").addEventListener("click", () => run());
function payload(it){
  if (!it.id) return { query: it.query };
  return it.input ? { id: it.id, query: it.input.slice(0, 200), confirmed: !!it.confirmed } : { id: it.id };
}
async function run(force=false){
  if (state.items.length < 2) { $("#out").innerHTML = '<div class="placeholder">請至少加入兩個藥品</div>'; return; }
  const pending = state.items.map((it, i) => ({ it, i })).filter(x => x.it.low && !x.it.confirmed);
  if (pending.length && !force) {  // 自動對應（模糊、AI、條碼品名比對）先請使用者確認，避免對錯藥
    $("#out").innerHTML = `<div class="box warn"><b>查詢前請確認以下自動對應</b><ul>${pending.map(({ it, i }) =>
      `<li>第 ${i + 1} 項：輸入「${esc(it.input)}」→ <b>${esc(it.label)}</b>${it.ingredients.length ? `（${esc(it.ingredients.join(" + "))}）` : ""}${it.why ? `<div class="en">${esc(it.why)}</div>` : ""}</li>`).join("")}</ul>
      <div class="row" style="margin-top:8px"><button id="okAll">以上對應正確，查詢</button><button class="link" id="fix">返回修改</button></div></div>`;
    $("#okAll").onclick = () => { pending.forEach(({ it }) => { it.confirmed = true; }); renderSel(); run(true); };
    $("#fix").onclick = () => { $("#out").innerHTML = '<div class="placeholder">請在左側移除對錯的項目，或重新搜尋加入</div>'; };
    return;
  }
  const btn = $("#go"); btn.disabled = true; btn.innerHTML = '<span class="spinner"></span>查詢中…';
  try {
    const res = await api("/api/ddi", { method: "POST", body: JSON.stringify({
      items: state.items.map(payload), translate: $("#tr").checked }) });
    renderOut(res);
  } catch(e) {
    $("#out").innerHTML = `<div class="box err">查詢失敗：${esc(e.message)}</div>`;
  } finally { btn.disabled = false; btn.textContent = "檢查交互作用"; }
}
function annot(s){
  return esc(s).replace(/〔([^〕]*)〕/g, '<span class="tw">〔$1〕</span>').replace(/\*/g, '<span class="star">*</span>');
}
function pairSide(x){
  const star = x.surrogate ? '<span class="star">*</span>' : "";
  return `${esc(x.tw_short)}${star} <span class="en">(${esc(x.ingredient)}${x.surrogate ? ` → ${esc(x.ref_name)}，替代信心${esc(x.surrogate_confidence || "低")}` : ""})</span>`;
}
function renderOut(res){
  const c = res.counts || {}, n = res.interactions.length, pv = res.provider || {};
  let h = `<div class="summary">
    ${["major","moderate","minor"].map(k => `<span class="count sev-${k}">${SEV[k]} ${c[k]||0}</span>`).join("")}
    ${n === 0 ? `<span class="count sev-unknown">${esc(pv.name)} 未列出交互作用</span>` : ""}
    <span class="src">${[esc(res.source), esc(res.region), pv.remote ? `API 請求 ${Number(res.api_requests) || 0} 次` : "",
      `${Number(res.timing_ms.total) || 0} ms`].filter(Boolean).join(" · ")}</span></div>`;
  if (res.errors.length) h += `<div class="box err"><b>錯誤</b><ul>${res.errors.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
  if (res.warnings.length) h += `<div class="box warn"><b>注意</b><ul>${res.warnings.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
  h += res.interactions.map(r => `
    <div class="ix ${esc(r.severity)}">
      <div class="hd"><span class="badge sev-${SEV[r.severity] ? esc(r.severity) : "unknown"}">${esc(r.severity_zh)}</span>
        ${r.severity_raw && r.severity_raw.toLowerCase() !== r.severity ? `<span class="ev">原始分級 ${esc(r.severity_raw)}</span>` : ""}
        <span class="pair">${pairSide(r.a)} ↔ ${pairSide(r.b)}</span></div>
      <p class="desc">${annot(r.description_annotated)}</p>
      ${r.description_zh ? `<p class="zh">${esc(r.description_zh)}</p>` : ""}
      ${r.management ? `<p class="mg"><b>處置：</b>${esc(r.management)}</p>` : ""}
      ${r.extended_description ? `<details><summary>詳細說明</summary><p class="mg">${esc(r.extended_description)}</p></details>` : ""}
      ${r.evidence_level || r.marked ? `<div class="ev">${r.evidence_level ? "證據等級 " + esc(r.evidence_level) : ""}${r.marked ? '　<span class="star">* 含替代藥推估</span>' : ""}</div>` : ""}
    </div>`).join("");
  if (res.footnotes.length) h += `<div class="box subst">${res.footnotes.map(x => `<div>${annot(x)}</div>`).join("")}</div>`;
  const ST = { direct: "直接對應", surrogate: "替代*", unresolved: "無法對應" };
  const how = inp => `${esc(inp.match_zh)}${inp.match_score != null ? " " + esc(inp.match_score) : ""}` +
    (inp.confirm ? '<span class="tag low">請確認</span>' : inp.confirmed ? '<span class="tag">已確認</span>' : "");
  const open = res.inputs.some(i => i.confirm || i.ingredients.some(g => g.status !== "direct"));
  h += `<details ${open ? "open" : ""}><summary>藥品對應明細</summary>
    <table><thead><tr><th>台灣品名</th><th class="how">對應方式</th><th>成分</th><th>ATC</th><th>${esc(pv.name)}</th><th>狀態</th></tr></thead><tbody>
    ${res.inputs.flatMap(inp => (inp.ingredients.length ? inp.ingredients : [null]).map((g, j) => `<tr>
      <td>${j ? "" : esc(inp.tw ? inp.tw.label : inp.label) + (inp.tw && inp.query !== inp.tw.label ? `<div class="en">輸入：${esc(inp.query)}</div>` : "")}</td>
      <td class="how">${j ? "" : how(inp)}</td>
      <td>${g ? esc(g.display) : "—"}</td>
      <td class="meta">${g ? esc(g.atc) + (g.status === "surrogate" ? `<div>→ ${esc(g.surrogate_atc || "未知")}</div>` : "") : ""}</td>
      <td class="meta">${g && g.ref_id ? esc(g.ref_name) + (g.ref_id.toLowerCase() !== g.ref_name.toLowerCase() ? " " + esc(g.ref_id) : "") : "—"}</td>
      <td class="st st-${g ? esc(g.status) : "unresolved"}" title="${g ? esc(g.surrogate_method || g.note) : ""}">${g ? esc(ST[g.status] || g.status) : "找不到"}${
        g && g.status === "surrogate" ? `<div class="en">${esc(g.surrogate_basis_zh)}・信心${esc(g.surrogate_confidence)}</div>` : ""}</td></tr>`)).join("")}
    </tbody></table></details>`;
  $("#out").innerHTML = h;
}

/* ---------- 條碼輸入 ---------- */
function toast(msg, warn=false){
  const t = document.createElement("div"); t.className = "toast" + (warn ? " warn" : ""); t.textContent = msg;
  $("#toasts").appendChild(t); setTimeout(() => t.remove(), 4000);
}
async function handleScan(code, source){
  try { handleResult(await api(`/api/barcode?code=${encodeURIComponent(code)}`), source); }
  catch (e) { toast("條碼查詢失敗：" + e.message, true); }
}
function handleResult(res, source){
  if (res.matches.length) {
    beep(true);
    const p = res.parsed, bc = p.gtin ? `GTIN ${p.gtin}${p.lot ? " · 批號 " + p.lot : ""}` : res.code;
    const auto = m => m.confirm ? { input: res.code, low: true, why: `條碼沒有精確對應，以${m.via}` } : null;
    const added = res.matches.filter(m => add({ ...itemFrom(m, auto(m)), barcode: bc, expiry: p.expiry || "" }, false));
    toast(added.length ? `${source}：已加入 ${added.map(m => m.name_zh || m.label).join("、")}`
                       : `${source}：${res.matches.map(m => m.name_zh || m.label).join("、")} 已在清單中`);
  } else {
    beep(false);
    if (!state.unknown.some(u => u.code === res.code)) state.unknown.push({ code: res.code, parsed: res.parsed, learnable: res.learnable });
    renderUnknown();
    toast(`${source}：未知條碼 ${short(res.code)}，請指定藥品`, true);
  }
}
function renderUnknown(){
  const box = $("#unknown");
  box.hidden = !state.unknown.length;
  box.innerHTML = "<b>尚未對應的條碼</b>" + state.unknown.map((u, i) => `
    <div class="u"><span class="meta">${esc(short(u.code))}${u.parsed.gtin ? " · GTIN" : ""}</span>
    <span>${u.learnable ? `<button class="link" data-a="${i}">指定藥品</button>` : '<span class="hint">內容不是產品代碼，請直接搜尋</span>'}
    <button class="link" data-d="${i}">略過</button></span></div>`).join("");
}
$("#unknown").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.a) setAssign(state.unknown[+b.dataset.a]);
  if (b.dataset.d) { state.unknown.splice(+b.dataset.d, 1); renderUnknown(); }
});
function setAssign(u){
  state.assign = u; const box = $("#assign"); box.hidden = !u;
  if (u) {
    box.innerHTML = `為條碼 <span class="meta">${esc(short(u.code))}</span> 指定藥品：請在上方搜尋並選擇，系統會記住，下次自動對應。 <button class="link" id="assignCancel">取消</button>`;
    $("#assignCancel").onclick = () => setAssign(null);
    $("#q").focus();
  }
}

// 1) USB / 藍牙條碼槍
attachKeyboardWedge((code, src) => handleScan(code, src),
  { onImeBlocked: () => toast("條碼槍輸入被中文輸入法攔截，請切換成英文輸入後再掃描", true) });

// 2) 相機
$("#camBtn").addEventListener("click", async () => {
  if (!canLiveCamera()) { toast("目前不是 HTTPS 連線，瀏覽器不允許即時相機；請用「拍照辨識」或設定 HTTPS", true); return; }
  $("#camModal").classList.add("show"); $("#camMsg").textContent = "啟動相機中…";
  try {
    state.stopCam = await startCamera($("#video"), code => handleScan(code, "相機"));
    $("#camMsg").textContent = "把條碼放在畫面中央；辨識成功會「嗶」一聲並自動加入，可連續掃描。";
  } catch (e) { $("#camMsg").textContent = "無法開啟相機：" + e.message; }
});
function closeCam(){ state.stopCam?.(); state.stopCam = null; $("#camModal").classList.remove("show"); }
$("#camClose").addEventListener("click", closeCam);

// 3) 拍照 / 圖片
$("#photo").addEventListener("change", async e => {
  const f = e.target.files[0]; e.target.value = ""; if (!f) return;
  toast("辨識照片中…");
  try {
    const found = await detectFile(f);
    if (!found.length) { beep(false); toast("照片中找不到條碼：請靠近、對焦、避免反光後重拍", true); return; }
    for (const r of found) await handleScan(r.code, "照片");
  } catch (err) { toast("辨識失敗：" + err.message, true); }
});

// 4) 序列埠條碼槍
if (canSerial()) $("#serialBtn").hidden = false;
$("#serialBtn").addEventListener("click", async () => {
  if (state.stopSerial) { await state.stopSerial(); state.stopSerial = null; $("#serialStat").hidden = true; $("#serialBtn").textContent = "序列埠條碼槍"; return; }
  const baud = parseInt(prompt("鮑率（baud rate，依條碼槍設定）", "9600") || "", 10); if (!baud) return;
  try {
    state.stopSerial = await connectSerial((code, src) => handleScan(code, src), baud);
    $("#serialStat").hidden = false; $("#serialStat").innerHTML = `<span><span class="dot on"></span>序列埠條碼槍：已連線（${baud}）</span>`;
    $("#serialBtn").textContent = "中斷序列埠";
  } catch (e) { if (e.name !== "NotFoundError") toast("序列埠連線失敗：" + e.message, true); }
});

// 5) 手機 / POS 配對（掃描結果由伺服器即時推送）
function setPairStat(on, text){
  $("#pairStat").hidden = false;
  $("#pairStat").innerHTML = `<span class="dot ${on ? "on" : ""}"></span>手機 / POS 配對：${esc(text)}`;
  const ps = $("#pairStatus"); if (ps) ps.innerHTML = $("#pairStat").innerHTML;
}
async function listen(ch){
  state.pairCtrl?.abort();
  const ctrl = state.pairCtrl = new AbortController();
  while (!ctrl.signal.aborted) {
    try {
      const r = await fetch(`/api/scan/${ch.channel}/events`, { headers: { "X-Channel-Token": ch.token }, signal: ctrl.signal });
      if (r.status === 403) { sessionStorage.removeItem("twddi_pair"); setPairStat(false, "配對已過期，請重新配對"); state.pairCtrl = null; return; }
      setPairStat(true, "等待手機或 POS 掃描");
      const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read(); if (done) break;
        buf += value; let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const block = buf.slice(0, i); buf = buf.slice(i + 2);
          const ev = /^event: (\w+)/m.exec(block)?.[1], data = /^data: (.*)$/m.exec(block)?.[1];
          if (ev === "scan" && data) { const res = JSON.parse(data); handleResult(res, SRC[res.source] || res.source || "手機"); }
        }
      }
    } catch (e) { if (ctrl.signal.aborted) return; }
    setPairStat(false, "連線中斷，重新連線中…");
    await new Promise(r => setTimeout(r, 2000));
  }
}
async function openPair(fresh=false){
  $("#pairModal").classList.add("show");
  let ch = fresh ? null : JSON.parse(sessionStorage.getItem("twddi_pair") || "null");
  try {
    if (!ch) { ch = await api("/api/scan/channel", { method: "POST" }); sessionStorage.setItem("twddi_pair", JSON.stringify(ch)); listen(ch); }
    else if (!state.pairCtrl) listen(ch);
  } catch (e) { $("#pairBody").textContent = "無法建立配對：" + e.message; return; }
  const curl = `curl -X POST ${location.origin}/api/scan/${ch.channel} -H "X-Channel-Token: ${ch.token}" -H "X-Scan-Source: pos" -H "Content-Type: application/json" -d '{"code":"4719999000019"}'`;
  $("#pairBody").innerHTML = `<div class="pairbox">
      ${ch.qr ? `<img src="${esc(ch.qr)}" alt="配對 QR Code">` : ""}
      <div><ol><li>用手機相機掃描 QR Code，開啟掃描頁（同一院內網路）</li>
        <li>在手機上掃藥盒/藥袋條碼，藥品會自動加到這台電腦的清單</li>
        <li>手機若接藍牙條碼槍，在掃描頁直接掃即可</li></ol>
        <div class="meta url">${esc(ch.url)}</div>
        <div class="hint" id="pairStatus" style="margin-top:8px"></div></div></div>
    ${ch.warnings.length ? `<div class="box warn" style="margin-top:12px"><ul>${ch.warnings.map(w => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
    <details style="margin-top:10px"><summary>POS / 其他程式串接（HTTP API）</summary>
      <div class="hint">任何能發 HTTP 請求的裝置或程式都可以把條碼送進來（12 小時內有效）：</div><pre>${esc(curl)}</pre>
      <div class="hint">序列埠條碼槍接在沒有 Chrome 的電腦上，可用 tools/serial_bridge.py 轉送。</div></details>
    <div style="margin-top:12px"><button id="pairNew">重新產生配對（舊的手機連結失效）</button></div>`;
  $("#pairStatus").innerHTML = $("#pairStat").innerHTML;
  $("#pairNew").onclick = () => { sessionStorage.removeItem("twddi_pair"); state.pairCtrl?.abort(); state.pairCtrl = null; openPair(true); };
}
$("#pairBtn").addEventListener("click", () => openPair());
$("#pairClose").addEventListener("click", () => $("#pairModal").classList.remove("show"));
document.addEventListener("keydown", e => { if (e.key === "Escape") { closeCam(); $("#pairModal").classList.remove("show"); } });
{ const saved = JSON.parse(sessionStorage.getItem("twddi_pair") || "null"); if (saved) listen(saved); }

loadHealth(); renderSel(); $("#q").focus();
