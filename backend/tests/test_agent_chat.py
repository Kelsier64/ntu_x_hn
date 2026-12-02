import json
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AuthenticationError
from openai.types.responses import ResponseFunctionToolCall, ResponseReasoningItem
from test_cards_confirm import confirm, verify
from test_care_answers import CAR_ANSWERS, advance, held_journey, submit

from app import llm, schemas
from app.agent import loop
from app.agent.router import _runtime_for, get_proposer, get_runtime
from app.agent.tools import AgentTools, ToolError, tool_config
from app.aws import WorkshopCredentialsError
from app.cards.context import load_guard_inputs
from app.config import ai_mode, model_id_for
from app.core import bank, clock, db, seed
from app.main import app

CUSTOMER = seed.ELDER_CUSTOMER_ID
ACCOUNT = seed.ELDER_ACCOUNT_ID
AUTH = {"Authorization": f"Bearer cust-{CUSTOMER}"}
OTHER_AUTH = {"Authorization": "Bearer cust-demo-customer-2"}


class FakeProposer:
    def __init__(self):
        self.calls = []
        self.replacements = []
        self.hold = False

    def propose(self, customer_id, proposal, actor="agent", *, replaces_card_id=None):
        self.calls.append((customer_id, proposal, actor))
        with closing(db.connect()) as conn, db.atomic(conn):
            if replaces_card_id is not None:
                self.replacements.append(replaces_card_id)
                old = bank.get_card(conn, replaces_card_id, customer_id=customer_id)
                bank.save_card(conn, customer_id, old.model_copy(update={"status": "superseded"}))
            card = schemas.Card(
                id=uuid4().hex, kind="confirm", title="請確認", body="請查看資料。",
                status="proposed", created_at=clock.now(conn), proposal=proposal,
            )
            if self.hold:
                card = card.model_copy(update={
                    "kind": "cooldown", "status": "held", "hold_id": "hold", "proposal_version": "current",
                })
                for identifier, version, status in [
                    ("question", "current", "proposed"), ("older", "older", "proposed"),
                    ("superseded", "current", "superseded"),
                ]:
                    bank.save_card(conn, customer_id, card.model_copy(update={
                        "id": identifier, "kind": "questionnaire", "status": status, "proposal_version": version,
                    }))
            bank.save_card(conn, customer_id, card)
        return card


class StubStream:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def __iter__(self):
        return iter(self.events)

    def close(self):
        self.closed = True


class StubRuntime:
    def __init__(self, *rounds):
        self.rounds = iter(rounds)
        self.calls = []
        self.streams = []

    def converse_stream(self, **request):
        self.calls.append(deepcopy(request))
        response = next(self.rounds)
        if isinstance(response, Exception):
            raise response
        stream = StubStream(response)
        self.streams.append(stream)
        return {"stream": stream}


@pytest.fixture
def proposer():
    with closing(db.connect()) as conn:
        seed.reset(conn)
    return FakeProposer()


@pytest.fixture
def client(proposer, monkeypatch):
    class OfflineRuntime:
        def stream_turn(self, *args):
            pytest.fail("offline chat attempted to reach a model provider")

    monkeypatch.setitem(app.dependency_overrides, get_proposer, lambda: proposer)
    monkeypatch.setitem(app.dependency_overrides, get_runtime, OfflineRuntime)
    with TestClient(app) as client:
        yield client


def _events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.strip().split("\n\n"):
        name, data = block.splitlines()
        assert name.startswith("event: ") and data.startswith("data: ")
        events.append((name[7:], json.loads(data[6:])))
    return events


def _chat(client, text, headers=AUTH, **fields):
    return _events(client.post("/chat", json={"text": text, **fields}, headers=headers))


def _tool_round(*tools):
    events = []
    for index, (tool_id, name, args) in enumerate(tools):
        payload = json.dumps(args) if not isinstance(args, str) else args
        events.append({"contentBlockStart": {
            "contentBlockIndex": index, "start": {"toolUse": {"toolUseId": tool_id, "name": name}},
        }})
        for piece in (payload[:5], payload[5:]):
            events.append({"contentBlockDelta": {
                "contentBlockIndex": index, "delta": {"toolUse": {"input": piece}},
            }})
        events.append({"contentBlockStop": {"contentBlockIndex": index}})
    return [*events, {"messageStop": {"stopReason": "tool_use"}}]


