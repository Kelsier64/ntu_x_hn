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
