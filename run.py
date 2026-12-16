"""啟動網頁服務：python run.py  （設定見 .env；需要 Python 3.10 以上）"""
import sys

if sys.version_info < (3, 10):
    sys.exit(f"需要 Python 3.10 以上（目前 {sys.version.split()[0]}）")

import logging  # noqa: E402

import uvicorn  # noqa: E402

from twddi.config import Settings  # noqa: E402
from twddi.providers import check_settings  # noqa: E402

if __name__ == "__main__":
    s = Settings.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if problem := s.open_access_problem():
        # fail-closed：開放給院內網路卻沒有存取碼 → 不啟動
        sys.exit("拒絕啟動：" + problem)
    if problem := check_settings(s):
        sys.exit("設定錯誤：" + problem)
    ssl = {}
    if s.app_ssl_certfile and s.app_ssl_keyfile:
        ssl = {"ssl_certfile": s.app_ssl_certfile, "ssl_keyfile": s.app_ssl_keyfile}
    scheme = "https" if ssl else "http"
    print(f"開啟瀏覽器：{scheme}://{'127.0.0.1' if s.app_host in ('0.0.0.0', '::') else s.app_host}:{s.app_port}")
    # workers=1：手機掃描配對通道、節流計數存在記憶體中
    uvicorn.run("twddi.web:build_app", factory=True, host=s.app_host, port=s.app_port, workers=1, **ssl)