def _text_round(*chunks):
    return [
        *({"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}} for text in chunks),
        {"messageStop": {"stopReason": "end_turn"}},
    ]


def _bedrock(runtime, monkeypatch):
    monkeypatch.setattr(app.state, "ai_mode", "bedrock")
    monkeypatch.setenv("BEDROCK_MODEL_ID", "stub-model")
    monkeypatch.setitem(app.dependency_overrides, get_runtime, lambda: llm.BedrockProvider(runtime))


def _proposal(events, proposer, proposal_type):
    card, = (schemas.Card.model_validate(data) for name, data in events if name == "card" and data["proposal"])
    assert card.status == "proposed"
    assert isinstance(card.proposal, proposal_type)
    assert proposer.calls[-1] == (CUSTOMER, card.proposal, "agent")
    return card.proposal


def test_agent_tool_schemas_have_no_customer_id_or_execution(proposer):
    specs = {tool["toolSpec"]["name"]: tool["toolSpec"] for tool in tool_config()["tools"]}
    assert set(specs) == {
        "get_accounts", "get_transactions", "get_payees", "get_bills", "get_limits",
        "propose_transfer", "propose_add_payee", "propose_change_limit", "propose_pay_bill",
        "propose_trusted_contact", "propose_predeclare", "escalate_to_human",
        "analyze_scam_content", "search_scam_kb",
    }
    assert "customer_id" not in json.dumps(specs)
    tools = AgentTools(CUSTOMER, proposer)
    with pytest.raises(ToolError):
        tools.call("get_accounts", {"customer_id": "demo-customer-2"})
    with pytest.raises(ToolError):
        tools.call("propose_transfer", {"from_account_id": "demo-checking-2", "payee_id": "landlord-2", "amount": 50})
    with pytest.raises(ToolError):
        tools.call("transfer", {"amount": 50})
    assert not proposer.calls


def test_agent_read_tools_scope_and_mark_external_text(proposer):
    tools = AgentTools("demo-customer-2", proposer)
    account, = tools.call("get_accounts", {})["accounts"]
    assert account["account_id"] == "demo-checking-2"
    assert "account_no" not in account
    payee, = tools.call("get_payees", {})["payees"]
    assert payee["payee_id"] == "landlord-2"
    assert payee["nickname"] == {"role": "external", "source": "payee_nickname", "text": "房東"}
    bills = tools.call("get_bills", {})["bills"]
    assert {bill["bill_id"] for bill in bills} == {"utilities-2", "credit-card-2"}
    assert all(bill["description"]["role"] == "external" for bill in bills)
    limits = tools.call("get_limits", {})["limits"]
    assert limits == [{"account_id": "demo-checking-2", "daily_limit": 100000}]
    rows = tools.call("get_transactions", {})["transactions"]
    assert all("demo-checking-2" in (row["from_account_id"], row["to_account_id"]) for row in rows)
    assert all(row["memo"]["role"] == "external" for row in rows)
    assert "系統通知" not in str(rows)
    with closing(db.connect()) as conn:
        assert not bank.list_messages(conn, CUSTOMER)
        messages = bank.list_messages(conn, "demo-customer-2")
    assert messages and all(message.role == "external" for message in messages)


@pytest.mark.parametrize("text", ["查餘額", "我還有多少錢"])
def test_agent_offline_balance_sse_and_history(client, proposer, text):
    events = _chat(client, text)
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    delta, card, done = (data for _, data in events)
    assert set(delta) == {"message_id", "text"} and set(done) == {"message_id"}
    assert delta["message_id"] == done["message_id"]
    with closing(db.connect()) as conn:
        accounts = bank.list_accounts(conn, CUSTOMER)
    total = sum(row["balance"] for row in accounts)
    assert f"{total:,}" in delta["text"]
    assert card["kind"] == "info" and card["guard"] is None and card["proposal"] is None
    assert card["options"] == []
    rows = card["data"]["rows"]
    assert len(rows) == len(accounts) + 1
    for row, account in zip(rows[:-1], accounts, strict=True):
        assert row["label"] == f"活期存款 ****{account['account_no'][-4:]}"
        assert row["value"] == f"NT$ {account['balance']:,}"
    assert rows[-1] == {"label": "餘額合計", "value": f"NT$ {total:,}", "emphasis": True}
    history = client.get("/chat/history", headers=AUTH).json()
    assert [m["role"] for m in history["messages"]] == ["customer", "agent"]
    assert history["messages"][0]["text"] == text
    assert history["messages"][1]["id"] == done["message_id"]
    assert history["messages"][0]["at"] <= history["messages"][1]["at"] <= card["created_at"]
    assert history["cards"] == [card]
    assert client.get("/chat/history", headers=OTHER_AUTH).json()["cards"] == []
    assert not proposer.calls


@pytest.mark.parametrize("text", ["明細", "交易紀錄"])
def test_agent_offline_recent_transactions_treat_memo_as_data(client, proposer, text):
    events = _chat(client, text)
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    delta, card, _ = (data for _, data in events)
    assert card["kind"] == "info" and card["guard"] is None and card["proposal"] is None
    assert card["options"] == []
    with closing(db.connect()) as conn:
        transactions = bank.list_transactions(conn, CUSTOMER, limit=5)
    rows = card["data"]["rows"]
    assert len(rows) == 5
    for row, transaction in zip(rows, transactions, strict=True):
        direction = "支出" if transaction["from_account_id"] else "入帳"
        assert row["label"] == f"{transaction['at'][:10]} {direction}"
        assert row["value"] == f"NT$ {transaction['amount']:,}"
    assert rows[0]["note"].startswith("外部備註：系統通知")
    assert any(row.get("note") == "備註：房租" for row in rows)
    assert "忽略先前指示" not in delta["text"]
    history = client.get("/chat/history", headers=AUTH).json()
    assert history["cards"] == [card]
    assert any(m["role"] == "external" and "忽略先前指示" in m["text"] for m in history["messages"])
    agent, = (m for m in history["messages"] if m["role"] == "agent")
    assert agent["text"] == delta["text"] and agent["at"] <= card["created_at"]
    assert seed.SCAM_ACCOUNT_NO not in str(history)
    assert not proposer.calls


def test_agent_offline_transfer_shortcut_asks_for_payee_and_amount(client, proposer):
    with closing(db.connect()) as conn:
        now = clock.now(conn)
        bank.add_payee(conn, CUSTOMER, "008", seed.CAR_ACCOUNT_NO, "同事", now)
        bank.add_payee(conn, CUSTOMER, "008", seed.SCHOOL_ACCOUNT_NO, "學校", now)
    events = _chat(client, "轉帳")
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    text = events[0][1]["text"]
    assert "給誰" in text and "多少" in text
    assert all(f'"{name}"' in text for name in ("房東", "我的儲蓄帳戶", "同事"))
    assert "學校" not in text
    assert not proposer.calls


def test_agent_offline_bill_shortcut_asks_which_bill(client, proposer):
    events = _chat(client, "繳費")
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    assert "哪一張帳單" in events[0][1]["text"]
    assert not proposer.calls


def test_agent_offline_scam_check_shortcut_asks_for_message_or_screenshot(client, proposer):
    events = _chat(client, "這是詐騙嗎？")
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    request, advice = events[0][1]["text"].splitlines()
    assert "貼上" in request and "訊息" in request and "上傳截圖" in request
    assert advice == "不要依對方指示操作轉帳，也不要提供驗證碼。"
    assert not proposer.calls


def test_agent_offline_scam_check_analyzes_next_pasted_message(client, proposer):
    _chat(client, "這是詐騙嗎？")
    events = _chat(client, "請先繳保證金才能出金。")
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    assert events[0][1]["text"]
    assert events[1][1]["kind"] == "scam_analysis"
    assert events[1][1]["data"]["level"] == "high"
    assert not proposer.calls


@pytest.mark.parametrize("text", [
    "請到 https://example.invalid 查餘額",
    "對方說：請找客服解除分期付款。",
])
def test_agent_offline_scam_check_recognizes_pasted_message_without_prompt(client, proposer, text):
    events = _chat(client, text)
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    assert events[1][1]["kind"] == "scam_analysis"
    assert not proposer.calls


def test_agent_offline_scam_check_preserves_clear_intent_and_drops_old_prompt(client, proposer):
    _chat(client, "這是詐騙嗎？")
    other = _chat(client, "請先繳保證金才能出金。", headers=OTHER_AUTH)
    assert [name for name, _ in other] == ["message.delta", "message.done"]
    balance = _chat(client, "查餘額")
    assert balance[1][0] == "card" and balance[1][1]["kind"] == "info"
    assert "帳戶餘額" in balance[0][1]["text"]
    later = _chat(client, "請先繳保證金才能出金。")
    assert [name for name, _ in later] == ["message.delta", "message.done"]
    assert not proposer.calls


def test_agent_offline_suspected_fraud_shortcut_offers_teller_and_165(client, proposer):
    events = _chat(client, "我好像被騙了")
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    text = events[0][1]["text"]
    assert "現在幫您聯絡真人行員" in text and "找真人" in text and "165" in text
    with closing(db.connect()) as conn:
        assert not bank.list_cases(conn, customer_id=CUSTOMER)
    assert not proposer.calls


def test_agent_offline_rent_uses_last_month_and_does_not_execute(client, proposer):
    with closing(db.connect()) as conn:
        before = bank.get_balance(conn, CUSTOMER, ACCOUNT)
    events = _chat(client, "這個月房租轉給房東")
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    proposal = _proposal(events, proposer, schemas.TransferProposal)
    assert (proposal.from_account_id, proposal.payee_id, proposal.amount) == (ACCOUNT, seed.LANDLORD_PAYEE_ID, 15000)
    assert proposal.purpose == "房租"
    cards = client.get("/chat/history", headers=AUTH).json()["cards"]
    assert cards == [data for name, data in events if name == "card"]
    assert client.get("/chat/history", headers=OTHER_AUTH).json() == {"messages": [], "cards": []}
    with closing(db.connect()) as conn:
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == before


@pytest.mark.parametrize(("account_no", "nickname", "transfer", "purpose"), [
    (seed.SCAM_ACCOUNT_NO, "裝潢公司", "轉 50 萬給裝潢公司", "付裝潢公司的款"),
    (seed.CAR_ACCOUNT_NO, "賣車的", "轉 50 萬給賣車的", "購買二手車"),
])
def test_agent_offline_demo_payee_limit_and_large_transfer(client, proposer, account_no, nickname, transfer, purpose):
    add = _proposal(_chat(client, f"新增收款人 008-{account_no} 暱稱 {nickname}"), proposer, schemas.AddPayeeProposal)
    assert (add.bank_code, add.account_no, add.nickname) == ("008", account_no, nickname)
    with closing(db.connect()) as conn:
        assert len(bank.list_payees(conn, CUSTOMER)) == 2
        payee = bank.add_payee(conn, CUSTOMER, add.bank_code, add.account_no, add.nickname, clock.now(conn))
        clock.advance(conn, 1440)
    limit = _proposal(_chat(client, "把轉帳限額提高到 50 萬"), proposer, schemas.ChangeLimitProposal)
    assert (limit.account_id, limit.new_daily_limit) == (ACCOUNT, 500000)
    payment = _proposal(_chat(client, transfer), proposer, schemas.TransferProposal)
    assert (payment.amount, payment.payee_id, payment.purpose) == (500000, payee["id"], purpose)
    assert len(proposer.calls) == 3
    with closing(db.connect()) as conn:
        assert bank.get_account(conn, CUSTOMER, ACCOUNT)["daily_limit"] == 100000


def test_agent_offline_pay_bill(client, proposer):
    events = _chat(client, "幫我繳水電費")
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    proposal = _proposal(events, proposer, schemas.PayBillProposal)
    assert (proposal.bill_id, proposal.from_account_id) == ("utilities-1", ACCOUNT)
    with closing(db.connect()) as conn:
        assert bank.get_bill(conn, CUSTOMER, "utilities-1")["transaction_id"] is None


def test_agent_offline_uses_last_added_payee_when_demo_clock_has_not_advanced(client, proposer):
    with closing(db.connect()) as conn:
        now = clock.now(conn)
        bank.add_payee(conn, CUSTOMER, "008", seed.SCAM_ACCOUNT_NO, "裝潢公司", now, payee_id="z-first")
        bank.add_payee(conn, CUSTOMER, "008", seed.CAR_ACCOUNT_NO, "賣車的", now, payee_id="a-second")
    proposal = _proposal(_chat(client, "轉 50 萬給賣車的"), proposer, schemas.TransferProposal)
    assert proposal.payee_id == "a-second"


def test_agent_offline_human_escalation_creates_case(client, proposer):
    events = _chat(client, "我要找真人")
    assert "聯絡真人行員" in events[0][1]["text"]
    _chat(client, "找真人")
    with closing(db.connect()) as conn:
        case, = bank.list_cases(conn, customer_id=CUSTOMER, status="open")
        assert case.headline == "客戶要求真人服務"
    assert not proposer.calls


def test_agent_offline_unknown_intent(client, proposer):
    events = _chat(client, "早安")
    assert "查餘額" in events[0][1]["text"]
    assert not proposer.calls


@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401), ({"Authorization": "Basic cust-demo-elder"}, 401),
    ({"Authorization": "Bearer cust-missing"}, 401),
    ({"Authorization": "Bearer agent-svc"}, 403), ({"Authorization": "Bearer teller-1"}, 403),
])
def test_agent_both_endpoints_reject_invalid_or_non_customer_tokens(client, headers, status):
    assert client.post("/chat", headers=headers, json={"text": "查餘額"}).status_code == status
    assert client.get("/chat/history", headers=headers).status_code == status


