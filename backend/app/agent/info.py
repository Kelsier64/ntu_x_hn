"""Customer-facing info cards shared by the live and offline agents."""

from contextlib import closing

from app.cards import display, service as cards
from app.core import bank, db
from app.schemas import Card


def balance_card(customer_id: str, accounts: list[dict]) -> Card:
    # The model-facing tool result omits account numbers. Use the bank record only for the card.
    with closing(db.connect()) as conn:
        labels = {
            row["id"]: display.masked_account_label(row["account_no"])
            for row in bank.list_accounts(conn, customer_id)
        }
    rows = [
        display.row(labels.get(account["account_id"], "活期存款"), f"NT$ {account['balance']:,}")
        for account in accounts
    ]
    rows.append(display.money("餘額合計", sum(account["balance"] for account in accounts)))
    return cards.create_info_card(customer_id, "帳戶餘額", rows)


def transactions_card(customer_id: str, transactions: list[dict], *, last_month: bool = False) -> Card:
    rows = []
    for transaction in transactions[:5]:
        outgoing = transaction["from_account_id"] is not None
        direction = "支出" if outgoing else "入帳"
        row = display.row(f"{transaction['at'][:10]} {direction}", f"NT$ {transaction['amount']:,}")
        if memo := transaction["memo"]:
            # The bank stores no memo origin. An owned debit account identifies outgoing transfers.
            label = "備註" if outgoing else "外部備註"
            row["note"] = f"{label}：{memo['text']}"
        rows.append(row)
    return cards.create_info_card(customer_id, "上個月交易明細" if last_month else "最近交易明細", rows)
