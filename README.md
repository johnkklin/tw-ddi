# 台灣藥品 DDI 查詢（DrugBank）

輸入台灣藥品（中文/英文商品名、學名、健保代碼，錯字也可）
→ 轉成 DrugBank 的成分 ID → 查交互作用 → 結果翻回台灣品名。
沒有在美國上市的藥，用 ATC 前五碼同組的原型藥代替查詢，結果標 **\***。

![查詢結果畫面（模擬資料）](docs/screenshot.png)

## 網頁還是 Python？

**兩個都要：Python 後端加一頁網頁，同一個程式，`python run.py` 就能跑起來。**

- **速度**：慢的地方是連到 DrugBank 和 MedGemma 的網路往返，不是程式語言。
  本程式這樣處理：
  - 台灣藥品模糊搜尋全部在記憶體內做，3 萬筆約 3–20 ms，打字就出建議。
  - MedGemma 只在本地找不到時才呼叫。
  - DrugBank 的名稱→ID 查詢存在 SQLite 快取，同一成分第二次查不必再上網。
  - 多個藥同時並行查詢。
  - DDI 一次送出全部 ID，只要一次請求。
- **合規**：純前端網頁（只有 HTML/JS）一定要把金鑰放進瀏覽器，這不合規。
  Python 後端讓金鑰留在伺服器。
- **部署**：院內一台電腦跑起來，其他診間用瀏覽器開，不必每台裝 Python。
  另外也有命令列版（`python -m twddi.cli`）。

## 快速開始

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate        # Windows：.venv\Scripts\activate
```

```bash
pip install -r requirements.txt
```

```bash
cp .env.example .env             # 填入金鑰等設定
```

沒有金鑰時，先用模擬資料試跑（資料都標 [MOCK]，不可臨床使用）：

```bash
DRUGBANK_MOCK=1 python run.py    # 開 http://127.0.0.1:8000
```

```bash
python -m twddi.cli --mock 脈優 素果 吐納麥 伯基 膠保 可化凝
```

拿到 DrugBank 金鑰後，填好 `.env`，先做連線自我檢查：

```bash
python -m twddi.cli --selfcheck
```

`--selfcheck` 會實際換一次 token、搜尋 simvastatin、查 simvastatin×amlodipine 的 DDI，
並印出原始 JSON 片段，可用來確認欄位格式與下面的預設一致。

## 合規設計（DrugBank Token Authentication）

```
瀏覽器 ──(只送藥名)──> 本程式後端 ──POST /v1/tokens（API key）──> DrugBank
                                  <── 短效 token ───────────────
                       後端 ──GET /v1/ddi …（Authorization: Bearer <token>）──> DrugBank