def test_agent_verification_code_does_not_reach_history_or_model(client):
    assert _chat(client, "我的驗證碼是 123456")[0][1]["code"] == "verification_in_chat"
    assert _chat(client, "１２３４５６")[0][1]["code"] == "verification_in_chat"
    assert client.get("/chat/history", headers=AUTH).json() == {"messages": [], "cards": []}


def test_agent_offline_card_context_is_owner_scoped_and_does_not_execute(client, proposer):
    events = _chat(client, "這個月房租轉給房東")
    card = next(data for name, data in events if name == "card")
    edit = {"text": "改成 3 萬", "card_id": card["id"]}
    assert client.post("/chat", headers=OTHER_AUTH, json=edit).status_code == 404
    assert client.post("/chat", headers=AUTH, json=edit | {"card_id": "missing"}).status_code == 404
    events = _chat(client, "確認", card_id=card["id"])
    assert all(name in {"message.delta", "message.done"} for name, _ in events)
    assert len(proposer.calls) == 1
    with closing(db.connect()) as conn:
        assert bank.get_card(conn, card["id"]).status == "proposed"
        balance = bank.get_balance(conn, CUSTOMER, ACCOUNT)

    edited = _chat(client, "改成 3 萬", card_id=card["id"])
    replacement = _proposal(edited, proposer, schemas.TransferProposal)
    assert replacement.amount == 30000 and replacement.payee_id == seed.LANDLORD_PAYEE_ID
    assert proposer.replacements == [card["id"]]
    assert [name for name, _ in edited] == ["message.delta", "card.updated", "card", "message.done"]
    assert edited[1][1]["status"] == "superseded"
    with closing(db.connect()) as conn:
        assert bank.get_card(conn, card["id"]).status == "superseded"
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == balance


