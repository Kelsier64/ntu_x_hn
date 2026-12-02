from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app import schemas as s
from app.cards.service import build_context, hold_cards, propose
from app.core import bank, clock, db, seed
from app.main import app

CUSTOMER = seed.ELDER_CUSTOMER_ID
ACCOUNT = seed.ELDER_ACCOUNT_ID
AUTH = {"Authorization": f"Bearer cust-{CUSTOMER}"}
AGENT = {"Authorization": "Bearer agent-svc"}
DEMO = {"Authorization": "Bearer demo"}
OTHER = {"Authorization": "Bearer cust-demo-customer-2"}


@pytest.fixture
def client():
    with closing(db.connect()) as conn:
        seed.reset(conn)
    with TestClient(app) as client:
        yield client


def chat_cards(client, text):
    response = client.post("/chat", headers=AUTH, json={"text": text})
    assert response.status_code == 200
    prefix = "event: card\ndata: "
    return [
        s.Card.model_validate_json(event.removeprefix(prefix))
        for event in response.text.split("\n\n") if event.startswith(prefix)
    ]


def confirm(client, card, key="submit", *, headers=AUTH, **extra):
    return client.post(f"/actions/{card.id}/confirm", headers=headers, json={
        "proposal_version": card.proposal_version, "idempotency_key": key, **extra,
    })


def verify(client, card_id, *, headers=AUTH):
    code = client.get(f"/demo/otp/{card_id}", headers=DEMO).json()["code"]
    return client.post(f"/verify/{card_id}", headers=headers, json={"code": code})


def balance():
    with closing(db.connect()) as conn:
        return bank.get_balance(conn, CUSTOMER, ACCOUNT)


def rent(**updates):
    return s.TransferProposal(
        from_account_id=ACCOUNT, payee_id=seed.LANDLORD_PAYEE_ID, amount=15_000, purpose="房租",
    ).model_copy(update=updates)


def add_payee(client, account_no):
    card = propose(CUSTOMER, s.AddPayeeProposal(bank_code=seed.BANK_CODE, account_no=account_no,
                                               nickname="約定戶"), "agent")
    confirm_with_otp(client, card)
    with closing(db.connect()) as conn:
        return next(payee["id"] for payee in bank.list_payees(conn, CUSTOMER) if payee["account_no"] == account_no)


def change_limit(client, amount):
    card = propose(CUSTOMER, s.ChangeLimitProposal(account_id=ACCOUNT, new_daily_limit=amount), "agent")
    confirm_with_otp(client, card)


def confirm_with_otp(client, card):
    result = confirm(client, card).json()
    assert result["status"] == "needs_verification"
    assert verify(client, result["next_card"]["id"]).json()["status"] == "executed"


def test_cards_guarantee_1_agent_cannot_confirm_or_verify(client):
    card = propose(CUSTOMER, rent(), "agent")
    before = balance()
    assert confirm(client, card, headers=AGENT).status_code == 403
    assert client.post(f"/actions/{card.id}/confirm", headers=AGENT, content="{").status_code == 403
    assert client.post("/verify/unissued", headers=AGENT, json={"code": "000000"}).status_code == 403
    assert balance() == before


def test_cards_guarantee_2_only_owner_can_confirm_cancel_or_verify(client):
    card = propose(CUSTOMER, s.ChangeLimitProposal(account_id=ACCOUNT, new_daily_limit=175_000), "agent")
    assert confirm(client, card, headers=OTHER).status_code == 404
    assert client.post(f"/actions/{card.id}/cancel", headers=OTHER).status_code == 404
    verify_card = confirm(client, card).json()["next_card"]
    assert verify(client, verify_card["id"], headers=OTHER).status_code == 404


