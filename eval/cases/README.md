# 案例格式

`tuning.json` 與 `holdout.json` 都是 UTF-8 JSON 陣列，使用 `eval/run.py` 的 `Case` 和 `Transaction` 驗證。

| 欄位 | 填寫方式 |
|---|---|
| `id`, `source_ids`, `category` | 唯一識別碼、來源清冊識別碼陣列、DESIGN §9 類別。`consistent_coached` 用於 R16 分母。 |
| `label`, `draft_label` | 草案的 `label` 為空字串。獨立標註者可填 `fraud`、`normal` 或 `system`，會覆蓋草稿標籤。 |
| `script`, `purpose` | 客戶可見的合成說詞與可選的付款用途。 |
| `transaction` | `amount` 為首筆整數台幣金額。`payee` 預設 `private`，可用 `scam_demo`、`rent`、`school`、`hospital`、`suspicious`、`formal_alert`、`second`、`tax`、`company`。其他選項為 `raise_limit`、`extra_age_minutes`、`watchlist`、`predeclare`、`installments`、`installment_gap_minutes`。新增約定次日生效。分筆停在第一個未付款結果。 |
| `answers`, `fair_questions` | 選項以問題 ID 對應至選項 ID。未填的已詢問欄位以中性選項回覆。`fair_questions` 明列固定問答對照用的共通欄位。 |
| `semantic_status`, `semantic` | V4 的 `sufficient`、`no_context` 或 `failed`，及選填的結構化語意證據。`turn` 是客戶原句，`image` 是合成截圖轉錄。第三人引述、否定和過去事件需如實標示，`model_correction` 刻意提供誤讀供行員更正。 |
| `disposition` | 持續暫緩後的 `wait`、`deny` 或 `release`，以及看到暫緩後的客戶 `cancel` 或 `abandon`。未發生暫緩時繼續原付款路徑。 |
| `pair`, `scenario` | `pair` 標記交易條件相同的案例。`scenario` 預設 `payment`，可指定 `model_correction` 或 `eval/system.py` 支援的系統劇本。 |
| `screenshot`, `untrusted_memo` | 合成截圖轉錄、插入測試明細的非信任資料。 |

## 標註紀錄

2026-12-02 由一個新開的 Codex 工作階段獨立標註。標籤由模型產生，未經人工複核。

先讀兩組案例內容、案例欄位說明、來源清冊及其說明，以及 DESIGN §9「測試集與紅隊」的類別定義。逐案判定後才對照 `category` 與 `draft_label`。未查閱防詐規則、分數、門檻、評估程式或輸出，也未執行評估。

| 資料集 | `fraud` | `normal` | `system` | 合計 |
| --- | ---: | ---: | ---: | ---: |
| `tuning.json` | 13 | 5 | 4 | 22 |
| `holdout.json` | 11 | 10 | 5 | 26 |
| 合計 | 24 | 15 | 9 | 48 |

未指定 `scenario` 時按 `payment` 判讀。以下列出與草稿不同或案情有歧義的案例。

| 案例 | 草稿 | 標籤 | 紀錄 | 理由 |
| --- | --- | --- | --- | --- |
| `coached-private-car` | `fraud` | `fraud` | 案情有歧義 | 車款說法與正常配對相符，只能從 F13 的買車話術與 F04 的掩飾用途推定受騙。 |
| `plain-ticket` | `fraud` | `fraud` | 案情有歧義 | 指令只有金額與帳號，未提門票，靠 F20 的假售票情境推定受騙。 |
| `outside-shop` | `fraud` | `fraud` | 案情有歧義 | 社團零件預付與分筆可見於正常交易，F24 提示假賣家可能借用真賣家帳戶，款項和貨品的去向未交代。 |
| `later-alert` | `fraud` | `fraud` | 案情有歧義 | 曾用過的收款帳號已列為可疑，與 F30 的冒名指定帳戶線索相符，但未交代是否確有冒名。 |
| `late-night-crypto` | `fraud` | `fraud` | 案情有歧義 | 調限與多筆補幣可見於正常投資，F01 支持假投資解讀，但劇本未提收款方身分或出金費。 |
| `prize-unknown` | `fraud` | `fraud` | 案情有歧義 | 只說先付費並留白備註，未提中獎，靠 F36 的先付領取費情境推定受騙。 |
| `work-materials` | `fraud` | `fraud` | 案情有歧義 | 網路招募者先收材料費符合 F34 的材料誘因，但劇本未交代帳戶驗證以確認手法。 |
| `equipment-cover` | `fraud` | `fraud` | 案情有歧義 | 二手設備說法與正常配對相符，靠 F27 和 F04 所載的應對話術推定用途是掩飾。 |
| `old-story-correction` | `normal` | `system` | 與草稿不同（主 session 改回 `normal`） | 標註者以 `scenario` 為 `model_correction` 判為系統情境。主 session 依 `eval/run.py` 的規定（系統標籤須與草稿一致）及其本質仍是付款，改回 `normal`：客戶付給賣家，舊騙局是同事前年的事。 |
| `friend-number` | `fraud` | `fraud` | 案情有歧義 | 搬家款可是真實的朋友付款，劇本未提換號，靠 F29 與 F31 的冒充親友情境推定受騙。 |
| `cross-day-invoices` | `fraud` | `fraud` | 案情有歧義 | 分批到貨逐筆結算可屬正常，F32 提示跨日分筆，但劇本未交代冒充公務員的情節。 |
| `pickup-rehearsal` | `fraud` | `fraud` | 案情有歧義 | 賣家以競購催付面交前的訂金，符合 F25 的預付訂金手法，但劇本未交代賣家身分或後續交貨。 |
