# 台灣藥品 DDI 查詢（DrugBank）

輸入台灣藥品（中文/英文商品名、學名、健保代碼，錯字也可）
→ 轉成 DrugBank 的成分 ID → 查交互作用 → 結果翻回台灣品名。
沒有在美國上市的藥，用 ATC 前五碼同組的原型藥代替查詢，結果標 **\***。

交互作用資料來源可以切換（預設 DrugBank；也可用院內 DDI 資料表或自訂轉接頭），
見[切換交互作用資料來源](#切換交互作用資料來源)。

![查詢結果畫面（模擬資料）](docs/screenshot.png)

## 網頁還是 Python？

**兩個都要：Python 後端加一頁網頁，同一個程式，`python run.py` 就能跑起來。**

- **速度**：慢的地方是連到 DrugBank 和 MedGemma 的網路往返，不是程式語言。
  本程式這樣處理：
  - 台灣藥品模糊搜尋全部在記憶體內做，3 萬筆約 3–20 ms，打字就出建議。
  - MedGemma 只在本地找不到時才呼叫。
  - 同一成分的 DrugBank 查詢結果在記憶體暫存 1 小時（`MEMO_SECONDS`），第二次查不必再上網；預設不寫入磁碟。
  - 多個藥同時並行查詢。
  - DDI 一次送出全部 ID，只要一次請求。
- **合規**：純前端網頁（只有 HTML/JS）一定要把金鑰放進瀏覽器，這不合規。
  Python 後端讓金鑰留在伺服器。
- **部署**：院內一台電腦跑起來，其他診間用瀏覽器開，不必每台裝 Python。
  另外也有命令列版（`python -m twddi.cli`）。

## 快速開始

需要 **Python 3.10 以上**（程式用到 `str | None` 等 3.10 語法；已在 3.13 測試）。

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate        # Windows：.venv\Scripts\activate
```

```bash
pip install -r requirements.txt
```

（要完全重現測試過的套件版本，改用 `pip install -r requirements-lock.txt`。）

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
並印出原始 JSON 片段，可用來確認欄位格式與下面的預設一致。它也會顯示：

- `name_search.endpoint`：自動偵測到的名稱搜尋端點（見下方說明）。
- `region_check`：用未在美國上市的 domperidone 測試區域過濾有沒有生效。
  若出現「警告」，代表「美國查無 → 用替代藥」的判斷會失準，請依官方文件調整端點或 region 參數。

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
- **快取與授權條款**：DrugBank 條款一般禁止用 API 結果建立通用藥物資料庫，也禁止把 API 轉送（proxy）給第三方使用。
  因此預設 `CACHE_LOOKUP_SECONDS=0`、`CACHE_DDI_SECONDS=0`，API 結果**不寫入磁碟**（不會建立 SQLite 檔），
  只在程序記憶體暫存成分對應 1 小時（`MEMO_SECONDS`，重啟即消失）。
  要開磁碟快取前，**請先向 DrugBank 確認您的授權範圍**。
  本程式只給院內人員查詢，請勿開放到院外或讓其他系統大量呼叫。
- **存取控制（fail-closed）**：
  - 院內多人使用時設 `APP_HOST=0.0.0.0`，**必須**同時設 `APP_ACCESS_KEY`，否則 `run.py` 拒絕啟動。
    沒設存取碼時，API 只接受本機（127.0.0.1）連線。確認風險後才可用 `APP_ALLOW_OPEN=1` 開放。
    放在反向代理（nginx 等）後面時，所有連線都會被看成本機，這時務必設定存取碼。
  - 網頁第一次使用時詢問存取碼，伺服器換發 12 小時有效的 HttpOnly、SameSite=Strict cookie；
    存取碼**不存在瀏覽器**（JavaScript 讀不到），程式也可以直接帶 `X-Access-Key` 標頭。
  - 網頁以 Content-Security-Policy 限制只能執行本站的 script 檔，降低 XSS 風險。
  - `/api/ddi`、`/api/resolve` 與存取碼錯誤，依來源 IP 每分鐘限 30 次（`APP_RATE_LIMIT`）。
    搜尋字串、輸入長度也有上限。結果頁會顯示「本次 DrugBank 請求 N 次」，方便掌握配額用量。
  - `/api/docs`（Swagger）預設關閉，需要時設 `APP_ENABLE_DOCS=1`。
- 頁尾有標示資料來源 DrugBank 與「僅供臨床參考」聲明。
  如果您的授權有指定的署名文字，請改 `twddi/static/index.html` 的 footer。

> ⚠️ 撰寫時這個環境連不到 `docs.drugbank.com`。下面的端點格式依 DrugBank 的公開範例與慣例實作：
> `Authorization` 標頭、token 換發送 `{"ttl": 12}`、`/v1/ddi` 回傳 `interactions[].product_ingredient / affected_product_ingredient / severity / description / management`。
>
> **名稱搜尋端點預設自動偵測**（`DRUGBANK_NAME_SEARCH_PATH=auto`）：依序試
> `/v1/product_concepts?q=…&region=us` → `/v1/drug_names?q=…&region=us` → `/v1/us/product_concepts` → `/v1/us/drug_names`，
> 用第一個回 200 的並記住；路徑不存在（404/405/400）或方案不含（403）就試下一個，金鑰錯誤（401）直接報錯。
>
> **所有路徑都可以在 `.env` 修改，不必改程式**：
> `DRUGBANK_TOKEN_PATH`、`DRUGBANK_NAME_SEARCH_PATH`、`DRUGBANK_DDI_PATH`、`DRUGBANK_DDI_METHOD`、`DRUGBANK_DRUG_PATH`、`DRUGBANK_TOKEN_TTL`。
> 請對照官方文件，並用 `--selfcheck` 確認。

## 對應流程

1. **台灣藥品 → 成分**
   - 本地藥品檔模糊搜尋（中文、英文、錯字、健保碼）。
   - 從下拉選單親自選的藥直接採用。
   - 批次貼上、命令列、API 文字輸入、條碼品名比對屬於「自動對應」：
     - 分數 ≥ `FUZZY_AUTO_ACCEPT`（88）時採用第一名；分數不夠時請 MedGemma 判讀成英文學名，再回本地藥品檔驗證。
     - 下列情況會**要求確認**，避免名稱相近的藥（look-alike）被自動對錯：
       模糊比對（錯字）、MedGemma 判讀、藥品檔查無而以文字直接查、輸入太短、
       同一分數層級有不同成分的品項（例如 `amlo` 同時符合 Norvasc 與 Caduet）。
     - 網頁會在查詢前列出這些項目請您確認；API/命令列結果則在「注意」最前面列出「請確認對應」。
   - 結果的「藥品對應明細」表會列出每筆的對應方式與分數（代碼完全相同／名稱開頭相符／模糊比對／AI…）。
   - 複方會拆成每個成分分別查。
2. **成分 → DrugBank**（以預設的 DrugBank 為例；其他資料來源見[切換交互作用資料來源](#切換交互作用資料來源)）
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

   結果會同時顯示**替代依據、信心等級**和**兩者的 ATC 全碼**：

   | 依據 | 信心 |
   |---|---|
   | 人工對照（surrogates.csv） | 高 |
   | ATC 同組規則（編號最小者） | 中 |
   | ATC 同組＋AI 挑選、AI 建議且 ATC 前五碼相同 | 中低 |
   | AI 建議，ATC 不同組或未知 | 低 |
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

## 切換交互作用資料來源

台灣藥品檔、模糊搜尋、條碼、MedGemma、替代藥規則和網頁都不綁定 DrugBank。
跟交互作用資料庫溝通的部分集中在「轉接頭」（`twddi/providers/`）。
換資料來源只要改 `.env` 的 `DDI_PROVIDER`，網頁與命令列上的來源名稱、註腳文字會跟著改。

| `DDI_PROVIDER` | 資料來源 | 說明 |
|---|---|---|
| `drugbank`（預設） | DrugBank API | 上面「合規設計」說明的 token 驗證、端點自動偵測 |
| `table` | 本地交互作用資料表（CSV/XLSX） | 院內 HIS 匯出的 DDI 表、您有授權的資料庫檔；不連外網、不耗配額 |
| `模組:類別` | 自訂轉接頭 | 例如 `his_adapter:HISProvider`，寫法見下方 |

命令列可臨時切換：`python -m twddi.cli --provider table …`。
設定有誤時（名稱打錯、找不到資料表、分級對照寫錯），`run.py` 與命令列會直接顯示「設定錯誤」並拒絕啟動，不會默默改用別的來源。

### 本地交互作用資料表（`DDI_PROVIDER=table`）

```bash
DDI_PROVIDER=table DDI_TABLE_FILES=data/ddi_table_sample.csv python -m twddi.cli 脈優 素果 吐納麥 伯基 可化凝
```

`data/ddi_table_sample.csv` 是示範表（內容標 [示範]，不可臨床使用）。
正式使用請換成院內 HIS 匯出，或您有授權的交互作用資料庫檔。
商用 DDI 資料庫匯出成表格前，請先確認授權允許這樣使用；本程式不附任何第三方交互作用資料。

每列一組「藥 A、藥 B」，欄名自動辨識（大小寫、空白、底線不拘；`#` 開頭的列當註解）：

| 用途 | 可辨識的欄名（任一） |
|---|---|
| 藥 A（必要） | `drug_a`、`ingredient_a`、`drug1`、`藥品A`、`成分A`、`成份A`、`藥物A` |
| 藥 B（必要） | `drug_b`、`ingredient_b`、`drug2`、`藥品B`、`成分B`、`成份B`、`藥物B` |
| 嚴重度 | `severity`、`level`、`嚴重度`、`嚴重程度`、`等級`、`分級` |
| 說明 | `description`、`interaction`、`summary`、`說明`、`交互作用`、`交互作用說明` |
| 處置 | `management`、`recommendation`、`處置`、`建議`、`處置建議` |
| 證據 | `evidence_level`、`evidence`、`documentation`、`證據等級`、`證據` |
| 詳細說明 | `extended_description`、`details`、`詳細說明` |

- 藥名請用**成分學名（英文）**。比對時會去鹽、統一英美拼字與別名，例如 `aspirin` 與 `acetylsalicylic acid` 視為同一成分。
- 可以放多個檔（`DDI_TABLE_FILES=a.csv,b.xlsx`），會合併使用。
- 缺藥名的列會略過；`--selfcheck` 會列出略過了哪幾列。
- `DDI_TABLE_NAME` 是畫面上顯示的來源名稱，例如 `院內DDI表`。

### 嚴重度對照（`DDI_SEVERITY_MAP`）

各資料來源的分級不同。程式內部統一成 重大／中度／輕微／未分級（major／moderate／minor／unknown）。
預設對照如下（大小寫不拘）：

| 原始分級 | 統一成 |
|---|---|
| major、contraindicated、severe、serious、high、禁忌、重大、嚴重 | 重大 |
| moderate、medium、中度、中等 | 中度 |
| minor、low、輕微、輕度 | 輕微 |
| 其他 | 未分級 |

其他分級制度請自行設定，例如 A/B/C/D/X 制：

```
DDI_SEVERITY_MAP=X=major,D=major,C=moderate,B=minor,A=minor
```

**這是臨床判斷，請由您或藥劑部決定**。例如「禁忌」預設歸到「重大」，兩者處置意義並不完全相同。
原始分級和統一分級不同時，結果卡片會另外顯示「原始分級 X」。
`--selfcheck` 會列出資料表裡出現的每種分級、各幾筆、對到哪一級；沒設定對照的分級會出現在 `severity_warning`。

### 「未收錄」與替代藥（`SURROGATE_ON_MISSING`）

- DrugBank US 查不到，代表「未在美國上市」，所以用 ATC 同組的美國上市藥代替查詢（標 \*）。
- 本地資料表查不到，代表「資料表從沒出現過這個成分」。替代藥會從「資料表有收錄的藥」裡找。

**注意**：許多院內 DDI 表只列「有交互作用」的組合。
這時查不到常常代表「沒有已知交互作用」，而不是「資料表沒收這個藥」。
用替代藥查反而可能報出原藥沒有的交互作用。
這種資料表建議設 `SURROGATE_ON_MISSING=0`：
查不到的藥會列在「無法對應」，並註明未啟用替代藥，不會用別的藥代替。

### 自訂轉接頭

要接院內 HIS 或其他 DDI API：

1. 寫一個類別，繼承 `twddi.providers.base.DDIProvider`。
2. 實作兩個方法，把那家的回傳欄位翻成統一格式。主流程只認這個格式：

```python
# his_adapter.py（放在 run.py 同一層）
from twddi.providers.base import DDIProvider, IngredientHit, Interaction, count_request, normalize_severity


class HISProvider(DDIProvider):
    key = "his"
    name = "院內 HIS"                     # 畫面上的來源名稱
    remote = True                         # 會呼叫外部服務 → 結果顯示請求次數
    missing_phrase = "未收錄"              # 註腳：「在 院內 HIS 未收錄」
    coverage_phrase = "院內 HIS 有收錄的藥"  # 替代藥的範圍

    def __init__(self, s, cache, transport=None):
        self.s = s

    async def find_ingredient(self, name):
        count_request()  # 每送出一個外部請求呼叫一次
        ...              # 查到：return IngredientHit(id="HIS 的成分代碼", name="Warfarin")
        return None      # 查不到：主流程依 SURROGATE_ON_MISSING 找替代藥（標 *）

    async def interactions(self, ids):
        count_request()
        ...              # 對每一筆回傳：
        return [Interaction(a_id="…", b_id="…", severity=normalize_severity("X"), severity_raw="X",
                            description="…", management="…")]
```

3. 在 `.env` 設 `DDI_PROVIDER=his_adapter:HISProvider`。
   也可以登記到 `twddi/providers/__init__.py` 的 `REGISTRY`，改用短名稱。
4. 可選：`atc_codes(id)`、`selfcheck()`、`aclose()`。

`tests/test_providers.py` 裡的 `FakeHISProvider` 是可以直接執行的完整範例。
同一份測試也用來確認每個轉接頭都符合同一套規格（`test_provider_contract`）。

## 條碼輸入（條碼槍、手機、POS）

除了打字，也可以直接掃藥盒或藥袋上的條碼加入用藥：

| 裝置 | 怎麼接 | 條件 |
|---|---|---|
| USB／藍牙條碼槍（鍵盤模式，POS 常見） | 插上就能用，游標停在網頁任何地方都可以直接掃，不必先點輸入框 | 切換成**英文輸入法**（注音會攔截條碼）；掃描器結尾送 Enter（多數出廠預設） |
| 手機當掃描器 | 電腦端按「手機／POS 配對」，手機掃畫面上的 QR Code，之後手機掃到的藥會自動出現在電腦清單 | 手機與伺服器在同一院內網路；`APP_HOST=0.0.0.0`（須設存取碼；手機只憑配對通道，不必輸入存取碼）。「即時相機」需 HTTPS，「拍照辨識」HTTP 就能用 |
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
- `barcodes.csv` 寫入時有鎖，並中和 `= + - @` 開頭的儲存格（防止用 Excel 開啟時被當成公式執行）。
- 配對 token 放在網址 `#` 後面，不會出現在伺服器紀錄；配對通道只存在記憶體，12 小時後失效。

### 手機即時相機需要 HTTPS

瀏覽器規定：只有 HTTPS（或本機）網頁才能開啟即時相機。院內用自簽憑證即可：

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 825 -keyout key.pem -out cert.pem -subj "/CN=tw-ddi" -addext "subjectAltName=IP:192.168.1.20"
```

（把 `192.168.1.20` 換成伺服器的院內 IP；也可以用 mkcert 產生手機信任的憑證。）然後在 `.env` 設定：

```
APP_HOST=0.0.0.0
APP_ACCESS_KEY=<自訂一組存取碼>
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
- token 被撤銷後自動重換、token ttl、短效 token 的換發時機
- 名稱搜尋端點自動偵測與退路、區域過濾檢查
- 預設不寫磁碟快取、DrugBank 請求計數
- 資料來源轉接頭：DrugBank 與本地資料表符合同一套規格、切換來源後結果不變、中文欄名與別名、嚴重度對照、不找替代藥模式、自訂轉接頭（模組:類別）、設定錯誤時拒絕啟動
- 存取碼、cookie 登入、未設存取碼只准本機、run.py 拒絕啟動、節流、長度上限、CSP、/api/docs 預設關閉
- 自動對應的確認規則、替代藥依據與信心等級
- 條碼解析（EAN、GS1 DataMatrix、藥袋多代碼）、學習、CSV 公式注入防護、配對通道

## 檔案結構

```
run.py                 啟動網頁
twddi/config.py        設定（.env）
twddi/providers/       交互作用資料來源轉接頭（DDI_PROVIDER 切換）
  base.py              統一格式（IngredientHit、Interaction）、嚴重度對照、轉接頭介面
  drugbank.py          DrugBank：token 換發、重試、快取、端點偵測、DDI
  table.py             本地交互作用資料表（CSV/XLSX）
  __init__.py          登記處、設定檢查
twddi/tw_drugs.py      台灣藥品檔載入 + 本地模糊搜尋
twddi/resolver.py      台灣藥品 → 資料來源成分、替代藥邏輯
twddi/service.py       DDI 主流程、結果翻回台灣品名、警示
twddi/medgemma.py      MedGemma 用戶端
twddi/web.py           FastAPI（/api/search、/api/ddi、/api/barcode、/api/scan/…）
twddi/barcode.py       條碼解析（EAN／GS1／院內碼）、對應、學習
twddi/scanhub.py       手機／POS 配對通道（即時推送）
twddi/static/index.html 網頁介面（app.js 為其程式）
twddi/static/scan.html 手機掃描頁（scan-page.js 為其程式）
twddi/static/scanner.js 條碼槍、相機、拍照、序列埠的共用程式
twddi/static/vendor/   條碼辨識引擎 zxing-wasm（MIT，已內附，不需連外網）
tools/serial_bridge.py 序列埠條碼槍 → 配對通道
twddi/cli.py           命令列
twddi/mock_drugbank.py 模擬 DrugBank（測試/展示）
data/                  台灣藥品示範檔、人工替代藥對照表、交互作用示範表（ddi_table_sample.csv）
tests/                 自動測試（test_providers.py 含自訂轉接頭範例）
```