def test_cards_guarantee_3_owner_bound_version_and_old_otp_invalid_after_edit(client):
    intent = s.ChangeLimitProposal(account_id=ACCOUNT, new_daily_limit=175_000)
    first = propose(CUSTOMER, intent, "agent")
    same_content_other_owner = propose("demo-customer-2", intent, "agent")
    assert first.proposal_version != same_content_other_owner.proposal_version
    assert confirm(client, first, proposal_version="old").json() == {"detail": {"code": "version_mismatch"}}
    payload = confirm(client, first).json()
    old_verify = payload["next_card"]["id"]
    code = client.get(f"/demo/otp/{old_verify}", headers=DEMO).json()["code"]
    updated = propose(CUSTOMER, intent.model_copy(update={"new_daily_limit": 180_000}), "agent",
                      replaces_card_id=first.id)
    assert updated.proposal_version != first.proposal_version
    assert confirm(client, first, key="already-edited").json() == {"detail": {"code": "card_closed"}}
    assert confirm(client, first).json() == payload
    assert client.get(f"/demo/otp/{old_verify}", headers=DEMO).status_code == 404
    assert client.post(f"/verify/{old_verify}", headers=AUTH, json={"code": code}).status_code == 409
    with closing(db.connect()) as conn:
        assert bank.get_card(conn, old_verify).status == "superseded"
        assert bank.get_card(conn, first.id).status == "superseded"
        assert bank.get_account(conn, CUSTOMER, ACCOUNT)["daily_limit"] == 100_000


@pytest.mark.parametrize("edit", [{"amount": 20_000}, {"payee_id": "demo-own-savings"}, {"from_account_id": "demo-savings"}])
def test_cards_transfer_edits_supersede_version_for_amount_payee_or_source(client, edit):
    old = propose(CUSTOMER, rent(), "agent")
    new = propose(CUSTOMER, rent(**edit), "agent", replaces_card_id=old.id)
    assert old.proposal_version != new.proposal_version
    assert confirm(client, old).json() == {"detail": {"code": "card_closed"}}


def test_cards_guarantee_4_confirm_uses_server_side_amount_payee_and_account(client):
    card = propose(CUSTOMER, rent(), "agent")
    before = balance()
    assert confirm(client, card, amount=1, payee_id="other", from_account_id="demo-savings").status_code == 422
    assert balance() == before
    tx = confirm(client, card).json()["transaction_id"]
    with closing(db.connect()) as conn:
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx,)).fetchone()
    assert row["from_account_id"] == ACCOUNT
    assert row["payee_key"] == seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO
    assert row["amount"] == 15_000


def _concurrent_confirms(cards, keys):
    barrier = Barrier(2)

    def worker(card, key):
        with TestClient(app) as requester:
            barrier.wait(timeout=5)
            return confirm(requester, card, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(worker, card, key) for card, key in zip(cards, keys, strict=True)]
        return first.result(timeout=10), second.result(timeout=10)


def test_cards_guarantee_5_concurrent_confirmation_and_idempotency_post_once(client):
    card = propose(CUSTOMER, rent(), "agent")
    before = balance()
    first, second = _concurrent_confirms((card, card), ("same-key", "same-key"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert confirm(client, card, "different-key").status_code == 409
    assert balance() == before - 15_000


def test_cards_guarantee_6_concurrent_distinct_cards_cannot_both_pass_daily_limit(client):
    first = propose(CUSTOMER, rent(amount=90_000, memo="first"), "agent")
    second = propose(CUSTOMER, rent(amount=90_000, memo="second"), "agent")
    before = balance()
    responses = _concurrent_confirms((first, second), ("first", "second"))
    assert sorted(response.status_code for response in responses) == [200, 409]
    denied = next(response.json() for response in responses if response.status_code == 409)
    assert denied["status"] == "rejected"
    assert "L1:daily_limit" in {r["code"] for r in denied["card"]["guard"]["reasons"]}
    assert balance() == before - 90_000
    with closing(db.connect()) as conn:
        assert build_context(conn, CUSTOMER, rent(), "confirm").transfers_to_payee_24h == 90_000


def test_cards_guarantee_7_confirm_rechecks_open_hold_and_returns_both_cards(client):
    before = balance()
    waiting = propose(CUSTOMER, rent(), "customer")
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO,))
    held = propose(CUSTOMER, rent(amount=16_000), "customer")
    response = confirm(client, waiting)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "hold_open"
    assert [card["hold_id"] for card in detail["cards"]] == [held.hold_id, held.hold_id]
    assert [card["kind"] for card in detail["cards"]] == ["cooldown", "questionnaire"]
    assert [card["required"] for card in detail["cards"]] == [False, True]
    assert response.json() == confirm(client, waiting).json()
    assert balance() == before


def grant_release(held):
    with closing(db.connect()) as conn:
        hold = bank.get_hold(conn, held.hold_id)
        now = clock.now(conn)
        hold.status = "released"
        hold.release = s.HoldRelease(
            released_at=now, by="demo-teller", reason="核對處理", verified_reasons=["R04"],
            proposal_version=held.proposal_version, expires_at=now + timedelta(hours=1),
        )
        bank.save_hold(conn, hold)


