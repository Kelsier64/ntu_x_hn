"""Customer-facing display data for workflow cards."""

from app import schemas as s
from app.core import bank

from .context import source_account_id


def row(label, value, **extra):
    return {"label": label, "value": value, **extra}


def money(label, amount):
    return row(label, f"NT$ {amount:,}", emphasis=True)


def masked_account_label(account_no: str) -> str:
    return f"活期存款 ****{account_no[-4:]}"


def _payee(record):
    return row("轉入", f"{record['nickname']} · {record['bank_code']}-{record['account_no']}",
               note=f"銀行核驗戶名：{record['verified_name']}")


def proposal_display(conn, customer_id, proposal):
    account_id = source_account_id(proposal)
    account = bank.get_account(conn, customer_id, account_id) if account_id is not None else None
    source = [row("轉出", masked_account_label(account["account_no"]))] if account else []
    match proposal:
        case s.TransferProposal():
            payee = bank.get_payee(conn, customer_id, proposal.payee_id)
            return "確認轉帳", [
                *source, *([_payee(payee)] if payee else []),
                row("用途", proposal.purpose or proposal.memo or "一般轉帳"), money("金額", proposal.amount),
            ]
        case s.AddPayeeProposal():
            return "確認新增約定帳戶", [
                row("收款帳戶", f"{proposal.bank_code}-{proposal.account_no}"),
                row("帳戶暱稱", proposal.nickname), row("生效時間", "新增後一天"),
            ]
        case s.ChangeLimitProposal():
            return "確認調整轉帳限額", [*source, money("每日限額", proposal.new_daily_limit)]
        case s.PayBillProposal():
            bill = bank.get_bill(conn, customer_id, proposal.bill_id)
            return "確認繳費", [*source, row("用途", bill["kind"]), money("金額", bill["amount"])] if bill else source
        case s.TrustedContactProposal():
            return "確認信任聯絡人", [
                row("姓名", proposal.name), row("電話", proposal.phone),
                row("交易明細分享", "同意分享" if proposal.share_details else "僅通知有交易暫緩"),
            ]
        case s.PredeclareProposal():
            payee = bank.get_payee(conn, customer_id, proposal.payee_id)
            return "確認大額轉帳報備", [
                *([_payee(payee)] if payee else []), row("用途", proposal.note or "大額轉帳報備"),
                money("金額", proposal.amount),
            ]


CANCEL = s.CardOption(id="cancel", label="取消這筆交易", action="cancel")
ESCALATE = s.CardOption(id="escalate", label="找真人行員", action="escalate")
