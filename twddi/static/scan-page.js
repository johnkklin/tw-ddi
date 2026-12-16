import { attachKeyboardWedge, beep, canLiveCamera, detectFile, startCamera } from "/static/scanner.js";
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const cid = new URLSearchParams(location.search).get("c") || "";
const token = new URLSearchParams(location.hash.slice(1)).get("t") || "";  // token 放在 # 後面，不會送到伺服器紀錄
let stopCam = null;

function stat(on, text){ $("#stat").innerHTML = `<span class="dot ${on ? "on" : ""}"></span>${esc(text)}`; }

async function ping(){
  if (!cid || !token) { $("#nopair").hidden = false; stat(false, "未配對"); return false; }
  try {
    const r = await fetch(`/api/scan/${cid}`, { headers: { "X-Channel-Token": token } });
    if (r.status === 403) { stat(false, "配對已過期，請在電腦端重新配對"); return false; }
    const d = await r.json();
    stat(d.desktop_connected, d.desktop_connected ? "已連線到電腦端" : "電腦端未開啟（掃描結果會在電腦開啟配對視窗後才顯示）");
    return true;
  } catch (e) { stat(false, "無法連到伺服器"); return false; }
}

async function send(code, source){
  if (!cid || !token) return;
  try {
    const r = await fetch(`/api/scan/${cid}`, { method: "POST",
      headers: { "X-Channel-Token": token, "X-Scan-Source": "phone", "Content-Type": "application/json" },
      body: JSON.stringify({ code }) });
    if (!r.ok) { beep(false); stat(false, r.status === 403 ? "配對已過期" : "送出失敗"); return; }
    const res = await r.json();
    beep(res.matches.length > 0);
    const li = document.createElement("li");
    if (res.matches.length) {
      li.innerHTML = `<div class="t">${res.matches.map(m => esc(m.name_zh || m.label)).join("、")}</div>
        <div class="m">${esc(res.matches[0].name_en || "")}</div>
        <div class="m">${esc(source)} · ${esc(res.code)}${res.parsed.expiry ? " · 效期 " + esc(res.parsed.expiry) : ""}</div>`;
    } else {
      li.className = "unk";
      li.innerHTML = `<div class="t">未知條碼（請在電腦端指定藥品）</div><div class="m">${esc(source)} · ${esc(res.code)}</div>`;
    }
    $("#list").prepend(li);
  } catch (e) { beep(false); stat(false, "無法連到伺服器"); }
}

$("#live").addEventListener("click", async () => {
  if (stopCam) { stopCam(); stopCam = null; $("#video").classList.remove("show"); $("#live").textContent = "即時相機掃描"; return; }
  try {
    $("#video").classList.add("show");
    stopCam = await startCamera($("#video"), code => send(code, "相機"));
    $("#live").textContent = "停止相機";
  } catch (e) { $("#video").classList.remove("show"); $("#camNote").textContent = "無法開啟相機：" + e.message; }
});
$("#photo").addEventListener("change", async e => {
  const f = e.target.files[0]; e.target.value = ""; if (!f) return;
  $("#camNote").textContent = "辨識中…";
  try {
    const found = await detectFile(f);
    $("#camNote").textContent = found.length ? `辨識到 ${found.length} 個條碼` : "找不到條碼：請靠近、對焦、避免反光後重拍";
    if (!found.length) beep(false);
    for (const r of found) await send(r.code, "照片");
  } catch (err) { $("#camNote").textContent = "辨識失敗：" + err.message; }
});
$("#manual").addEventListener("submit", e => { e.preventDefault(); const v = $("#code").value.trim(); if (v) { send(v, "手動"); $("#code").value = ""; } });
attachKeyboardWedge(code => send(code, "條碼槍"));

if (!canLiveCamera()) { $("#live").disabled = true; $("#httpWarn").hidden = false; }
ping(); setInterval(ping, 15000);
