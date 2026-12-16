"""FastAPI：一頁式網頁 + JSON API。啟動：python run.py

安全設計
- 存取碼：/api/* 需存取碼（X-Access-Key 標頭，或登入後的 HttpOnly cookie；瀏覽器端不存存取碼）。
- 未設存取碼時只接受本機連線（fail-closed）；確認風險後可設 APP_ALLOW_OPEN=1 開放。
- /api/ddi、/api/resolve、/api/session 與存取碼錯誤依來源 IP 節流（APP_RATE_LIMIT 次/分鐘）。
- 頁面以 CSP 限制只能執行本站 script（沒有 inline script），降低 XSS 風險。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import socket
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings, is_loopback
from .scanhub import ScanHub
from .service import Services, build_services

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger(__name__)
# 這些路徑以「通道 token」授權（手機/POS 不必知道存取碼）
_CHANNEL_PATH = re.compile(r"^/api/scan/(?!channel$)[^/]+(/events)?$")
_PUBLIC_API = {"/api/health", "/api/session"}
_RATE_LIMITED = {"/api/ddi", "/api/resolve", "/api/session"}
SESSION_COOKIE = "twddi_session"
# wasm-unsafe-eval：條碼辨識的 zxing-wasm；style 的 inline 屬性風險低故允許
CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
       "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class Item(BaseModel):
    id: str | None = Field(None, max_length=64)
    query: str | None = Field(None, max_length=200)
    confirmed: bool = False  # 使用者已在介面確認此自動對應


class DDIRequest(BaseModel):
    items: list[Item] = Field(..., min_length=1, max_length=60)
    translate: bool = False


class LearnRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=500)
    id: str = Field(..., max_length=64)


class SessionRequest(BaseModel):
    key: str = Field(..., max_length=200)


class RateLimiter:
    """每個來源 IP 的滑動視窗計數（記憶體內；workers=1）。"""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque] = {}

    def hit(self, ip: str) -> bool:
        """記一次；超過上限回 False。"""
        if self.per_minute <= 0:
            return True
        now = time.monotonic()
        if len(self._hits) > 5000:  # 防止記憶體無限成長
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 60}
        q = self._hits.setdefault(ip, deque())
        while q and now - q[0] >= 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


def _session_value(key: str, exp: int) -> str:
    sig = hmac.new(key.encode(), f"twddi-session:{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _session_ok(key: str, value: str) -> bool:
    try:
        exp = int(value.split(".", 1)[0])
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(value, _session_value(key, exp))


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # 不會真的送封包，只是取得對外網卡 IP
            return sk.getsockname()[0]
    except OSError:
        return ""


_is_local = is_loopback


def build_app(settings: Settings | None = None, **transports) -> FastAPI:
    s = settings or Settings.from_env()
    holder: dict[str, Services] = {}
    hub = ScanHub()
    limiter = RateLimiter(s.app_rate_limit)
    if problem := s.open_access_problem():
        log.warning("%s（在此之前只接受本機連線）", problem)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        holder["svc"] = build_services(s, **transports)
        svc = holder["svc"]
        log.info("台灣藥品檔 %d 筆（含條碼 %d）；條碼學習對照 %d；DrugBank=%s；MedGemma=%s", len(svc.table),
                 svc.table.gtin_count, len(svc.barcodes), "MOCK" if s.drugbank_mock else s.drugbank_auth_mode,
                 s.medgemma_enabled)
        yield
        await svc.aclose()

    docs = s.app_enable_docs
    app = FastAPI(title="TW DDI Checker", lifespan=lifespan, docs_url="/api/docs" if docs else None,
                  redoc_url=None, openapi_url="/api/openapi.json" if docs else None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def _authorized(request: Request) -> bool:
        key = s.app_access_key
        given = request.headers.get("x-access-key", "")
        if given and hmac.compare_digest(given.encode(), key.encode()):
            return True
        return _session_ok(key, request.cookies.get(SESSION_COOKIE, ""))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        ip = request.client.host if request.client else ""
        if path.startswith("/api/") and path not in _PUBLIC_API and not _CHANNEL_PATH.match(path):
            if s.app_access_key:
                if not _authorized(request):
                    if not limiter.hit(ip):  # 錯誤嘗試也計次，防暴力猜存取碼
                        return JSONResponse({"detail": "嘗試太頻繁，請稍後再試"}, status_code=429)
                    return JSONResponse({"detail": "需要存取碼"}, status_code=401)
            elif not s.app_allow_open and not is_loopback(ip):
                return JSONResponse({"detail": "伺服器未設定存取碼（APP_ACCESS_KEY），只接受本機連線"},
                                    status_code=403)
        if path in _RATE_LIMITED and request.method == "POST" and not limiter.hit(ip):
            return JSONResponse({"detail": "查詢太頻繁，請稍後再試"}, status_code=429)
        resp = await call_next(request)
        if path.startswith("/api/") or path in ("/", "/scan"):
            resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if path in ("/", "/scan"):
            resp.headers["Content-Security-Policy"] = CSP
            resp.headers["X-Frame-Options"] = "DENY"
        return resp

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/scan")
    async def scan_page():
        return FileResponse(STATIC / "scan.html")

    @app.get("/api/health")
    async def health(request: Request):
        svc = holder["svc"]
        return {
            "tw_drugs": len(svc.table),
            "tw_drugs_with_barcode": svc.table.gtin_count,
            "learned_barcodes": len(svc.barcodes),
            "drugbank": "mock" if s.drugbank_mock else s.drugbank_auth_mode,
            "region": s.drugbank_region.upper(),
            "medgemma": s.medgemma_enabled,
            "surrogate_strategy": s.surrogate_strategy,
            "manual_surrogates": len(svc.resolver.surrogates),
            "access_key_required": bool(s.app_access_key),
            "signed_in": bool(s.app_access_key) and _authorized(request),
            "rate_limit_per_min": s.app_rate_limit,
        }

    # 以存取碼換 HttpOnly cookie：前端不必（也不會）把存取碼存在 localStorage
    @app.post("/api/session")
    async def login(req: SessionRequest, request: Request):
        if not s.app_access_key:
            return {"ok": True, "required": False}
        if not hmac.compare_digest(req.key.encode(), s.app_access_key.encode()):
            raise HTTPException(401, "存取碼錯誤")
        exp = int(time.time()) + max(1, s.app_session_hours) * 3600
        resp = JSONResponse({"ok": True, "required": True, "expires": exp})
        resp.set_cookie(SESSION_COOKIE, _session_value(s.app_access_key, exp), max_age=exp - int(time.time()),
                        httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/api")
        return resp

    @app.delete("/api/session")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, path="/api")
        return resp

    @app.get("/api/search")
    async def search(q: str = Query(..., max_length=100), limit: int = 12, ai: bool = False):
        return {"results": await holder["svc"].resolver.search(q, min(max(limit, 1), 30), use_ai=ai)}

    @app.post("/api/resolve")
    async def resolve(req: DDIRequest):
        svc = holder["svc"]
        out = [await svc.resolver.resolve_input(i.model_dump()) for i in req.items]
        return {"inputs": [x.to_dict() for x in out]}

    @app.post("/api/ddi")
    async def ddi(req: DDIRequest):
        return await holder["svc"].checker.check([i.model_dump() for i in req.items], translate=req.translate)

    # ------------------------------------------------------------ 條碼
    @app.get("/api/barcode")
    async def barcode(code: str = Query(..., max_length=2000)):
        return holder["svc"].barcodes.lookup(code[:500])

    @app.post("/api/barcode/learn")
    async def barcode_learn(req: LearnRequest):
        try:
            return holder["svc"].barcodes.learn(req.code, req.id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    # ------------------------------------------------------- 手機/POS 配對
    @app.post("/api/scan/channel")
    async def scan_channel(request: Request):
        c = hub.create()
        warnings = []
        if s.app_public_url:
            base = s.app_public_url
        else:
            u = urlsplit(str(request.base_url))
            host, port = u.hostname or "", u.port
            if _is_local(host):
                host = _lan_ip() or host
                if _is_local(s.app_host):
                    warnings.append("伺服器只接受本機連線（APP_HOST=127.0.0.1），手機連不到；請改 APP_HOST=0.0.0.0")
            base = f"{u.scheme}://{host}" + (f":{port}" if port else "")
        url = f"{base}/scan?c={c.id}#t={c.token}"
        if not url.startswith("https://"):
            warnings.append("目前為 HTTP：手機無法使用「即時相機」，但可用「拍照辨識」或藍牙條碼槍；"
                            "要即時相機請設定 HTTPS（見 README）")
        qr = None
        try:
            import segno  # type: ignore
            qr = segno.make(url, error="m").svg_data_uri(scale=5, border=2)
        except ImportError:
            warnings.append("未安裝 segno，無法產生 QR Code（pip install segno）")
        return {"channel": c.id, "token": c.token, "url": url, "qr": qr, "warnings": warnings}

    def _channel(cid: str, request: Request):
        token = request.headers.get("x-channel-token") or request.query_params.get("t", "")
        c = hub.get(cid, token)
        if not c:
            raise HTTPException(403, "配對通道不存在或已過期")
        return c

    @app.get("/api/scan/{cid}/events")
    async def scan_events(cid: str, request: Request):
        c = _channel(cid, request)
        return StreamingResponse(hub.stream(c), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/scan/{cid}")
    async def scan_status(cid: str, request: Request):
        c = _channel(cid, request)
        return {"ok": True, "desktop_connected": bool(c.subscribers)}

    @app.post("/api/scan/{cid}")
    async def scan_post(cid: str, request: Request):
        c = _channel(cid, request)
        body = await request.body()
        code = ""
        if body:
            try:
                data = await request.json()
                code = str(data.get("code", "")) if isinstance(data, dict) else str(data)
            except ValueError:
                code = body.decode("utf-8", errors="ignore")
        code = code.strip()[:500]
        if not code:
            raise HTTPException(400, "缺少 code")
        result = holder["svc"].barcodes.lookup(code)
        source = re.sub(r"[^\w\-]", "", request.headers.get("x-scan-source", "device"))[:20] or "device"
        await hub.publish(c, {**result, "source": source})
        return result

    return app


def __getattr__(name: str):
    """`uvicorn twddi.web:app` 時才建立 app（PEP 562）；單純 import 本模組不讀 .env、不載入藥品檔。"""
    if name == "app":
        globals()["app"] = application = build_app()
        return application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
