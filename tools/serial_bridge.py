"""序列埠條碼槍橋接：把 COM 埠（RS-232 / USB 虛擬 COM）讀到的條碼送進配對通道。

適用於 POS 或沒有 Chrome/Edge（不能用 Web Serial）的電腦。
先在電腦端網頁按「手機 / POS 配對」，展開「POS / 其他程式串接」取得通道 ID 與 token：

  pip install pyserial httpx
  python tools/serial_bridge.py --port COM3 --baud 9600 \
      --server http://192.168.1.20:8000 --channel <通道ID> --token <token>

（Linux / macOS 的 port 例：/dev/ttyUSB0、/dev/tty.usbserial-xxx）
"""
from __future__ import annotations

import argparse
import sys
import time

try:
    import httpx
    import serial  # pyserial
except ImportError:
    sys.exit("請先安裝：pip install pyserial httpx")


def main() -> None:
    p = argparse.ArgumentParser(description="序列埠條碼槍 → 配對通道")
    p.add_argument("--port", required=True)
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--server", required=True, help="例：http://192.168.1.20:8000")
    p.add_argument("--channel", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--insecure", action="store_true", help="HTTPS 使用自簽憑證時略過驗證（僅限院內測試）")
    a = p.parse_args()

    url = f"{a.server.rstrip('/')}/api/scan/{a.channel}"
    headers = {"X-Channel-Token": a.token, "X-Scan-Source": "serial-bridge"}
    client = httpx.Client(timeout=10, verify=not a.insecure)
    print(f"監聽 {a.port}（{a.baud} baud）→ {url}，Ctrl+C 結束")
    while True:
        try:
            with serial.Serial(a.port, a.baud, timeout=0.15) as ser:
                buf = b""
                while True:
                    chunk = ser.read(256)
                    if chunk:
                        buf += chunk
                        continue
                    # 0.15 秒沒有新資料 → 一筆結束（相容沒有 CR/LF 結尾的機型）
                    for line in buf.replace(b"\r", b"\n").split(b"\n"):
                        code = line.decode("utf-8", errors="ignore").strip()
                        if not code:
                            continue
                        try:
                            r = client.post(url, json={"code": code}, headers=headers)
                            if r.status_code == 403:
                                sys.exit("配對已過期，請在電腦端重新配對後更新 --channel/--token")
                            res = r.json()
                            names = "、".join(m.get("name_zh") or m.get("label", "") for m in res.get("matches", []))
                            print(f"{code} → {names or '未知條碼（請在電腦端指定）'}")
                        except httpx.HTTPError as e:
                            print(f"送出失敗：{e}")
                    buf = b""
        except serial.SerialException as e:
            print(f"序列埠錯誤：{e}，3 秒後重試")
            time.sleep(3)


if __name__ == "__main__":
    main()
