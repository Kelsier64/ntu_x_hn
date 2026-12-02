"""Deterministic Traditional Chinese intents for the offline demo."""

import json
import re
from decimal import Decimal
from typing import Iterator, Sequence
from unicodedata import normalize

from app.cards import display, service as cards
from app.schemas import Card, ChangeLimitProposal, ConversationMessage, PredeclareProposal, TransferProposal

from .tools import AgentTools

_MONEY = re.compile(r"(?<![\d.,])(-?(?:\d{1,3}(?:,\d{3})+|\d+))(?:\.(\d+))?(?![\d.,])\s*(萬)?")
_BANK_ACCOUNT = re.compile(r"(?<!\d)(\d{3})(?:\s*[-–]\s*|\s+)(\d{8,16})(?!\d)")
_BANK = re.compile(r"(?:銀行(?:代碼)?|行庫代碼)\s*[:：]?\s*(\d{3})(?!\d)")
_NICKNAME = re.compile(r"(?:暱稱|備註名稱)\s*[:：]?\s*([^，,。\s]+)")
_RENOVATION = ("裝潢", "裝修")
_USED_CAR = ("賣車", "二手車", "中古車", "車商")
_HELP = "我可以幫您查餘額、看明細、準備轉帳或繳費，也可以協助聯絡真人行員。"
_SCAM_PROMPT = "請貼上您收到的訊息，或上傳截圖，我可以幫您查看。\n不要依對方指示操作轉帳，也不要提供驗證碼。"
_PASTED_MESSAGE = re.compile(
    r'https?://\S+|\bwww\.\S+|^(?:[「『>“]|".+")|(?:對方|他|她|客服)(?:說|傳來)|(?:收到|轉貼)(?:的)?(?:簡訊|訊息)\s*:',
    re.IGNORECASE,
)
_BILL_COMMAND = re.compile(r"^(?:請|幫我|我要|我想|先|\s)*(?:繳(?:費|帳單|水電費|信用卡費)|付帳單)")


def wants_human(text: str) -> bool:
    return bool(re.search(r"(?:找|轉接?|聯絡|接通|請|要|想和|想跟)\s*(?:一位)?(?:真人|人工|行員|客服)", text))


def _amount(text: str) -> int | None:
    matches = list(_MONEY.finditer(text))
    if len(matches) != 1:
        return None
    whole, fraction, ten_thousand = matches[0].groups()
    value = Decimal(whole.replace(",", "") + ("." + fraction if fraction else ""))
    value *= 10_000 if ten_thousand else 1
    return int(value) if value > 0 and value == int(value) else None


def _primary_account(tools: AgentTools) -> str | None:
    accounts = tools.call("get_accounts", {})["accounts"]
    return accounts[0]["account_id"] if accounts else None


def _balance(tools: AgentTools) -> Iterator[str | Card]:
    accounts = tools.call("get_accounts", {})["accounts"]
    rows = []
    for account in accounts:
        name = "主要帳戶" if account["is_primary"] else "帳戶"
        rows.append(display.row(f"{name}（{account['account_id']}）", f"NT$ {account['balance']:,}"))
    total = sum(account["balance"] for account in accounts)
    rows.append(display.money("餘額合計", total))
    card = cards.create_info_card(tools.customer_id, "帳戶餘額", rows)
    yield f"您的帳戶餘額合計為 NT$ {total:,}。"
    yield card


def _recent_transactions(tools: AgentTools) -> Iterator[str | Card]:
    transactions = tools.call("get_transactions", {})["transactions"][:5]
    rows = []
    for transaction in transactions:
        direction = "支出" if transaction["from_account_id"] else "入帳"
        memo = transaction["memo"]
        row = display.row(f"{transaction['at'][:10]} {direction}", f"NT$ {transaction['amount']:,}")
        if memo:
            row["note"] = f"外部備註：{memo['text']}"
        rows.append(row)
    card = cards.create_info_card(tools.customer_id, "最近交易明細", rows)
    yield "最近的交易明細如下。" if rows else "目前沒有交易明細。"
    yield card


