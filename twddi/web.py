"""FastAPI：一頁式網頁 + JSON API。啟動：python run.py"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import re
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings
from .scanhub import ScanHub
from .service import Services, build_services

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger(__name__)
# 這些路徑以「通道 token」授權（手機/POS 不必知道存取碼）
_CHANNEL_PATH = re.compile(r"^/api/scan/(?!channel$)[^/]+(/events)?$")


class Item(BaseModel):
    id: str | None = None
    query: str | None = None


class DDIRequest(BaseModel):
    items: list[Item] = Field(..., min_length=1, max_length=60)
    translate: bool = False


class LearnRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=500)
    id: str


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # 不會真的送封包，只是取得對外網卡 IP
            return sk.getsockname()[0]
    except OSError:
        return ""


def _is_local(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in ("localhost", "")


def build_app(settings: Settings | None = None, **transports) -> FastAPI:
    s = settings or Settings.from_env()
    holder: dict[str, Services] = {}
    hub = ScanHub()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        holder["svc"] = build_services(s, **transports)
        svc = holder["svc"]
        log.info("台灣藥品檔 %d 筆（含條碼 %d）；條碼學習對照 %d；DrugBank=%s；MedGemma=%s", len(svc.table),
                 svc.table.gtin_count, len(svc.barcodes), "MOCK" if s.drugbank_mock else s.drugbank_auth_mode,
                 s.medgemma_enabled)
        yield
        await svc.aclose()

    app = FastAPI(title="TW DDI Checker", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def access_key(request: Request, call_next):
        path = request.url.path
        if (s.app_access_key and path.startswith("/api/") and path != "/api/health"
                and not _CHANNEL_PATH.match(path)):
            given = request.headers.get("x-access-key", "")
            if not hmac.compare_digest(given, s.app_access_key):
                return JSONResponse({"detail": "需要存取碼"}, status_code=401)
        resp = await call_next(request)
        if path.startswith("/api/") or path in ("/", "/scan"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/scan")
    async def scan_page():
        return FileResponse(STATIC / "scan.html")

    @app.get("/api/health")
    async def health():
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
        }

    @app.get("/api/search")
    async def search(q: str, limit: int = 12, ai: bool = False):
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
    async def barcode(code: str):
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


app = build_app()