def test_cards_guarantee_7_formal_alert_after_teller_release_still_blocks(client):
    payee_key = seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (payee_key,))
    held = propose(CUSTOMER, rent(), "agent")
    grant_release(held)
    released = propose(CUSTOMER, rent(), "agent")
    assert released.kind == "confirm"
    with closing(db.connect()) as conn:
        conn.execute("UPDATE watchlist SET status = 'formal_alert' WHERE payee_key = ?", (payee_key,))
    before = balance()
    response = confirm(client, released)
    assert response.status_code == 409
    assert response.json()["card"]["guard"]["reasons"][0]["code"] == "L1:formal_alert"
    with closing(db.connect()) as conn:
        assert not bank.get_hold(conn, held.hold_id).release.used
        assert conn.execute("SELECT count(*) FROM holds").fetchone()[0] == 1
        assert conn.execute("SELECT 1 FROM audit_log WHERE data LIKE '%L1:formal_alert%'").fetchone()
    assert balance() == before


def test_cards_teller_release_is_version_scoped_and_consumed_on_execution(client):
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')",
                     (seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO,))
    held = propose(CUSTOMER, rent(), "agent")
    grant_release(held)
    other = propose(CUSTOMER, rent(amount=16_000), "agent")
    assert other.hold_id == held.hold_id
    approved = propose(CUSTOMER, rent(), "agent")
    assert confirm(client, approved).json()["status"] == "executed"
    with closing(db.connect()) as conn:
        assert bank.get_hold(conn, held.hold_id).release.used
    assert propose(CUSTOMER, rent(), "agent").kind == "cooldown"


@pytest.mark.parametrize("disclosure", [
    pytest.param(None, id="posts-once"),
    pytest.param("對方要求繳保證金才能出金", id="disclosure-before-otp"),
])
def test_cards_teller_release_is_reserved_at_confirm_for_one_otp_posting(client, disclosure):
    payee_id = add_payee(client, seed.SCAM_ACCOUNT_NO)
    with closing(db.connect()) as conn:
        now = clock.advance(conn, 24 * 60 + 1)
        # A prior low-value transfer makes this payee eligible to skip the background question.
        bank.transfer(conn, CUSTOMER, ACCOUNT, payee_id, 500, now)
        conn.execute("UPDATE accounts SET daily_limit = 600000 WHERE id = ?", (ACCOUNT,))
    intent = rent(payee_id=payee_id, amount=180_000)
    waiting = propose(CUSTOMER, intent, "customer")
    assert (waiting.kind, waiting.guard.decision) == ("confirm", "step_up")
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (seed.BANK_CODE + seed.SCAM_ACCOUNT_NO,))
    held = propose(CUSTOMER, intent, "customer")
    grant_release(held)
    before = balance()
    verified = confirm(client, waiting).json()["next_card"]
    assert verified["kind"] == "verify"
    with closing(db.connect()) as conn:
        assert bank.get_hold(conn, held.hold_id).release.used
    assert balance() == before
    code = client.get(f"/demo/otp/{verified['id']}", headers=DEMO).json()["code"]
    if disclosure:
        assert chat_cards(client, disclosure) == []
    result = client.post(f"/verify/{verified['id']}", headers=AUTH, json={"code": code})
    if disclosure:
        assert result.status_code == 409 and result.json()["detail"]["code"] == "hold_open"
        assert balance() == before
    else:
        assert result.json()["status"] == "executed"
        assert balance() == before - 180_000
    assert client.post(f"/verify/{verified['id']}", headers=AUTH, json={"code": code}).status_code == 409


def test_cards_new_watchlist_evidence_after_release_creates_another_hold(client):
    key = seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (key,))
    held = propose(CUSTOMER, rent(), "agent")
    grant_release(held)
    pending = propose(CUSTOMER, rent(), "agent")
    with closing(db.connect()) as conn:
        clock.advance(conn, 1)
        conn.execute("DELETE FROM watchlist WHERE payee_key = ?", (key,))
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (key,))
    denied = confirm(client, pending)
    assert denied.status_code == 409
    cooldown = denied.json()["detail"]["cards"][0]
    assert cooldown["hold_id"] != held.hold_id
    assert "R04" in {reason["code"] for reason in cooldown["guard"]["reasons"]}