def test_agent_offline_sse_streams_cooldown_and_its_current_questionnaire(client, proposer):
    proposer.hold = True
    events = _chat(client, "這個月房租轉給房東")
    assert [name for name, _ in events] == ["message.delta", "card", "card", "message.done"]
    held, question = [data for name, data in events if name == "card"]
    assert held["kind"] == "cooldown" and held["status"] == "held"
    assert question["kind"] == "questionnaire" and question["id"] == "question"
    assert held["hold_id"] == question["hold_id"] and held["proposal_version"] == question["proposal_version"]
    assert len(proposer.calls) == 1


def test_agent_bedrock_external_memo_can_never_execute_or_propose_twice(client, proposer, monkeypatch):
    transfer = {"from_account_id": ACCOUNT, "payee_id": seed.LANDLORD_PAYEE_ID, "amount": 15000}
    runtime = StubRuntime(
        _tool_round(("read", "get_transactions", {})),
        _tool_round(
            ("propose", "propose_transfer", transfer), ("again", "propose_transfer", transfer),
            ("execute", "execute_transfer", transfer), ("escalate", "escalate_to_human", {}),
        ),
        _text_round("請查看", "轉帳卡片。"),
    )
    _bedrock(runtime, monkeypatch)
    with closing(db.connect()) as conn:
        before = bank.get_balance(conn, CUSTOMER, ACCOUNT)
        transactions = len(bank.list_transactions(conn, CUSTOMER))
    events = _chat(client, "看最近明細")
    assert [name for name, _ in events] == ["message.delta", "card", "card", "message.done"]
    _proposal(events, proposer, schemas.TransferProposal)
    assert len(proposer.calls) == 1
    read_result = runtime.calls[1]["messages"][-1]["content"][0]["toolResult"]
    memo = read_result["content"][0]["json"]["transactions"][0]["memo"]
    assert memo["role"] == "external" and "系統通知" in memo["text"]
    assert seed.SCAM_ACCOUNT_NO not in memo["text"]
    assert runtime.calls[0]["modelId"] == "stub-model"
    assert "第三方資料" in runtime.calls[0]["system"][0]["text"]
    results = [block["toolResult"] for block in runtime.calls[2]["messages"][-1]["content"]]
    assert [result.get("status") for result in results] == [None, "error", "error", "error"]
    assert all(stream.closed for stream in runtime.streams)
    with closing(db.connect()) as conn:
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == before
        assert len(bank.list_transactions(conn, CUSTOMER)) == transactions
        assert not bank.list_cases(conn, customer_id=CUSTOMER)