```

- **API key** 只放在伺服器的 `.env` 環境變數，不會出現在網頁或程式碼裡（`.gitignore` 已排除 `.env`）。
- `DRUGBANK_AUTH_MODE=token`（預設）時，API key **只用來換 token**。
  其他所有呼叫都用短效 Bearer token。
  token 到期前會自動換新，被撤銷（401）時會自動重換一次。
- 送到 DrugBank 和 MedGemma 的只有藥名/成分，**不送病歷號、姓名等病人資料**。
- 遵守 429 `Retry-After`，同時連線數有上限（`DRUGBANK_MAX_CONCURRENCY`）。
- 快取期限可以調整：`CACHE_LOOKUP_SECONDS` 管名稱→ID，`CACHE_DDI_SECONDS` 管 DDI 結果，預設 0（不快取）。
  **請依您的 DrugBank 授權條款設定**。
- 院內多人使用時，設 `APP_HOST=0.0.0.0`，並設定 `APP_ACCESS_KEY`。
  設定後網頁第一次使用時會詢問存取碼。
- 頁尾有標示資料來源 DrugBank 與「僅供臨床參考」聲明。
  如果您的授權有指定的署名文字，請改 `twddi/static/index.html` 的 footer。

> ⚠️ 撰寫時這個環境連不到 `docs.drugbank.com`。下面的端點格式依 DrugBank 的公開範例與慣例實作：
> `Authorization` 標頭、`/v1/ddi` 回傳 `interactions[].product_ingredient / affected_product_ingredient / severity / description / management`。
> **所有路徑都可以在 `.env` 修改，不必改程式**：
> `DRUGBANK_TOKEN_PATH`、`DRUGBANK_NAME_SEARCH_PATH`、`DRUGBANK_DDI_PATH`、`DRUGBANK_DDI_METHOD`、`DRUGBANK_DRUG_PATH`、`DRUGBANK_TOKEN_TTL`。
> 請對照官方文件，並用 `--selfcheck` 確認。

## 對應流程

1. **台灣藥品 → 成分**
   - 本地藥品檔模糊搜尋（中文、英文、錯字、健保碼）。
   - 分數 ≥ `FUZZY_AUTO_ACCEPT`（88）時直接採用。
   - 分數不夠時請 MedGemma 判讀成英文學名，再回本地藥品檔驗證。
   - 複方會拆成每個成分分別查。
2. **成分 → DrugBank**
   - 用 DrugBank 的 `us` 區域名稱搜尋，並自動試：
     - 去鹽名稱（amlodipine besylate → amlodipine）
     - 英式/美式別名（paracetamol ↔ acetaminophen、aspirin ↔ acetylsalicylic acid…）
   - 仍然找不到時，請 MedGemma 給美國慣用名再試一次。
3. **在美國區域找不到 = 視為未在美國上市 → 找替代藥（標 \*）**，順序如下：
   1. `data/surrogates.csv` 人工對照表（建議臨床藥師審核後維護）。
   2. **ATC 前五碼同組**、且在美國上市的藥，依 ATC 編號排序取第一個。
      同組的 …01 通常是該類最早的原型藥。
      例：domperidone A03FA03 → metoclopramide A03FA01。
      若設定 `SURROGATE_STRATEGY=medgemma_pick`，改成由 MedGemma 在「同組美國上市候選」中挑藥理最接近的。
      限定同組可以避免 AI 亂選。
   3. 同組沒有候選時，請 MedGemma 建議同機轉的藥，經 DrugBank 驗證確實在美國上市，並比對 ATC。
      ATC 不同組時，結果會特別註明。
4. **結果 → 台灣藥品**
   - DrugBank 回傳的成分 ID 對回您輸入的台灣品名。
   - 說明文字中的成分名旁邊會加註台灣品名，例如 `Warfarin〔可化凝錠〕`。
   - 替代藥會標成 `Sucralfate*〔代替 Rebamipide：膠保膜衣錠〕`，並附註腳說明替代依據。
   - 另外會提示：
     - 重複成分
     - 同 ATC 類別併用（例如兩種 statin）
     - 無法對應的藥
     - 替代藥與另一個藥成分相同（無法評估兩者之間交互作用）的情況

> ATC 規則是近似法。同組的藥機轉不一定相同，例如 mosapride（5-HT4）和 metoclopramide（D2 拮抗）。
> 遇到這種情況，請在 `surrogates.csv` 指定更適合的替代藥。
> 標 \* 的結果只能當作參考。

## 條碼輸入（條碼槍、手機、POS）

除了打字，也可以直接掃藥盒或藥袋上的條碼加入用藥：

| 裝置 | 怎麼接 | 條件 |
|---|---|---|
| USB／藍牙條碼槍（鍵盤模式，POS 常見） | 插上就能用，游標停在網頁任何地方都可以直接掃，不必先點輸入框 | 切換成**英文輸入法**（注音會攔截條碼）；掃描器結尾送 Enter（多數出廠預設） |
| 手機當掃描器 | 電腦端按「手機／POS 配對」，手機掃畫面上的 QR Code，之後手機掃到的藥會自動出現在電腦清單 | 手機與伺服器在同一院內網路；`APP_HOST=0.0.0.0`。「即時相機」需 HTTPS，「拍照辨識」HTTP 就能用 |
| 手機直接開網頁 | 手機瀏覽器開本系統網址，使用「相機掃描」或「拍照辨識」 | 同上 |
| 電腦視訊鏡頭 | 「相機掃描」 | HTTPS，或本機 `127.0.0.1` |
| 序列埠條碼槍（RS-232／USB 虛擬 COM） | Chrome／Edge 按「序列埠條碼槍」；沒有這兩種瀏覽器的電腦用 `tools/serial_bridge.py` | — |
| POS 系統或其他程式 | 送 HTTP：`POST /api/scan/{通道}`，標頭帶 `X-Channel-Token`，內容是 `{"code": "..."}`；完整範例在配對視窗裡 | 配對通道 12 小時內有效 |

**看得懂的條碼與對應方式**（依序比對）：

1. EAN-13／EAN-8／UPC：藥盒最常見，會統一成 GTIN-14 並驗證檢查碼。
2. GS1 DataMatrix／GS1-128：取出 GTIN，並顯示批號與效期；過期會標示。
3. 院內標籤（Code128、Code39、QR）：內容是健保代碼、院內碼或許可證字號時，直接對到藥品檔。
4. 藥袋 QR 裡有多個代碼時，會切開逐一比對，全部加入。
5. 都對不到時，出現在「尚未對應的條碼」：按「指定藥品」，搜尋並選擇後系統會記住（存在 `data/barcodes.csv`），下次自動對應。院內可以這樣逐步累積對照表。

**藥品檔的條碼欄位**：藥品檔有「國際條碼／條碼／GTIN／包裝與國際條碼」這類欄位時會自動讀取；同一格裡有多個條碼也可以。
TFDA 許可證資料集可能有「包裝與國際條碼」欄，但我沒有實際看過正式檔案，請以下載的檔案為準。
沒有條碼欄也能用：靠上面第 5 點的學習功能累積。

**隱私**：

- 條碼內容只在院內伺服器比對，不送到 DrugBank 或 MedGemma，也不寫入紀錄。
- 只有「看起來像產品代碼」的條碼才能被學習儲存；長串或含中文的內容（可能是含病人資料的藥袋 QR）不會存檔。
- 配對 token 放在網址 `#` 後面，不會出現在伺服器紀錄；配對通道只存在記憶體，12 小時後失效。

