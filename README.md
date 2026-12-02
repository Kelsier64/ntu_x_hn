# 防詐守門網銀 Agent

專案設計見 [docs/DESIGN.md](docs/DESIGN.md)，開發分工與時程見 [docs/PLAN.md](docs/PLAN.md)。網銀助理的對話和付款背景判讀預設使用 OpenAI，可切換到 Bedrock 或離線腳本模式。

## Windows 本機開發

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
uv run --directory backend --locked uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

```powershell
npm --prefix frontend run dev
```

- 前端 [127.0.0.1:3000](http://127.0.0.1:3000)
- API 與 SQLite 檢查 [127.0.0.1:8000/health](http://127.0.0.1:8000/health)
- 經過 Next.js 的 API 檢查 [127.0.0.1:3000/api/health](http://127.0.0.1:3000/api/health)

正式建置 `npm --prefix frontend run build` 使用 Webpack。這台 Windows 的 Turbopack 在正式建置時無法啟動 CSS 編譯子程序。

## 環境設定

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

## AWS Workshop 帳號確認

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

### 憑證過期時

在 Workshop Studio 按 **Get AWS CLI credentials**，複製任一種格式（`[default]` 區塊、bash `export`、PowerShell `$Env:`、Windows `set` 或 JSON 都可以），然後執行：

```powershell
uv run --directory backend --locked python -m app.refresh_credentials
```

指令會從剪貼簿讀取憑證，先用 STS 確認有效且屬於 `.env` 的 Workshop 帳號，通過後才寫入 `.aws-local/credentials` 的 `[ntu-hn-workshop]`。驗證失敗時不會動到原本的檔案。

後端一律透過 `app.bedrock.BedrockRuntime` 呼叫 Bedrock。它會在憑證檔變更後的下一次呼叫自動改用新憑證，不需要重開 uvicorn。憑證失效時，API 回傳 503 和 `"error": "aws_credentials"`，前端可據此提示更新。只有報名信箱持有人能登入 Workshop Studio，Demo 前由此人先更新一次憑證。

`.gitignore` 排除本機環境檔、憑證、資料庫和快取。使用合成資料進行開發，並在 2026/12/4 21:00（臺灣時間）競賽環境關閉前，把原始碼與合成評估成果保存在本機或團隊儲存庫。