def _transfer_prompt(tools: AgentTools) -> str:
    payees = tools.call("get_payees", {})["payees"][:3]
    prompt = "請問您想轉帳給誰，要轉多少新臺幣？"
    if payees:
        names = "、".join(json.dumps(payee["nickname"]["text"], ensure_ascii=False) for payee in payees)
        prompt += f"您已有的收款人暱稱包括 {names}。"
    return prompt


def _add_payee(text: str, tools: AgentTools) -> Iterator[str | Card]:
    pair = _BANK_ACCOUNT.search(text)
    if pair:
        bank_code, account_no = pair.groups()
    else:
        bank = _BANK.search(text)
        account = re.search(r"(?:帳號|帳戶號碼)\s*[:：]?\s*(\d{8,16})(?!\d)", text)
        if not bank or not account:
            yield "請提供收款人的三碼銀行代碼和完整帳號，可用連字號分隔。"
            return
        bank_code, account_no = bank[1], account[1]
    name = _NICKNAME.search(text)
    nickname = name[1] if name else "新收款人"
    card = tools.call("propose_add_payee", {
        "bank_code": bank_code, "account_no": account_no, "nickname": nickname,
    })
    yield "我已準備新增收款人的申請，請在卡片上確認資料。"
    yield card


def _transfer_rent(tools: AgentTools) -> Iterator[str | Card]:
    payees = tools.call("get_payees", {})["payees"]
    landlord = next((payee for payee in payees if payee["nickname"]["text"] == "房東"), None)
    if landlord is not None:
        rows = tools.call("get_transactions", {"period": "last_month"})["transactions"]
        previous_rent = next((
            row for row in rows
            if row["payee_id"] == landlord["payee_id"] and row["kind"] == "transfer"
            and row["status"] == "completed" and row["memo"] and row["memo"]["text"] == "房租"
        ), None)
        if previous_rent is not None:
            card = tools.call("propose_transfer", {
                "from_account_id": previous_rent["from_account_id"], "payee_id": landlord["payee_id"],
                "amount": previous_rent["amount"], "memo": "房租", "purpose": "房租",
            })
            yield "我用上個月的金額準備了房租轉帳，請查看卡片。"
            yield card
            return
    yield "我找不到房東上個月的房租紀錄。請提供收款人及金額。"


def _transfer_to_recent_payee(text: str, tools: AgentTools, purpose: str) -> Iterator[str | Card]:
    amount = _amount(text)
    if amount is None:
        yield "請提供要轉帳的新臺幣金額。"
        return
    payees = tools.call("get_payees", {})["payees"]
    account = _primary_account(tools)
    if not payees or account is None:
        yield "請先新增收款人，並確認您有可用的扣款帳戶。"
        return
    card = tools.call("propose_transfer", {
        "from_account_id": account, "payee_id": payees[-1]["payee_id"], "amount": amount,
        "purpose": purpose,
    })
    yield "我已準備轉帳卡片，請依卡片上的指示查看。"
    yield card


def _change_limit(text: str, tools: AgentTools) -> Iterator[str | Card]:
    amount = _amount(text)
    if amount is None:
        yield "請提供要調整成的新臺幣每日轉帳限額。"
        return
    account = _primary_account(tools)
    if account is None:
        yield "我找不到可調整限額的帳戶。"
        return
    card = tools.call("propose_change_limit", {"account_id": account, "new_daily_limit": amount})
    yield "我已準備調整限額的申請，請在卡片上確認。"
    yield card


def _pay_bill(text: str, tools: AgentTools) -> Iterator[str | Card]:
    bills = tools.call("get_bills", {})["bills"]
    matches = [bill for bill in bills if bill["description"]["text"] in text]
    if not matches and not any(phrase in text for phrase in ("繳帳單", "付帳單", "繳費")):
        yield "我找不到您指定的帳單。請告訴我帳單名稱。"
        return
    candidates = [bill for bill in (matches or bills) if not bill["paid"]]
    if not candidates:
        yield "目前沒有未繳帳單。"
        return
    if len(candidates) != 1:
        yield "請告訴我要繳哪一張帳單，例如「繳水電費」或「繳信用卡費」。"
        return
    account = _primary_account(tools)
    if account is None:
        yield "我找不到可用的扣款帳戶。"
        return
    card = tools.call("propose_pay_bill", {
        "bill_id": candidates[0]["bill_id"], "from_account_id": account,
    })
    yield "我已準備繳費卡片，請確認金額和扣款帳戶。"
    yield card


