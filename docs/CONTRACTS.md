# 介面契約

> 由 lead（Claude）維護。型別定義在 [backend/app/schemas.py](../backend/app/schemas.py)，本文件說明模組邊界、端點與事件。Codex 任務不改這兩個檔案；需要改時，在回報中提出。
> 規格來源：[DESIGN.md](DESIGN.md)。

## 1. 模組邊界

| 模組 | 對外提供 | 依賴 |
|---|---|---|
| `core/` | `db.connect()`、`seed.reset(scenario)`、`clock.now()`（可加速的模擬時鐘）、帳務讀寫函式（餘額、交易、約定、帳單、限額、事件） | 無 |
| `guard/` | `evaluate(proposal: Proposal, ctx: GuardContext) -> GuardDecision`；`select_questions(decision, ctx) -> list[Question]`；`compute_semantic_level(result, conversation) -> (level, kept_evidence, follow_up_question)` | 只依賴 `schemas`。**純函式**：不讀資料庫、不讀時鐘、不呼叫網路 |
| `cards/` | `propose(customer_id, proposal, actor) -> Card`；`build_context(customer_id, proposal, stage) -> GuardContext`（負責算出 `transferred_today`、`recurring_payment_match`、`new_suspicious_events_since_hold`，並幫答案填 `answered_at`）；確認、取消、回答端點 | `core`、`guard`、`verify`、`cases` |
| `verify/` | `issue(card_id) -> verify Card`；`check(card_id, code) -> bool` | `core` |
| `agent/` | `POST /chat`；工具迴圈；`AI_MODE=offline` 的腳本化回應 | `core`（讀取）、`cards.propose`（提案）、`guard` 的語意判讀 prompt |
| `cases/` | 建案、併案、行員處置、信任聯絡人通知、稽核紀錄 | `core` |
| `scam/` | 截圖分析 `analyze(image or text) -> SemanticResult` | `agent` 的 Bedrock 封裝 |

`propose()` 是 Agent 唯一能碰交易的入口，沒有任何執行函式對 Agent 開放。

## 2. 身分（模擬）

請求帶 `Authorization: Bearer <token>`，token 由種子資料固定：

| token 形式 | 身分 | 能做 |
|---|---|---|
| `cust-<customer_id>` | 客戶 | 讀自己的資料、對話、回答卡片、確認、取消、驗證 |
| `agent-svc` | Agent 服務 | 讀取、提案。**呼叫任何確認或驗證端點一律 403**（7.2 第 1 點） |
| `teller-<id>` | 行員 | 案件讀取與處置 |
| `contact-<customer_id>` | 信任聯絡人 | 讀自己的通知、回報疑慮 |
| `demo` | demo 控制台 | `/demo/*` |

`customer_id` 一律從 token 取得，不接受請求內容或模型傳入。

## 3. 端點

前端經 Next.js 的 `/api/*` 轉送到後端同名路徑（已有 `/api/health`）。

### 客戶

| 方法與路徑 | 請求 | 回應 |
|---|---|---|
| `POST /chat` | `{ text, card_id?, attachment_id? }`；`card_id` 表示這段文字是在哪張卡片上輸入或點選的（例：在轉帳卡輸入「改成 3 萬」），Agent 以它為上下文產生新卡 | SSE 串流（第 4 節）：`message.delta`…、`card`…、`message.done` |
| `GET /chat/history` | — | `{ messages: ConversationMessage[], cards: Card[] }` |
| `POST /uploads` | multipart 圖片 | `{ attachment_id }` |
| `GET /me/summary` | — | `{ customer, accounts[], recent_transactions[] }` |
| `POST /cards/{id}/answer` | `AnswerRequest` | `{ card: Card, next_cards: Card[] }`；`free_text` 交回 Agent，不直接執行。對已答完的問題卡送空的 `answers`：冷靜期已過就重新評估，`next_cards` 帶結果（還沒到期就是空陣列）；`/app` 目前用這個輪詢，C6 的 `/events` 推送上線後改用推送 |
| `POST /actions/{card_id}/confirm` | `ConfirmRequest` | `ConfirmResult`；有未結案暫緩 → 409 `{"detail": {"code": "hold_open", "cards": Card[]}}`（暫緩的冷靜卡與問題卡）；版本不符 → 409 `{"detail": {"code": "version_mismatch"}}`；卡片已處理 → 409 `{"detail": {"code": "card_closed"}}`；第 1 層擋下（`blocked`）→ 409，本體是 `ConfirmResult`（`status: "rejected"`，`card` 為說明卡，沒有 `detail`）；Agent token → 403。同一 `idempotency_key` 重送會拿到第一次的回應 |
| `POST /actions/{card_id}/cancel` | — | `{ card }`；暫緩只設 `transaction_cancelled`，不解除 |
| `POST /verify/{card_id}` | `VerifyRequest` | `ConfirmResult`（驗證通過即執行，同一資料庫交易內完成） |

### 行員

