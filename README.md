# 防詐守門網銀 Agent

臺大 × 華南金融科技黑客松｜賽道 2 AI 金融信任與安全

> Agent 讓轉帳變得很順，也讓被騙變得很順。我們只在有風險的地方把摩擦加回來。

用自然語言查帳、轉帳或繳費，每個會動到錢的操作都要經過 Agent 無法繞過的後端防詐守門層。Agent 只具備查詢與提案權限，交易須由客戶在網銀確認。低風險交易照常辦理，有疑慮時先提問、加強驗證或暫緩，再依銀行可核實的資料決定下一步。

![demo](docs/img/demo.png)
<!-- 由專案負責人補上這張 demo 截圖。 -->

## 展示重點

- **三層守門**｜依序檢查硬性限制、暫緩事由和風險分數。R01–R16 涵蓋交易特徵、近期操作旅程及語意證據等訊號。
- **冷靜期與關懷提問**｜暫緩時用問題卡詢問付款用途與收款關係，拿答案和銀行資料比對，再依解除條件重新評估或交由行員核實。
- **後端確認**｜`POST /actions/{card_id}/confirm` 核對提案歸屬與版本，以後端保存的內容重新評估，序列化同一客戶的確認，確保同一筆最多扣款一次。Agent 沒有執行工具，使用 Agent 憑證呼叫會收到 403。
- **明細備註夾帶指令**｜演示 Agent 即使讀到偽裝成系統通知的入帳備註，最多只能提出交易，仍須通過守門層並由客戶確認。
- **截圖防詐分析**｜上傳可疑訊息截圖，多模態模型引用其中的線索，搭配知識庫說明可能的詐騙手法。沒有準備付款時也可使用。
- **可重現的評估**｜四個偵測版本（單筆規則、加旅程、加問答核驗、加語意證據）各跑兩種放行政策（轉行員或符合條件時依 R16 放行）。案例由模型標註，未經人工複核，供重現比較方法，不宣稱「擋下 X% 的詐騙」。[標註紀錄](eval/cases/README.md)
- **評估與治理**｜`/governance` 可查看評估指標、規則命中，以及金管會參考原則對應的系統控制與尚存缺口。

## 快速啟動

在 Windows PowerShell 從專案根目錄執行。需要 Node.js（可用 24）、npm、Python 3.13 與 uv。使用 `AI_MODE=offline` 就能啟動整套本機展示，無須 API 金鑰或 AWS 憑證。對話使用離線腳本，截圖功能的即時影像辨識由線上模型提供。

```powershell
uv sync --directory backend --locked
npm --prefix frontend ci
```

在第一個終端啟動後端。省略 `--reload`，避免 SSE 連線開啟時重新載入卡住。[已知問題](ISSUES.md)

```powershell
$env:AI_MODE = "offline"
uv run --directory backend --locked python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

在第二個終端從專案根目錄啟動前端。

```powershell
npm --prefix frontend run dev
```

開啟 [`/demo`](http://127.0.0.1:3000/demo)。控制台並排顯示客戶與行員畫面，可將模擬資料重設為「基本」、「詐騙」或「買車」，也可快轉模擬時間和調整冷靜期。第一次可選「基本」，在客戶欄輸入「這個月房租轉給房東」，再依卡片提示操作。

其他頁面可直接開啟 [`/app` 客戶網銀](http://127.0.0.1:3000/app)、[`/teller` 行員後台](http://127.0.0.1:3000/teller)、[`/contact` 信任聯絡人](http://127.0.0.1:3000/contact)及 [`/governance` 評估與治理](http://127.0.0.1:3000/governance)。

## 架構

Next.js 透過 REST 與 SSE 連接 FastAPI。後端負責 Agent 工具迴圈、守門、卡片與確認、案件管理和截圖分析，SQLite 保存模擬帳務、暫緩、案件與稽核資料。模型預設使用 OpenAI，可切換 Bedrock 或離線腳本。

```text
Next.js → FastAPI（Agent、守門、卡片／確認、案件、截圖分析）→ SQLite
             └─ 模型介面（OpenAI 預設／Bedrock／離線腳本）
```

延伸閱讀見 [設計文件](docs/DESIGN.md)、[介面契約](docs/CONTRACTS.md) 與 [評估重跑說明](eval/README.md)。

**資料與品牌**｜所有資料均為合成資料，「示範銀行」為虛構品牌。

## 開發者設定

開發分工與時程見 [docs/PLAN.md](docs/PLAN.md)。

### Windows 本機開發

使用 Node.js（此環境已用 24 驗證）、npm、Python 3.13 和 uv。從專案根目錄執行一次：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
if (-not (Test-Path frontend/.env.local)) { Copy-Item frontend/.env.example frontend/.env.local }
uv sync --directory backend --locked
npm --prefix frontend ci
```

在專案根目錄的 `.env` 填入 `OPENAI_API_KEY`。可執行下列指令，用合成資料檢查模型的工具呼叫、串流回覆和 JSON 結構化輸出：

```powershell
uv run --directory backend --locked python -m app.check_openai
```

無 API key 時，可設定 `AI_MODE=offline` 啟動腳本化回應。若要使用 Workshop 的模型，設定 `AI_MODE=bedrock` 並完成下方的 AWS 帳號確認。

在兩個 PowerShell 終端分別啟動 API 與前端：