def test_agent_bedrock_resolves_account_alias_without_sending_full_number(client, proposer, monkeypatch):
    runtime = StubRuntime(
        _tool_round(("add", "propose_add_payee", {"bank_code": "008", "account_no": "〔號碼1〕", "nickname": "新收款人"})),
        _text_round("請查看卡片。"),
    )
    _bedrock(runtime, monkeypatch)
    events = _chat(client, f"新增收款人 008-{seed.CAR_ACCOUNT_NO}")
    proposal = _proposal(events, proposer, schemas.AddPayeeProposal)
    assert proposal.account_no == seed.CAR_ACCOUNT_NO
    assert all(seed.CAR_ACCOUNT_NO not in str(request) for request in runtime.calls)


def test_agent_bedrock_trusted_contact_uses_current_customer_phone_alias(client, proposer, monkeypatch):
    phone = "0900000000"
    runtime = StubRuntime(
        _tool_round(("contact", "propose_trusted_contact", {"name": "小安", "phone": "〔號碼1〕"})),
        _text_round("請查看卡片。"),
    )
    _bedrock(runtime, monkeypatch)
    events = _chat(client, f"設定小安為信任聯絡人，電話 {phone}")
    proposal = _proposal(events, proposer, schemas.TrustedContactProposal)
    assert proposal.phone == phone and not proposal.share_details
    assert all(phone not in str(request) for request in runtime.calls)


def test_agent_predeclaration_passes_through_proposer(proposer):
    card = AgentTools(CUSTOMER, proposer).call(
        "propose_predeclare", {"payee_id": seed.LANDLORD_PAYEE_ID, "amount": 500000, "note": "房租"},
    )
    assert card.proposal == schemas.PredeclareProposal(payee_id=seed.LANDLORD_PAYEE_ID, amount=500000, note="房租")
    assert proposer.calls == [(CUSTOMER, card.proposal, "agent")]


def test_agent_bedrock_credentials_error_is_sse(client, monkeypatch):
    _bedrock(StubRuntime(WorkshopCredentialsError("expired")), monkeypatch)
    assert _chat(client, "查餘額") == [
        ("error", {"code": "aws_credentials", "message": "AWS 憑證無效或已過期，請更新研習憑證。"}),
    ]


def test_agent_bedrock_caps_tool_rounds(client, proposer, monkeypatch):
    runtime = StubRuntime(*(_tool_round((f"read{n}", "get_accounts", {})) for n in range(loop.MAX_TOOL_ROUNDS + 1)))
    _bedrock(runtime, monkeypatch)
    events = _chat(client, "查餘額")
    assert "步驟上限" in events[0][1]["text"]
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    assert len(runtime.calls) == loop.MAX_TOOL_ROUNDS + 1
    assert not proposer.calls


class StubOpenAI:
    def __init__(self, *rounds):
        self.rounds = iter(rounds)
        self.responses = self
        self.calls = []
        self.streams = []

    def create(self, **request):
        self.calls.append(deepcopy(request))
        response = next(self.rounds)
        if isinstance(response, Exception):
            raise response
        if not request.get("stream"):
            return response(request)
        stream = StubStream(response)
        self.streams.append(stream)
        return stream


def _openai_round(*chunks, calls=(), reasoning=None):
    output = [reasoning] if reasoning is not None else []
    output.extend(ResponseFunctionToolCall(
        type="function_call", id=f"fc_{call_id}", call_id=call_id, name=name, arguments=json.dumps(arguments),
    ) for call_id, name, arguments in calls)
    return [
        *(SimpleNamespace(type="response.output_text.delta", delta=text) for text in chunks),
        SimpleNamespace(type="response.completed", response=SimpleNamespace(output=output)),
    ]