| 方法與路徑 | 請求 | 回應 |
|---|---|---|
| `GET /teller/cases` | `?status=open` | `Case[]`，依優先度排序 |
| `GET /teller/cases/{id}` | — | `Case` |
| `POST /teller/cases/{id}/release` | `ReleaseRequest`（帶行員看到的 `Case.proposal_version`） | `Case`；建立單筆、限時、一次性的放行（5.5）；案件的提案在行員看過之後被換掉（客戶改金額或改匯他戶）→ 409 `{"detail": {"code": "case_proposal_changed"}}`，行員要重新檢視 |
| `POST /teller/cases/{id}/keep` | `{ note }` | `Case` |
| `POST /teller/cases/{id}/report` | `{ note }` | `Case`（模擬報警） |
| `POST /teller/cases/{id}/feedback` | `{ feedback: "correct" \| "false_positive" }` | `Case` |

### 信任聯絡人

| 方法與路徑 | 請求 | 回應 |
|---|---|---|
| `GET /contact/notifications` | — | `ContactNotification[]` |
| `POST /contact/notifications/{id}/flag` | — | `{ ok }`；把案件升級（不能解除暫緩） |

### demo 控制台

| 方法與路徑 | 請求 | 回應 |
|---|---|---|
| `POST /demo/reset` | `{ scenario?: "baseline" \| "scam" \| "car" }` | `{ ok, customers[] }`；重設資料與時鐘；`customers[]` 每項 `{ id, name, scenario? }`（`/demo/state` 同） |
| `GET /demo/otp/{card_id}` | — | `{ code, expires_at }`；只有 `demo` token 能呼叫，供控制台顯示模擬簡訊驗證碼 |
| `POST /demo/clock` | `{ advance_minutes }` | `{ now }`（模擬時間加速，例如讓約定生效、冷靜期到期） |
| `PUT /demo/config` | `{ cooldown_seconds }` | `{ ok }`；demo 預設 60 秒 |
| `GET /demo/state` | — | `{ now, cooldown_seconds, customers[] }` |

### 評估（第 4 波）

| 方法與路徑 | 回應 |
|---|---|
| `GET /governance/metrics` | 讀 `eval/out/metrics.json`：四版本比較、樣本數、信賴區間、規則貢獻、版本 |

## 4. 即時事件（SSE）

`POST /chat` 直接回 SSE。其他畫面訂閱 `GET /events?channel=customer|teller|contact`（同樣用 token 認身分）。每則事件是 `StreamEvent`：`event: <type>`、`data: <JSON>`。

| type | data | 誰會收到 |
|---|---|---|
| `message.delta` | `{ message_id, text }` | 客戶（對話串流） |
| `message.done` | `{ message_id }` | 客戶 |
| `card` | `Card` | 客戶 |
| `card.updated` | `Card` | 客戶（卡片變灰、狀態改變、冷靜期到期） |
| `case.created` / `case.updated` | `Case` | 行員 |
| `contact.notification` | `ContactNotification` | 信任聯絡人 |
| `error` | `{ code, message }`；AWS 憑證失效為 `aws_credentials`，OpenAI key 缺少或無效為 `openai_credentials` | 客戶 |

## 5. 卡片顯示資料 `card.data`

前端（`frontend/components/cards/CardView.tsx`）只看這些欄位，文字一律是給客戶看的繁體中文。

| kind | `data` 欄位 |
|---|---|
| 共用 | `rows: [{ label, value, emphasis?, note? }]`（金額那列 `emphasis: true`；核驗戶名放在收款人那列的 `note`，例「銀行核驗戶名：林○明」）；`free_text_hint?` |
| `info` | `rows` |
| `confirm` | `rows`（轉出、轉入、用途、金額）；`guard.decision == "step_up"` 時前端自動顯示「確認後需要再驗證」 |
| `verify` | `hint`（例「驗證碼已傳送到 0912-***-678，5 分鐘內有效。」）；選項只放取消 |
| `cooldown` | `rows`、`until`（冷靜期結束的 ISO 時間）、`steps`（接下來會發生什麼，2–3 句）；客戶看得到的理由取自 `guard.reasons[].text`，只列加分項 |
| `questionnaire` | 題目放 `card.questions`；選項只放「找真人行員」（escalate）與「取消這筆交易」（cancel） |
| `form` | `fields: [{ id, label, placeholder?, value? }]`；送出走 `/cards/{id}/answer`，每個欄位一個 `Answer`（`question_id` = 欄位 id，值放 `other_text`） |
| `scam_analysis` | `level`、`type_label`、`signs[]`、`advice` |
| `fraud_report` | `items[]` |

客戶端文案不用紅色字眼，也不指責客戶（DESIGN 12.2）。

## 6. 不變條件（測試必須涵蓋）

- 前端不做風險判斷，只顯示後端給的卡片與決策（12.2）。
- 只有 `action: "confirm"` 的選項會呼叫確認端點；其他選項與自由輸入都交回 Agent，產生新卡片時舊卡設為 `superseded`。
- 驗證碼不進日誌、對話紀錄與模型輸入。
- 外部文字（交易備註、收款人暱稱、帳單說明、截圖內容）以 `role: "external"` 進入對話，永遠不當指令。
- DESIGN 10.2 的兩個預期分數表（詐騙 65→80、誤擋可恢復 65→45）各有一個端到端測試。