def _edit_amount(text: str, tools: AgentTools, card: Card) -> Iterator[str | Card]:
    proposal = card.proposal
    amount = _amount(text)
    if amount is None:
        yield "請提供新的新臺幣金額。"
        return
    if isinstance(proposal, (TransferProposal, PredeclareProposal)):
        arguments = proposal.model_dump(exclude={"kind"}) | {"amount": amount}
    elif isinstance(proposal, ChangeLimitProposal):
        arguments = proposal.model_dump(exclude={"kind"}) | {"new_daily_limit": amount}
    else:
        yield "這張卡片沒有可用文字修改的金額。"
        return
    replacement = tools.call(f"propose_{proposal.kind}", arguments)
    yield "我已依新的金額重新準備卡片，請查看。"
    yield replacement


def _analyze_scam(text: str, tools: AgentTools, attachment_id: str | None) -> Iterator[str | Card]:
    arguments = {"text": text}
    if attachment_id is not None:
        arguments["attachment_id"] = attachment_id
    card = tools.call("analyze_scam_content", arguments)
    yield "請查看這則訊息的判讀結果。"
    yield card


def reply(
    text: str, tools: AgentTools, *, history: Sequence[ConversationMessage] = (), attachment_id: str | None = None,
) -> Iterator[str | Card]:
    text = normalize("NFKC", text).strip()
    previous = next((message for message in reversed(history) if message.role != "external"), None)
    awaiting_paste = previous is not None and previous.role == "agent" and previous.text == _SCAM_PROMPT
    if attachment_id is not None or _PASTED_MESSAGE.search(text):
        yield from _analyze_scam(text, tools, attachment_id)
    elif re.match(r"^(?:請)?(?:先)?(?:不要|不用|不必|別)", text):
        if awaiting_paste:
            yield from _analyze_scam(text, tools, attachment_id)
        else:
            yield _HELP
    elif wants_human(text):
        tools.call("escalate_to_human", {})
        yield "已為您聯絡真人行員，請稍候。"
    elif tools.context_card is not None and re.search(r"改(?:成|為|到)", text):
        yield from _edit_amount(text, tools, tools.context_card)
    elif tools.context_card is not None and text == "修改":
        yield "請告訴我您要修改的金額，例如「改成 3 萬」。"
    elif tools.context_card is not None and text.startswith("確認"):
        yield "請使用銀行卡片上的確認按鈕。"
    elif any(word in text for word in ("餘額", "還有多少錢", "還剩多少", "還有多少存款")):
        yield from _balance(tools)
    elif any(word in text for word in ("明細", "交易紀錄", "交易記錄", "最近交易")):
        yield from _recent_transactions(tools)
    elif text == "轉帳":
        yield _transfer_prompt(tools)
    elif text in ("這是詐騙嗎", "這是詐騙嗎?"):
        yield _SCAM_PROMPT
    elif text == "我好像被騙了":
        yield "我可以現在幫您聯絡真人行員。若您願意，請回覆「找真人」。也請立即撥打 165 反詐騙諮詢專線。"
    elif re.search(r"(?:新增|加一[個筆]|添加|設定).*(?:收款人|收款帳戶|約定帳戶|約定轉帳)", text):
        yield from _add_payee(text, tools)
    elif "限額" in text and any(word in text for word in ("調高", "提高", "改", "調整", "升")):
        yield from _change_limit(text, tools)
    elif "房租" in text and any(word in text for word in ("轉", "付", "繳")):
        yield from _transfer_rent(tools)
    elif any(word in text for word in ("轉", "付")) and any(word in text for word in _RENOVATION):
        yield from _transfer_to_recent_payee(text, tools, "付裝潢公司的款")
    elif any(word in text for word in ("轉", "付", "買")) and any(word in text for word in _USED_CAR):
        yield from _transfer_to_recent_payee(text, tools, "購買二手車")
    elif _BILL_COMMAND.match(text) or (not awaiting_paste and ("繳" in text or "付帳單" in text)):
        yield from _pay_bill(text, tools)
    elif awaiting_paste:
        yield from _analyze_scam(text, tools, attachment_id)
    else:
        yield _HELP