```powershell
uv run --directory backend --locked python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```powershell
npm --prefix frontend run dev
```

- 前端 [127.0.0.1:3000](http://127.0.0.1:3000)
- API 與 SQLite 檢查 [127.0.0.1:8000/health](http://127.0.0.1:8000/health)
- 經過 Next.js 的 API 檢查 [127.0.0.1:3000/api/health](http://127.0.0.1:3000/api/health)

正式建置 `npm --prefix frontend run build` 使用 Webpack。這台 Windows 的 Turbopack 在正式建置時無法啟動 CSS 編譯子程序。

### 環境設定

| 位置 | 鍵 | 用途 |
| --- | --- | --- |
| `.env` | `AI_MODE` | 預設 `openai`，可切換為 `bedrock` 或 `offline`。 |
| `.env` | `OPENAI_API_KEY` | OpenAI API key。缺少或無效時，首次模型呼叫會回傳 `openai_credentials`。 |
| `.env` | `OPENAI_MODEL` | OpenAI 模型 ID，預設 `gpt-6.2-sol`。 |
| `.env` | `SQLITE_PATH` | 預設 `.cache/data/demo.sqlite3`，相對於專案根目錄。 |
| `.env` | `AWS_PROFILE` | `ntu-hn-workshop`，競賽臨時憑證的專用 profile。 |
| `.env` | `AWS_SHARED_CREDENTIALS_FILE` | 預設 `.aws-local/credentials`，相對於專案根目錄。 |
| `.env` | `AWS_REGION` | 填 Workshop 指定的工作區域。 |
| `.env` | `AWS_WORKSHOP_ACCOUNT_ID` | 填 Workshop 帳號 ID，用於驗證呼叫目標。 |
| `.env` | `BEDROCK_MODEL_ID` | 實測可用的模型 ID 或推論 profile ID。 |
| `frontend/.env.local` | `BACKEND_URL` | 預設 `http://127.0.0.1:8000`，供 Next.js 伺服器轉送請求。 |

### AWS Workshop 帳號確認

2026-12-01 已在競賽帳號的 `us-west-2` 實測 Claude Haiku 4.5（`us.anthropic.claude-haiku-4-5-20251001-v1:0`）。Bedrock Converse 的圖片輸入、工具呼叫、串流與 JSON Schema 輸出均通過。Knowledge Bases、Guardrails、Transcribe、Polly、App Runner 與 EC2 的檢查涵蓋列舉權限。

1. 由報名信箱持有人完成 Workshop Studio 的 Email OTP 登入。從 **AWS account access → Get AWS CLI credentials** 取得短效憑證，並確認指派的 AWS 帳號 ID 和工作 Region。 [AWS Workshop Studio 登入說明](https://catalog.workshops.aws/containers/en-US/setup/workshop-studio/setup)
2. 建立 `.aws-local/` 目錄，將三個欄位寫入 `.aws-local/credentials`。如果 AWS 顯示的範例以 `[default]` 開頭，改為下方的 profile 標題。填入 `.env` 的 `AWS_REGION` 和 `AWS_WORKSHOP_ACCOUNT_ID`。

   ```ini
   [ntu-hn-workshop]
   aws_access_key_id = <AWS 提供的短效 Access Key ID>
   aws_secret_access_key = <AWS 提供的短效 Secret Access Key>
   aws_session_token = <AWS 提供的 Session Token>
   ```

3. 執行唯讀檢查，可選 `--services` 檢查 Knowledge Bases、Guardrails、Transcribe、Polly、App Runner 與 EC2 的列舉權限。Region 應以 Workshop 顯示為準，活動網址中的 `us-east-1` 是 Workshop 網站的端點。

   ```powershell
   uv run --directory backend --locked python -m app.check_aws --services
   ```

4. 從目錄選擇一個依設計需要的 Claude 或 Nova 候選模型，並用 `--model` 填入可呼叫的模型或推論 profile ID。`--foundation-model` 可額外唯讀查詢一個基礎模型的可用狀態。`--invoke` 限定在指定帳號依序做四次小型合成資料測試，分別驗證圖片、工具呼叫、串流與 JSON Schema 結構化輸出。設定 `BEDROCK_MODEL_ID` 前，以這些實際結果為準。某些第三方模型首次呼叫會啟用 AWS Marketplace 訂閱，Claude 可能需要先提交使用情境。 [Bedrock 模型存取說明](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

   ```powershell
   uv run --directory backend --locked python -m app.check_aws --invoke --model '填入模型或推論 profile ID'
   ```

#### 憑證過期時

在 Workshop Studio 按 **Get AWS CLI credentials**，複製任一種格式（`[default]` 區塊、bash `export`、PowerShell `$Env:`、Windows `set` 或 JSON 都可以），然後執行：

```powershell
uv run --directory backend --locked python -m app.refresh_credentials
```

指令會從剪貼簿讀取憑證，先用 STS 確認有效且屬於 `.env` 的 Workshop 帳號，通過後才寫入 `.aws-local/credentials` 的 `[ntu-hn-workshop]`。驗證失敗時不會動到原本的檔案。

後端一律透過 `app.bedrock.BedrockRuntime` 呼叫 Bedrock。它會在憑證檔變更後的下一次呼叫自動改用新憑證，不需要重開 uvicorn。憑證失效時，API 回傳 503 和 `"error": "aws_credentials"`，前端可據此提示更新。只有報名信箱持有人能登入 Workshop Studio，Demo 前由此人先更新一次憑證。

`.gitignore` 排除本機環境檔、憑證、資料庫和快取。使用合成資料進行開發，並在 2026/12/4 21:00（臺灣時間）競賽環境關閉前，把原始碼與合成評估成果保存在本機或團隊儲存庫。