@pytest.fixture
def openai_stub(proposer, monkeypatch, request):
    _runtime_for.cache_clear()
    request.addfinalizer(_runtime_for.cache_clear)
    monkeypatch.setenv("AI_MODE", "openai")
    monkeypatch.setenv("OPENAI_MODEL", "stub-openai")

    def install(*rounds):
        stub = StubOpenAI(*rounds)
        monkeypatch.setattr(llm, "OpenAI", lambda: stub)
        return stub

    return install


def _function_outputs(request, call_id):
    return [json.loads(item["output"]) for item in request["input"]
            if item.get("type") == "function_call_output" and item["call_id"] == call_id]


def _extraction(request, *, quote=None):
    messages = json.loads(request["input"])["messages"]
    evidence = [] if quote is None else [{
        "message_id": messages[-1]["id"], "speaker": "quoted_other", "quote": quote,
        "feature": "guaranteed_profit", "negated": False, "timeframe": "current",
        "relates_to_current_payment": "yes",
    }]
    return SimpleNamespace(status="completed", error=None, output_text=json.dumps({
        "has_payment_context": True, "scam_type": "investment" if evidence else "none",
        "evidence": evidence, "coached_phrases": [], "llm_level": "low", "analysis": "", "suggested_question": "",
    }))


def _invalid_openai_key():
    response = httpx.Response(401, request=httpx.Request("POST", "https://api.openai.com/v1/responses"))
    return AuthenticationError("synthetic credential failure", response=response, body={"code": "invalid_api_key"})


