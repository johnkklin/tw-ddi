// 條碼輸入工具（電腦與手機網頁共用）
// 1. 鍵盤式條碼槍（USB / 藍牙 HID，POS 常見）：偵測「極快連續按鍵 + Enter」，不用先點輸入框
// 2. 即時相機：BarcodeDetector（Android Chrome 原生；其他瀏覽器用內附 zxing-wasm，離線可用）
// 3. 拍照/選圖片辨識：不需 HTTPS，手機在院內 HTTP 也能用
// 4. 序列埠條碼槍（RS-232 / USB-COM）：Web Serial（Chrome / Edge 桌機）

const FORMATS = ["ean_13", "ean_8", "upc_a", "upc_e", "code_128", "code_39", "code_93",
                 "codabar", "itf", "qr_code", "data_matrix", "pdf417"];
const VENDOR = "/static/vendor/barcode-detector/";
let detectorPromise = null;

function loadScript(src) {
  return new Promise((ok, fail) => {
    const s = document.createElement("script");
    s.src = src; s.onload = ok; s.onerror = () => fail(new Error("無法載入 " + src));
    document.head.appendChild(s);
  });
}

export function getDetector() {
  if (!detectorPromise) detectorPromise = (async () => {
    if ("BarcodeDetector" in window) {
      try {
        const sup = await window.BarcodeDetector.getSupportedFormats();
        if (sup.includes("ean_13") && sup.includes("data_matrix")) {
          return { det: new window.BarcodeDetector({ formats: FORMATS.filter(f => sup.includes(f)) }), engine: "native" };
        }
      } catch (e) { /* 改用 zxing-wasm */ }
    }
    if (!window.BarcodeDetectionAPI) await loadScript(VENDOR + "ponyfill.js");
    const api = window.BarcodeDetectionAPI;
    api.prepareZXingModule({
      overrides: { locateFile: (path, prefix) => path.endsWith(".wasm") ? VENDOR + "zxing_reader.wasm" : prefix + path },
    });
    return { det: new api.BarcodeDetector({ formats: FORMATS }), engine: "zxing-wasm" };
  })();
  return detectorPromise;
}

export const canLiveCamera = () => !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
export const canSerial = () => "serial" in navigator;

// ------------------------------------------------------------------ 即時相機
export async function startCamera(video, onCode, { interval = 120, dedupeMs = 2500 } = {}) {
  const stream = await navigator.mediaDevices.getUserMedia({
    video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false,
  });
  video.setAttribute("playsinline", ""); video.muted = true;
  video.srcObject = stream; await video.play();
  const { det } = await getDetector();
  let stopped = false, last = { code: "", t: 0 };
  (async () => {
    while (!stopped) {
      if (video.readyState >= 2 && video.videoWidth) {
        try {
          for (const r of await det.detect(video)) {
            const now = Date.now();
            if (r.rawValue && (r.rawValue !== last.code || now - last.t > dedupeMs)) {
              last = { code: r.rawValue, t: now };
              onCode(r.rawValue, r.format);
            }
          }
        } catch (e) { /* 單張失敗略過 */ }
      }
      await new Promise(r => setTimeout(r, interval));
    }
  })();
  return () => { stopped = true; stream.getTracks().forEach(t => t.stop()); video.srcObject = null; };
}

// ------------------------------------------------------------------ 照片辨識
async function scaled(file, maxSide) {
  const bmp = await createImageBitmap(file);
  const k = Math.min(1, maxSide / Math.max(bmp.width, bmp.height));
  if (k === 1) return bmp;
  const c = document.createElement("canvas");
  c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  return c;
}
export async function detectFile(file) {
  const { det } = await getDetector();
  for (const side of [1600, 3000]) {  // 先縮圖（快），找不到再用大圖
    const res = await det.detect(await scaled(file, side));
    if (res.length) return res.map(r => ({ code: r.rawValue, format: r.format }));
  }
  return [];
}

// --------------------------------------------------------- 鍵盤式條碼槍（HID）
export function attachKeyboardWedge(onScan, { minLength = 4, maxGap = 50, onImeBlocked } = {}) {
  let buf = "", times = [], ime = 0;
  const reset = () => { buf = ""; times = []; ime = 0; };
  document.addEventListener("keydown", e => {
    const now = performance.now();
    const lastT = times.length ? times[times.length - 1] : 0;
    if (e.key === "Enter" || e.key === "Tab") {
      if (buf.length >= minLength && times.length >= 2 && now - lastT < 200) {
        const avg = (lastT - times[0]) / (times.length - 1);
        if (avg <= maxGap) {
          e.preventDefault(); e.stopImmediatePropagation();
          const code = buf; reset();
          const el = document.activeElement;
          if (el && /^(INPUT|TEXTAREA)$/.test(el.tagName) && el.value.endsWith(code)) {
            el.value = el.value.slice(0, -code.length);
            el.dispatchEvent(new Event("input"));
          }
          onScan(code, "條碼槍");
          return;
        }
      }
      if (ime >= 3 && onImeBlocked) onImeBlocked();
      reset();
      return;
    }
    if (lastT && now - lastT > 100) reset();
    if (e.key === "Process" || e.isComposing) { ime++; times.push(now); return; }  // 中文輸入法攔截
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { buf += e.key; times.push(now); }
    else if (e.ctrlKey && e.key === "]") { buf += "\x1d"; times.push(now); }  // GS1 分隔字元
  }, true);
}

// ------------------------------------------------------------ 序列埠條碼槍
export async function connectSerial(onScan, baudRate = 9600) {
  const port = await navigator.serial.requestPort();
  await port.open({ baudRate });
  const decoder = new TextDecoderStream();
  const done = port.readable.pipeTo(decoder.writable).catch(() => {});
  const reader = decoder.readable.getReader();
  let buf = "", timer = null;
  const flush = () => { const c = buf.trim(); buf = ""; if (c) onScan(c, "序列埠"); };
  (async () => {
    try {
      for (;;) {
        const { value, done: end } = await reader.read();
        if (end) break;
        buf += value;
        let i;
        while ((i = buf.search(/[\r\n]/)) >= 0) {
          const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
          if (line) onScan(line, "序列埠");
        }
        clearTimeout(timer); timer = setTimeout(flush, 150);  // 沒有結尾字元的機型
      }
    } catch (e) { console.warn(e); }
  })();
  return async () => { try { await reader.cancel(); await done; await port.close(); } catch (e) { /* ignore */ } };
}

// -------------------------------------------------------------------- 回饋
let audio;
export function beep(ok = true) {
  try {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    const o = audio.createOscillator(), g = audio.createGain();
    o.frequency.value = ok ? 1250 : 330; g.gain.value = 0.06;
    o.connect(g); g.connect(audio.destination); o.start(); o.stop(audio.currentTime + (ok ? 0.08 : 0.25));
  } catch (e) { /* ignore */ }
  if (navigator.vibrate) navigator.vibrate(ok ? 60 : [80, 60, 80]);
}
