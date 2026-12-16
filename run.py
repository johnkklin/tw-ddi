"""啟動網頁服務：python run.py  （設定見 .env）"""
import logging

import uvicorn

from twddi.config import Settings

if __name__ == "__main__":
    s = Settings.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ssl = {}
    if s.app_ssl_certfile and s.app_ssl_keyfile:
        ssl = {"ssl_certfile": s.app_ssl_certfile, "ssl_keyfile": s.app_ssl_keyfile}
    scheme = "https" if ssl else "http"
    print(f"開啟瀏覽器：{scheme}://{'127.0.0.1' if s.app_host in ('0.0.0.0', '::') else s.app_host}:{s.app_port}")
    # workers=1：手機掃描配對通道存在記憶體中
    uvicorn.run("twddi.web:app", host=s.app_host, port=s.app_port, workers=1, **ssl)