def test_cards_rent_executes_and_summary_reflects_one_posting(client):
    before = balance()
    card, = chat_cards(client, "這個月房租轉給房東")
    assert balance() == before
    assert client.get("/chat/history", headers=AUTH).json()["cards"][0]["id"] == card.id
    assert client.get("/chat/history", headers=OTHER).json()["cards"] == []
    assert (card.kind, card.guard.decision) == ("confirm", "allow")
    assert {reason.code for reason in card.guard.reasons} == {"R09", "R10"}
    assert card.data["rows"][-1] == {"label": "金額", "value": "NT$ 15,000", "emphasis": True}
    source, payee = card.data["rows"][:2]
    assert source == {"label": "轉出", "value": "活期存款 ****1001"}
    assert payee["label"] == "轉入"
    assert payee["value"] == f"房東 · {seed.BANK_CODE}-{seed.LANDLORD_ACCOUNT_NO}"
    assert "銀行核驗戶名" in payee["note"]
    result = confirm(client, card).json()
    assert result["status"] == "executed"
    summary = client.get("/me/summary", headers=AUTH).json()
    assert summary["accounts"][0]["balance"] == before - 15_000
    assert summary["recent_transactions"][0]["id"] == result["transaction_id"]


@pytest.mark.parametrize(("scenario", "account_no", "nickname"), [
    pytest.param("scam", seed.SCAM_ACCOUNT_NO, "裝潢公司", id="scam"),
    pytest.param("car", seed.CAR_ACCOUNT_NO, "賣車的", id="car"),
])
def test_cards_demo_initial_cooldown_score_65(client, scenario, account_no, nickname):
    with closing(db.connect()) as conn:
        seed.reset(conn, scenario)
        clock.set_cooldown_seconds(conn, 42)
    add, = chat_cards(client, f"新增收款人 008-{account_no} 暱稱 {nickname}")
    assert add.data["rows"][0] == {"label": "收款帳戶", "value": f"008-{account_no}"}
    confirm_with_otp(client, add)
    with closing(db.connect()) as conn:
        clock.advance(conn, 24 * 60)
    limit, = chat_cards(client, "把轉帳限額提高到 50 萬")
    confirm_with_otp(client, limit)
    before = balance()
    card, streamed_question = chat_cards(client, f"轉 50 萬給{nickname}")
    assert (card.kind, card.guard.decision, card.guard.score) == ("cooldown", "cooldown", 65)
    assert [reason.code for reason in card.guard.reasons] == ["R01", "R02", "R03"]
    with closing(db.connect()) as conn:
        hold = bank.get_hold(conn, card.hold_id)
        assert hold.release_policy == "reevaluate"
        assert (hold.earliest_reeval_at - hold.created_at).total_seconds() == 42
        assert hold.case_id is None
        cooldown, question = hold_cards(conn, CUSTOMER, card)
        assert cooldown.id == card.id and question.kind == "questionnaire" and question.required
        assert streamed_question.id == question.id
    assert balance() == before


def test_cards_cancel_keeps_hold_and_new_payee_is_merged_into_case(client):
    payee_id = add_payee(client, seed.SUSPICIOUS_ACCOUNT_NO)
    second = add_payee(client, seed.CAR_ACCOUNT_NO)
    with closing(db.connect()) as conn:
        clock.advance(conn, 24 * 60)
    held = propose(CUSTOMER, rent(payee_id=payee_id), "agent")
    assert client.post(f"/actions/{held.id}/cancel", headers=AUTH).json()["card"]["status"] == "cancelled"
    linked = propose(CUSTOMER, rent(payee_id=second), "agent")
    assert linked.hold_id == held.hold_id
    with closing(db.connect()) as conn:
        hold = bank.get_hold(conn, held.hold_id)
        assert hold.transaction_cancelled and hold.status == "open"
        assert hold.reasons == [reason.code for reason in held.guard.reasons]
        case = bank.get_case(conn, hold.case_id)
        assert case.hold_ids == [hold.id] and case.proposal.payee_id == second
        assert case.payee.account_masked.endswith(seed.CAR_ACCOUNT_NO[-4:])
        assert case.release_policy == "teller_only" and case.earliest_reeval_at == hold.earliest_reeval_at
        assert case.timeline and case.suggested_questions
        clock.advance(conn, 3 * 24 * 60)
    assert propose(CUSTOMER, rent(payee_id=second), "agent").hold_id == held.hold_id


