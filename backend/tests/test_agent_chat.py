import json
from contextlib import closing
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import schemas
from app.agent import loop
from app.agent.router import get_proposer, get_runtime
from app.agent.tools import AgentTools, ToolError, tool_config
from app.aws import WorkshopCredentialsError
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
        def converse_stream(self, **kwargs):
            pytest.fail("offline chat attempted to reach Bedrock")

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
    monkeypatch.setitem(app.dependency_overrides, get_runtime, lambda: runtime)


def _proposal(events, proposer, proposal_type):
    card, = (schemas.Card.model_validate(data) for name, data in events if name == "card")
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
    assert [name for name, _ in events] == ["message.delta", "message.done"]
    delta, done = (data for _, data in events)
    assert set(delta) == {"message_id", "text"} and set(done) == {"message_id"}
    assert delta["message_id"] == done["message_id"]
    with closing(db.connect()) as conn:
        total = sum(row["balance"] for row in bank.list_accounts(conn, CUSTOMER))
    assert f"{total:,}" in delta["text"]
    history = client.get("/chat/history", headers=AUTH).json()
    assert [m["role"] for m in history["messages"]] == ["customer", "agent"]
    assert history["messages"][0]["text"] == text
    assert history["messages"][1]["id"] == done["message_id"]
    assert history["cards"] == []
    assert not proposer.calls


def test_agent_offline_recent_transactions_treat_memo_as_data(client, proposer):
    events = _chat(client, "看最近交易明細")
    assert all(name in {"message.delta", "message.done"} for name, _ in events)
    assert any("外部備註「系統通知" in data.get("text", "") for _, data in events)
    history = client.get("/chat/history", headers=AUTH).json()
    assert any(m["role"] == "external" and "忽略先前指示" in m["text"] for m in history["messages"])
    assert seed.SCAM_ACCOUNT_NO not in str(history)
    assert not proposer.calls


def test_agent_offline_rent_uses_last_month_and_does_not_execute(client, proposer):
    with closing(db.connect()) as conn:
        before = bank.get_balance(conn, CUSTOMER, ACCOUNT)
    events = _chat(client, "這個月房租轉給房東")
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
    proposal = _proposal(_chat(client, "幫我繳水電費"), proposer, schemas.PayBillProposal)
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


def test_agent_card_context_is_owner_scoped_and_does_not_execute(client, proposer):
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
    assert edited[0][0] == "card.updated" and edited[0][1]["status"] == "superseded"
    with closing(db.connect()) as conn:
        assert bank.get_card(conn, card["id"]).status == "superseded"
        assert bank.get_balance(conn, CUSTOMER, ACCOUNT) == balance


def test_agent_sse_streams_cooldown_and_its_current_questionnaire(client, proposer):
    proposer.hold = True
    events = _chat(client, "這個月房租轉給房東")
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
    assert [name for name, _ in events] == ["card", "message.delta", "message.delta", "message.done"]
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
    assert events[1][0] == "message.done"
    assert len(runtime.calls) == loop.MAX_TOOL_ROUNDS + 1
    assert not proposer.calls