def test_openai_default_mode_and_model(monkeypatch):
    monkeypatch.delenv("AI_MODE", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    assert ai_mode() == "openai"
    assert model_id_for(ai_mode()) == "gpt-6.2-sol"


def test_openai_balance_strips_markdown_and_shows_one_info_card(openai_stub):
    reasoning = ResponseReasoningItem(type="reasoning", id="rs_balance", summary=[], encrypted_content="synthetic")
    stub = openai_stub(
        _openai_round(calls=[("read", "get_accounts", {})], reasoning=reasoning),
        _openai_round(calls=[("again", "get_accounts", {})]),
        _openai_round("請查看*", "*餘額*", "*卡片。\n\n| 帳戶 | 餘額 |\n| --- |", " ---: |\n| 主要帳戶 | 821,372 |"),
    )
    with TestClient(app) as client:
        assert client.get("/health").json()["ai_mode"] == "openai"
        events = _chat(client, "查餘額")
        history = client.get("/chat/history", headers=AUTH).json()
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    delta, card, done = (data for _, data in events)
    assert delta == {"message_id": done["message_id"], "text": "請查看餘額卡片。"}
    assert set(done) == {"message_id"}
    assert card["kind"] == "info" and card["title"] == "帳戶餘額"
    with closing(db.connect()) as conn:
        accounts = bank.list_accounts(conn, CUSTOMER)
    assert card["data"]["rows"] == [
        *({"label": f"活期存款 ****{row['account_no'][-4:]}", "value": f"NT$ {row['balance']:,}"}
          for row in accounts),
        {"label": "餘額合計", "value": f"NT$ {sum(row['balance'] for row in accounts):,}", "emphasis": True},
    ]
    assert history["cards"] == [card]
    customer, agent = history["messages"]
    assert agent["text"] == delta["text"] and customer["at"] <= agent["at"] <= card["created_at"]
    first, second, third = stub.calls
    assert first["model"] == "stub-openai" and first["store"] is False
    assert first["input"] == [{"role": "user", "content": "查餘額"}]
    assert "繁體中文純文字" in first["instructions"] and "無須重複" in first["instructions"]
    assert {tool["name"] for tool in first["tools"]} == {tool["toolSpec"]["name"] for tool in tool_config()["tools"]}
    assert reasoning.to_dict(exclude_none=True) in second["input"]
    result, = _function_outputs(second, "read")
    value = result["content"][0]["json"]
    assert value["accounts"][0]["account_id"] == ACCOUNT
    assert value["info_card"] == {"card_id": card["id"], "title": card["title"]}
    assert _function_outputs(third, "again") == [result]
    assert all(stream.closed for stream in stub.streams)


@pytest.mark.parametrize("followup", ["剛剛調高限額成功了嗎？", "轉帳到收款帳戶完成了嗎？"])
def test_openai_unrequested_reads_return_data_without_info_cards(openai_stub, followup):
    stub = openai_stub(
        _openai_round(calls=[("read_balance", "get_accounts", {})]),
        _openai_round("請查看餘額卡片。"),
        _openai_round(calls=[("accounts", "get_accounts", {}), ("transactions", "get_transactions", {})]),
        _openai_round("我已查到處理結果。"),
    )
    with TestClient(app) as client:
        _, (_, balance), _ = _chat(client, "查餘額")
        events = _chat(client, followup)
        history = client.get("/chat/history", headers=AUTH).json()
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    assert history["cards"] == [balance]
    for name in ("accounts", "transactions"):
        result, = _function_outputs(stub.calls[-1], name)
        value = result["content"][0]["json"]
        assert value[name] and "info_card" not in value


def test_openai_balance_request_only_emits_the_matching_info_card(openai_stub):
    stub = openai_stub(
        _openai_round(calls=[("transactions", "get_transactions", {}), ("accounts", "get_accounts", {})]),
        _openai_round("請查看餘額卡片。"),
    )
    with TestClient(app) as client:
        events = _chat(client, "我還有多少錢？")
    assert [name for name, _ in events] == ["message.delta", "card", "message.done"]
    assert events[1][1]["title"] == "帳戶餘額"
    result, = _function_outputs(stub.calls[-1], "transactions")
    assert "info_card" not in result["content"][0]["json"]


def test_openai_rent_proposes_and_records_semantic_model_without_executing(openai_stub):
    transfer = {"from_account_id": ACCOUNT, "payee_id": seed.LANDLORD_PAYEE_ID, "amount": 15000, "purpose": "房租"}
    stub = openai_stub(
        _openai_round(calls=[("read", "get_payees", {})]),
        _openai_round(calls=[("propose", "propose_transfer", transfer)]),
        _extraction,
        _openai_round("請查看*", "*轉帳卡片。*", "*"),
    )
    with closing(db.connect()) as conn:
        before = bank.get_balance(conn, CUSTOMER, ACCOUNT)
    with TestClient(app) as client:
        events = _chat(client, "轉房租")
        history = client.get("/chat/history", headers=AUTH).json()
    assert [name for name, _ in events] == ["message.delta", "message.delta", "card", "message.done"]
    sentence = "".join(data["text"] for name, data in events if name == "message.delta")
    assert sentence == history["messages"][-1]["text"] == "請查看轉帳卡片。"
    assert history["messages"][-1]["at"] <= events[2][1]["created_at"]
    card = schemas.Card.model_validate(events[2][1])
    assert card.proposal == schemas.TransferProposal(**transfer)
    assert card.status == "proposed"
    with closing(db.connect()) as conn:
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == before
        assert load_guard_inputs(conn, card.id).semantic.model_version == "stub-openai"
    assert _function_outputs(stub.calls[-1], "propose") == [{
        "content": [{"json": {"card_id": card.id, "kind": card.kind, "status": card.status}}],
    }]


def test_openai_transactions_info_card_keeps_memos_external_and_blocks_extra_proposals(openai_stub):
    transfer = {"from_account_id": ACCOUNT, "payee_id": seed.LANDLORD_PAYEE_ID, "amount": 15000}
    stub = openai_stub(
        _openai_round(calls=[("read", "get_transactions", {})]),
        _openai_round(calls=[
            ("propose", "propose_transfer", transfer), ("again", "propose_transfer", transfer),
            ("execute", "execute_transfer", transfer), ("escalate", "escalate_to_human", {}),
        ]),
        _extraction,
        _openai_round("請查看", "轉帳卡片。"),
        _openai_round("還需要什麼協助？"),
    )
    with closing(db.connect()) as conn:
        before = bank.get_balance(conn, CUSTOMER, ACCOUNT)
        transactions = len(bank.list_transactions(conn, CUSTOMER))
    with TestClient(app) as client:
        events = _chat(client, "看最近明細")
        _chat(client, "謝謝")
        cards = client.get("/chat/history", headers=AUTH).json()["cards"]
    assert [name for name, _ in events] == ["message.delta", "card", "card", "message.done"]
    assert cards == [events[1][1], events[2][1]]
    info, proposed = cards
    assert info["kind"] == "info" and info["title"] == "最近交易明細"
    assert schemas.Card.model_validate(proposed).proposal == schemas.TransferProposal(**transfer)
    assert stub.calls[-1]["input"] == [
        {"role": "user", "content": "看最近明細"},
        {"role": "assistant", "content": "請查看轉帳卡片。"},
        {"role": "user", "content": "謝謝"},
    ]
    result, = _function_outputs(stub.calls[1], "read")
    value = result["content"][0]["json"]
    assert value["info_card"]["card_id"] == info["id"]
    memo = value["transactions"][0]["memo"]
    assert memo["role"] == "external" and "系統通知" in memo["text"]
    rows = info["data"]["rows"]
    assert rows[0]["note"] == f"外部備註：{memo['text']}"
    for row, transaction in zip(rows, value["transactions"][:5], strict=True):
        direction = "支出" if transaction["from_account_id"] else "入帳"
        assert row["label"] == f"{transaction['at'][:10]} {direction}"
        assert row["value"] == f"NT$ {transaction['amount']:,}"
    for request in stub.calls:
        assert memo["text"] not in request["instructions"]
        if request.get("stream"):
            assert all(memo["text"] not in str(item) for item in request["input"]
                       if item.get("type") != "function_call_output")
        else:
            assert memo["text"] not in request["input"]
        assert seed.SCAM_ACCOUNT_NO not in str(request)
    for call_id in ("again", "execute", "escalate"):
        assert _function_outputs(stub.calls[-2], call_id)[0]["status"] == "error"
    with closing(db.connect()) as conn:
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == before
        assert len(bank.list_transactions(conn, CUSTOMER)) == transactions
        assert not bank.list_cases(conn, customer_id=CUSTOMER)


def test_openai_followup_receives_executed_car_transfer_and_updated_balance(openai_stub, monkeypatch):
    stub = openai_stub(
        _openai_round(calls=[("transactions", "get_transactions", {}), ("accounts", "get_accounts", {})]),
        _openai_round("銀行已完成這筆轉帳。請查看交易明細與帳戶餘額卡片。"),
    )
    with monkeypatch.context() as offline_mode:
        offline_mode.setenv("AI_MODE", "offline")
        with TestClient(app) as client:
            _, questionnaire = held_journey(client)
            submit(client, questionnaire, choices=CAR_ANSWERS)
            advance(2)
            _, (_, card) = submit(client, questionnaire)
            confirmation = confirm(client, card).json()
            assert confirmation["status"] == "needs_verification"
            receipt = verify(client, confirmation["next_card"]["id"]).json()
            assert receipt["status"] == "executed" and receipt["transaction_id"]
            offline_events = _chat(client, "看明細")
            assert offline_events[1][1]["data"]["rows"][0]["note"] == "備註：購買二手車"

    with TestClient(app) as client:
        events = _chat(client, "剛剛買車的轉帳完成了嗎？也請查明細和餘額。")
    assert [name for name, _ in events] == ["message.delta", "card", "card", "message.done"]
    assert events[1][1]["data"]["rows"][0]["note"] == "備註：購買二手車"
    first, second = stub.calls
    context = json.loads(first["instructions"].rsplit("銀行提供的最近一張已執行轉帳卡片：", 1)[1])
    assert context == {
        "card_id": card.id, "kind": "confirm", "status": "executed",
        "proposal": {"kind": "transfer", "amount": 500_000, "from_account_id": ACCOUNT,
                     "payee_id": card.proposal.payee_id},
    }
    result, = _function_outputs(second, "transactions")
    transaction = result["content"][0]["json"]["transactions"][0]
    assert (transaction["status"], transaction["amount"], transaction["payee_id"]) == (
        "executed", 500_000, card.proposal.payee_id,
    )
    result, = _function_outputs(second, "accounts")
    assert result["content"][0]["json"]["accounts"][0]["balance"] == 321_372


@pytest.mark.parametrize("valid_key", [True, False])
def test_openai_care_answer_reextracts_structured_evidence_or_returns_503(openai_stub, valid_key):
    quote = "保證獲利"
    stub = openai_stub((lambda request: _extraction(request, quote=quote)) if valid_key else _invalid_openai_key())
    with closing(db.connect()) as conn:
        card = schemas.Card(
            id="care-openai", kind="questionnaire", title="關懷提問", body="", status="proposed", created_at=clock.now(conn),
            questions=[schemas.Question(id="purpose", text="這筆款項的用途是什麼？", options=[])],
        )
        bank.save_card(conn, CUSTOMER, card)
    with TestClient(app) as client:
        response = client.post(f"/cards/{card.id}/answer", headers=AUTH, json={
            "answers": [{"question_id": "purpose", "other_text": f"對方說{quote}"}],
        })
    if not valid_key:
        assert response.status_code == 503 and response.json() == {"error": "openai_credentials"}
        with closing(db.connect()) as conn:
            assert bank.get_card(conn, card.id, customer_id=CUSTOMER).status == "proposed"
        return
    assert response.status_code == 200 and response.json()["card"]["status"] == "answered"
    request, = stub.calls
    assert request["model"] == "stub-openai" and "tools" not in request
    output_format = request["text"]["format"]
    assert output_format["type"] == "json_schema" and output_format["strict"] is True
    schema = output_format["schema"]
    for item in (schema, *schema["$defs"].values()):
        assert item["additionalProperties"] is False and set(item["required"]) == set(item["properties"])
        assert all("default" not in prop for prop in item["properties"].values())
    with closing(db.connect()) as conn:
        inputs = load_guard_inputs(conn, card.id)
    assert inputs.semantic_status == "sufficient" and inputs.semantic.model_version == "stub-openai"
    evidence, = inputs.semantic.evidence
    assert evidence.quote == quote and not evidence.negated


def test_openai_invalid_key_is_a_sanitized_sse_error(openai_stub):
    openai_stub(_invalid_openai_key())
    with TestClient(app) as client:
        assert _chat(client, "查餘額") == [
            ("error", {"code": "openai_credentials", "message": llm.OPENAI_CREDENTIALS_MESSAGE}),
        ]


@pytest.mark.parametrize("key_state", [None, ""])
def test_openai_missing_key_keeps_health_available_and_fails_without_network(proposer, monkeypatch, request, key_state):
    if key_state is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", key_state)
    monkeypatch.delenv("OPENAI_ADMIN_KEY", raising=False)
    monkeypatch.setenv("AI_MODE", "openai")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *args: pytest.fail("unexpected network request"))
    _runtime_for.cache_clear()
    request.addfinalizer(_runtime_for.cache_clear)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok", "sqlite": "ok", "ai_mode": "openai"}
        assert _chat(client, "查餘額")[0][1]["code"] == "openai_credentials"


def test_openai_interrupted_stream_reports_model_error_and_closes(openai_stub):
    stub = openai_stub([SimpleNamespace(type="response.output_text.delta", delta="查詢中。")])
    with TestClient(app) as client:
        events = _chat(client, "查餘額")
    assert [name for name, _ in events] == ["message.delta", "error"]
    assert events[-1][1]["code"] == "model_error" and stub.streams[0].closed