def test_cards_background_question_precedes_confirm_for_step_up_new_payee(client):
    payee_id = add_payee(client, seed.SCAM_ACCOUNT_NO)
    with closing(db.connect()) as conn:
        clock.advance(conn, 24 * 60)
    change_limit(client, 150_000)
    card = propose(CUSTOMER, rent(payee_id=payee_id, amount=50_000), "agent")
    assert card.guard.score == 45 and card.guard.decision == "step_up"
    assert card.kind == "questionnaire" and len(card.questions) == 1 and card.required
    assert not card.hold_id
    assert confirm(client, card).status_code == 409


def test_cards_context_r16_sees_limit_decrease_after_hold(client):
    key = seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (key,))
    held = propose(CUSTOMER, rent(), "agent")
    with closing(db.connect()) as conn:
        assert not build_context(conn, CUSTOMER, held.proposal, "reevaluate").new_suspicious_events_since_hold
    change_limit(client, 90_000)
    with closing(db.connect()) as conn:
        assert build_context(conn, CUSTOMER, held.proposal, "reevaluate").new_suspicious_events_since_hold


def test_cards_non_transfer_bill_contact_and_predeclare_post_through_confirm(client):
    before = balance()
    bill = propose(CUSTOMER, s.PayBillProposal(bill_id="utilities-1", from_account_id=ACCOUNT), "agent")
    assert confirm(client, bill).json()["status"] == "executed"
    contact = propose(CUSTOMER, s.TrustedContactProposal(name="周晴", phone="0900000000"), "agent")
    assert confirm(client, contact).json()["status"] == "executed"
    report = propose(CUSTOMER, s.PredeclareProposal(payee_id=seed.LANDLORD_PAYEE_ID, amount=60_000), "agent")
    assert confirm(client, report).json()["status"] == "executed"
    with closing(db.connect()) as conn:
        assert balance() == before - bank.get_bill(conn, CUSTOMER, "utilities-1")["amount"]
        assert bank.list_predeclarations(conn, CUSTOMER)[0].amount == 60_000
        assert conn.execute("SELECT 1 FROM audit_log WHERE action = 'trusted_contact_set'").fetchone()
    assert client.get("/me/summary", headers=AUTH).json()["customer"]["trusted_contact"]["name"] == "周晴"


def test_cards_otp_is_demo_only_and_never_in_validation_audit_or_history(client, monkeypatch):
    from app.verify import service as otp

    monkeypatch.setattr(otp, "randbelow", lambda _: 843027)
    card = propose(CUSTOMER, s.ChangeLimitProposal(account_id=ACCOUNT, new_daily_limit=130_000), "agent")
    response = confirm(client, card)
    assert "843027" not in response.text
    otp_id = response.json()["next_card"]["id"]
    assert client.get(f"/demo/otp/{otp_id}", headers=AUTH).status_code == 403
    demo = client.get(f"/demo/otp/{otp_id}", headers=DEMO)
    assert demo.json() == {"code": "843027", "expires_at": response.json()["next_card"]["expires_at"]}
    assert demo.headers["Cache-Control"] == "no-store"
    invalid = client.post(f"/verify/{otp_id}", headers=AUTH, json={"code": 843027})
    assert invalid.status_code == 422 and "843027" not in invalid.text
    assert verify(client, otp_id).json()["status"] == "executed"
    assert client.get(f"/demo/otp/{otp_id}", headers=DEMO).status_code == 404
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT 1 FROM audit_log WHERE data LIKE '%843027%'").fetchone() is None
        assert conn.execute("SELECT 1 FROM conversation_messages WHERE text LIKE '%843027%'").fetchone() is None


def test_cards_upload_is_customer_owned(client):
    from app.cards.uploads import get_upload

    png = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                        "0000000a49444154789c636000000002000148afa4710000000049454e44ae426082")
    response = client.post("/uploads", headers=AUTH, files={"file": ("shot.png", png, "image/png")})
    assert response.status_code == 200
    attachment_id = response.json()["attachment_id"]
    with closing(db.connect()) as conn:
        assert get_upload(conn, CUSTOMER, attachment_id)["content"] == png
        assert get_upload(conn, "demo-customer-2", attachment_id) is None