### 手機即時相機需要 HTTPS

瀏覽器規定：只有 HTTPS（或本機）網頁才能開啟即時相機。院內用自簽憑證即可：

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 825 -keyout key.pem -out cert.pem -subj "/CN=tw-ddi" -addext "subjectAltName=IP:192.168.1.20"
```

（把 `192.168.1.20` 換成伺服器的院內 IP；也可以用 mkcert 產生手機信任的憑證。）然後在 `.env` 設定：

```
APP_HOST=0.0.0.0
APP_PORT=8443
APP_SSL_CERTFILE=cert.pem
APP_SSL_KEYFILE=key.pem
APP_PUBLIC_URL=https://192.168.1.20:8443
```

用自簽憑證時，手機第一次開啟會出現安全性警告，需要手動選擇繼續。
不想設 HTTPS 的話，手機請改用「拍照辨識」，或配一支藍牙條碼槍。

## 台灣藥品檔

`TW_DRUG_FILES` 可以放多個檔案，用逗號分隔，支援 CSV（UTF-8/Big5）和 XLSX。欄位名稱自動辨識：

| 用途 | 可辨識的欄名（任一） |
|---|---|
| 代碼 | 藥品代號、健保代碼、許可證字號、院內碼… |
| 中文名 | 藥品中文名稱、中文品名… |
| 英文名 | 藥品英文名稱、英文品名… |
| 成分 | 成份、成分、主成分略述、學名… |
| ATC | ATC代碼、ATC_CODE、ATC… |
| 註銷 | 註銷狀態（含「註銷」的列會略過） |

建議同時放入：

- 健保署「健保用藥品項」：有 ATC 碼，請以下載檔實際欄位為準。
- TFDA「全部藥品許可證資料集」：涵蓋自費藥。
- 院內藥檔：有院內碼與常用簡稱。

沒有 ATC 的列，會用同成分單方藥的 ATC 自動補齊。

`data/tw_drugs_sample.csv` 只是示範用的 13 筆資料，請換成正式檔案。

## MedGemma 設定

支援 OpenAI 相容的 `/v1/chat/completions` 端點，例如：

```
# Ollama
MEDGEMMA_BASE_URL=http://localhost:11434/v1
MEDGEMMA_MODEL=<ollama list 顯示的模型名稱>
# vLLM
MEDGEMMA_BASE_URL=http://localhost:8000/v1
MEDGEMMA_MODEL=google/medgemma-27b-text-it
```

MedGemma 用在三個地方，輸出都會再用本地藥品檔或 DrugBank 驗證：

- 中文俗名/院內簡稱轉學名
- 替代藥挑選
- 說明翻譯成中文（選用，網頁勾選）

MedGemma 沒設定或沒回應時，其他功能照常運作。

## 測試

```bash
pip install pytest && python -m pytest -q
```

測試用模擬 DrugBank 和假 MedGemma 涵蓋：

- 錯字搜尋
- 直接對應
- 替代藥 \*
- 複方拆解
- 重複/同類警示
- token 被撤銷後自動重換
- 存取碼
- 條碼解析（EAN、GS1 DataMatrix、藥袋多代碼）、學習、配對通道

## 檔案結構

```
run.py                 啟動網頁
twddi/config.py        設定（.env）
twddi/drugbank.py      DrugBank 用戶端：token 換發、重試、快取、DDI
twddi/tw_drugs.py      台灣藥品檔載入 + 本地模糊搜尋
twddi/resolver.py      台灣藥品 → DrugBank、替代藥邏輯
twddi/service.py       DDI 主流程、結果翻回台灣品名、警示
twddi/medgemma.py      MedGemma 用戶端
twddi/web.py           FastAPI（/api/search、/api/ddi、/api/barcode、/api/scan/…）
twddi/barcode.py       條碼解析（EAN／GS1／院內碼）、對應、學習
twddi/scanhub.py       手機／POS 配對通道（即時推送）
twddi/static/index.html 網頁介面
twddi/static/scan.html 手機掃描頁
twddi/static/scanner.js 條碼槍、相機、拍照、序列埠的共用程式
twddi/static/vendor/   條碼辨識引擎 zxing-wasm（MIT，已內附，不需連外網）
tools/serial_bridge.py 序列埠條碼槍 → 配對通道
twddi/cli.py           命令列
twddi/mock_drugbank.py 模擬 DrugBank（測試/展示）
data/                  台灣藥品示範檔、人工替代藥對照表
```
