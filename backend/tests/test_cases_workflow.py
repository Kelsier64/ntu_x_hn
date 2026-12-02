import json
from contextlib import closing
from datetime import timedelta

import pytest

from app import schemas as s
from app.cards.service import propose
from app.core import bank, clock, db, seed
from test_cards_confirm import AGENT, AUTH, CUSTOMER, DEMO, add_payee, balance, confirm, rent
from test_care_answers import advance, client, get_hold, held_journey, submit

TELLER = {"Authorization": "Bearer teller-1"}
CONTACT = {"Authorization": f"Bearer contact-{CUSTOMER}"}
OTHER_CONTACT = {"Authorization": "Bearer contact-demo-customer-2"}
SCAM_ANSWERS = dict(purpose="pay_company", relationship="business", guidance="no", secrecy="no")
RELEASE = {"reason": "已電話核實收款關係", "verified_reasons": ["R11:relation_unverified"]}


def scam_case(client):
    cooldown, questionnaire = held_journey(client, "scam")
    submit(client, questionnaire, choices=SCAM_ANSWERS)
    response = client.get("/teller/cases?status=open", headers=TELLER)
    assert response.status_code == 200
    case, = response.json()
    return cooldown, case


def release(client, case, **updates):
    body = RELEASE | {"proposal_version": case["proposal_version"]} | updates
    return client.post(f"/teller/cases/{case['id']}/release", headers=TELLER, json=body)


def released_draft(client, cooldown):
    response = client.get("/chat/history", headers=AUTH)
    draft, = [
        s.Card.model_validate(card) for card in response.json()["cards"]
        if card["kind"] == "confirm" and card["status"] == "proposed" and card["hold_id"] == cooldown.hold_id
    ]
    return draft


def notices(client, headers=CONTACT):
    response = client.get("/contact/notifications", headers=headers)
    assert response.status_code == 200
    return response.json()


def test_cases_scam_teller_callback_shows_verified_holder_and_evidence(client):
    cooldown, case = scam_case(client)
    with closing(db.connect()) as conn:
        bank.add_message(conn, CUSTOMER, s.ConversationMessage(
            id="external-test", role="external", text="第三方交易備註", at=clock.now(conn),
        ))
    detail = client.get(f"/teller/cases/{case['id']}", headers=TELLER).json()
    assert detail["hold_ids"] == [cooldown.hold_id]
    assert detail["proposal_version"] == case["proposal_version"] == cooldown.proposal_version
    assert detail["priority"] == "high" and detail["headline"]
    assert detail["score"] == 80 and detail["release_policy"] == "teller_only"
    assert detail["payee"]["verified_name"] == "杜允森" and detail["payee"]["holder_type"] == "individual"
    assert {"payee_added", "limit_raised", "hold_created", "conversation", "case_created"} <= {
        item["kind"] for item in detail["timeline"]
    }
    assert {"R11:relation_unverified", "R01"} <= {reason["code"] for reason in detail["reasons"]}
    assert all(reason["basis"] for reason in detail["reasons"])
    assert any(message["id"] == "external-test" and message["role"] == "external" for message in detail["conversation"])
    assert detail["suggested_questions"]


def test_cases_teller_shows_only_validated_unscored_quotes_without_changing_the_score(client):
    quotes = {
        "negated": "沒有要求保密",
        "past": "前年被要求保密",
        "hypothetical": "如果有人要求保密",
        "unrelated": "朋友被要求保密",
    }
    with closing(db.connect()) as conn:
        seed.reset(conn)
        conn.execute("INSERT INTO watchlist VALUES (?, 'suspicious')", (seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO,))
        bank.add_message(conn, CUSTOMER, s.ConversationMessage(
            id="context", role="customer", text="。".join(quotes.values()), at=clock.now(conn),
        ))

    evidence = []
    for reason, quote in {**quotes, "invalid": "無此引述"}.items():
        evidence.append(s.Evidence(
            message_id="context", speaker="customer", quote=quote, feature="secrecy",
            negated=reason in {"negated", "invalid"},
            timeframe=reason if reason in {"past", "hypothetical"} else "current",
            relates_to_current_payment="no" if reason == "unrelated" else "yes",
        ))
    semantic = s.SemanticResult(scam_type="other", llm_level="high", evidence=evidence)
    card = propose(CUSTOMER, rent(), "agent", semantic=semantic)
    assert (card.guard.score, card.guard.semantic_level) == (60, "low")
    assert {reason.code for reason in card.guard.reasons} == {"R04", "L2:explicit_cue"}

    case_id = get_hold(card).case_id
    response = client.get(f"/teller/cases/{case_id}", headers=TELLER)
    assert response.status_code == 200
    case = response.json()
    unscored = [reason for reason in case["reasons"] if reason["code"].startswith("evidence:unscored:")]
    assert case["score"] == card.guard.score
    assert {reason["code"].split(":")[2]: reason["quote"] for reason in unscored} == quotes
    assert all(reason["points"] == 0 and reason["basis"] == "ai_inference" for reason in unscored)


def test_cases_release_is_single_use_within_24_hours_and_binds_proposal(client):
    cooldown, case = scam_case(client)
    before = balance()
    assert release(client, case, verified_reasons=[]).status_code == 422
    assert release(client, case, reason="  ").status_code == 422
    authorized = release(client, case)
    assert authorized.status_code == 200, authorized.text
    assert authorized.json()["proposal_version"] == case["proposal_version"]
    assert authorized.json()["status"] == "released" and balance() == before
    assert release(client, case).status_code == 409
    assert client.get("/teller/cases?status=open", headers=TELLER).json() == []
    draft = released_draft(client, cooldown)
    grant = get_hold(cooldown).release
    assert grant.proposal_version == draft.proposal_version == cooldown.proposal_version
    assert grant.expires_at - grant.released_at == timedelta(hours=24) and not grant.used
    assert confirm(client, draft, proposal_version="edited").json()["detail"]["code"] == "version_mismatch"
    changed = propose(CUSTOMER, cooldown.proposal.model_copy(update={"amount": 490_000}), "agent")
    assert changed.kind == "cooldown" and changed.proposal_version != grant.proposal_version
    assert not get_hold(cooldown).release.used
    result = confirm(client, draft)
    assert result.json()["status"] == "executed", result.text
    assert result.json()["card"]["guard"]["score"] == 0
    assert get_hold(cooldown).release.used and balance() == before - 500_000
    assert confirm(client, draft, "second").status_code == 409
    assert balance() == before - 500_000
    detail = client.get(f"/teller/cases/{case['id']}", headers=TELLER).json()
    assert detail["timeline"][-1]["kind"] == "teller_release_used"
    assert get_hold(changed).status == "open"


def test_cases_edit_round_trip_cannot_reuse_teller_release(client):
    cooldown, case = scam_case(client)
    assert release(client, case).status_code == 200
    draft = released_draft(client, cooldown)
    before = balance()

    edited, next_cards = submit(client, draft, free_text="改成 49 萬")
    changed = next(card for card in next_cards if card.kind == "cooldown")
    assert edited.status == "superseded" and changed.proposal.amount == 490_000
    _, next_cards = submit(client, changed, free_text="改成 50 萬")
    restored = next(card for card in next_cards if card.kind in {"cooldown", "confirm"})
    assert restored.proposal_version == draft.proposal_version

    assert confirm(client, restored).status_code == 409
    assert restored.kind == "cooldown" and restored.hold_id == cooldown.hold_id
    assert confirm(client, draft).status_code == 409
    assert balance() == before


@pytest.mark.parametrize(("disclosure", "linked"), [
    pytest.param("對方要求繳保證金才能出金", False, id="keyword-in-chat"),
    pytest.param("要領回我的錢，得先交一筆押金", True, id="semantic-in-card-chat"),
])
def test_cases_chat_disclosure_reholds_released_card_without_replacement(client, disclosure, linked):
    cooldown, case = scam_case(client)
    assert release(client, case).status_code == 200
    draft = released_draft(client, cooldown)
    before = balance()

    body = {"text": disclosure, "card_id": draft.id} if linked else {"text": disclosure}
    reply = client.post("/chat", headers=AUTH, json=body)
    assert reply.status_code == 200 and "event: card" not in reply.text
    assert released_draft(client, cooldown).id == draft.id

    response = confirm(client, draft)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "hold_open"
    held = s.Card.model_validate(detail["cards"][0])
    assert held.kind == "cooldown" and held.hold_id != cooldown.hold_id
    assert held.guard.release_policy == "teller_only"
    assert any(reason.code == "R07:high" and reason.quote == disclosure for reason in held.guard.reasons)
    assert not get_hold(cooldown).release.used and balance() == before


def test_cases_expired_release_cannot_authorize_transfer(client):
    cooldown, case = scam_case(client)
    assert release(client, case).status_code == 200
    draft = released_draft(client, cooldown)
    before = balance()
    advance(24 * 60)
    assert confirm(client, draft).status_code == 409
    assert not get_hold(cooldown).release.used and balance() == before
    assert propose(CUSTOMER, cooldown.proposal, "agent").kind == "cooldown"


def test_cases_release_requires_reviewed_proposal_version(client):
    cooldown, case = scam_case(client)
    response = client.post(f"/teller/cases/{case['id']}/release", headers=TELLER, json=RELEASE)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "proposal_version"]
    assert get_hold(cooldown).release is None


def test_cases_legacy_record_recovers_version_from_its_held_proposal(client):
    cooldown, case = scam_case(client)
    with closing(db.connect()) as conn:
        conn.execute("UPDATE cases SET data = json_remove(data, '$.proposal_version') WHERE id = ?", (case["id"],))
    listed, = client.get("/teller/cases?status=open", headers=TELLER).json()
    detail = client.get(f"/teller/cases/{case['id']}", headers=TELLER).json()
    assert listed["proposal_version"] == detail["proposal_version"] == cooldown.proposal_version
    assert release(client, detail).status_code == 200


def test_cases_release_rechecks_layer_one_formal_alert(client):
    cooldown, case = scam_case(client)
    assert release(client, case).status_code == 200
    draft = released_draft(client, cooldown)
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO watchlist VALUES (?, 'formal_alert')", (seed.BANK_CODE + seed.SCAM_ACCOUNT_NO,))
    result = confirm(client, draft)
    assert result.status_code == 409
    assert result.json()["card"]["guard"]["reasons"][0]["code"] == "L1:formal_alert"
    assert not get_hold(cooldown).release.used


def test_cases_new_payee_retry_and_separate_teller_hold_merge_by_customer(client):
    cooldown, case = scam_case(client)
    payee_id = add_payee(client, seed.CAR_ACCOUNT_NO)
    urgent_payee = add_payee(client, seed.SUSPICIOUS_ACCOUNT_NO)
    advance(24 * 60)
    retry = propose(CUSTOMER, rent(payee_id=payee_id, amount=500_000), "agent")
    first, = client.get("/teller/cases?status=open", headers=TELLER).json()
    assert first["id"] == case["id"] and cooldown.hold_id == retry.hold_id
    assert first["proposal"]["payee_id"] == payee_id
    assert first["proposal_version"] == retry.proposal_version != case["proposal_version"]
    stale = release(client, case)
    assert stale.status_code == 409 and stale.json() == {"detail": {"code": "case_proposal_changed"}}
    assert get_hold(cooldown).release is None
    advance(3 * 24 * 60)
    separate = propose(CUSTOMER, rent(payee_id=urgent_payee, amount=500_000), "agent")
    merged, = client.get("/teller/cases?status=open", headers=TELLER).json()
    assert merged["id"] == case["id"] and separate.hold_id != retry.hold_id
    assert set(merged["hold_ids"]) == {retry.hold_id, separate.hold_id}
    assert merged["proposal"]["payee_id"] == urgent_payee
    assert len(notices(client)) == 1


def test_cases_refreshed_teller_review_can_release_merged_retry(client):
    cooldown, case = scam_case(client)
    retry = propose(CUSTOMER, cooldown.proposal.model_copy(update={"amount": 490_000}), "agent")
    current = client.get(f"/teller/cases/{case['id']}", headers=TELLER).json()
    assert current["proposal_version"] == retry.proposal_version != case["proposal_version"]
    result = release(client, current)
    assert result.status_code == 200, result.text
    assert get_hold(cooldown).release.proposal_version == current["proposal_version"]
    assert released_draft(client, cooldown).proposal.amount == 490_000


@pytest.mark.parametrize(("action", "status"), [("keep", "kept"), ("report", "reported")])
def test_cases_disposition_and_feedback_record_timeline_and_audit(client, action, status):
    cooldown, case = scam_case(client)
    path = f"/teller/cases/{case['id']}"
    response = client.post(f"{path}/{action}", headers=TELLER, json={"note": "已與客戶通話"})
    assert response.status_code == 200 and response.json()["status"] == status
    updated = client.post(f"{path}/feedback", headers=TELLER, json={"feedback": "false_positive"}).json()
    assert updated["status"] == status and updated["feedback"] == "false_positive"
    assert [item["kind"] for item in updated["timeline"][-2:]] == [f"teller_{action}", "teller_feedback"]
    assert get_hold(cooldown).status == ("escalated" if action == "report" else "open")
    assert get_hold(cooldown).release is None
    with closing(db.connect()) as conn:
        rows = conn.execute("SELECT * FROM audit_log WHERE actor = 'teller' ORDER BY id").fetchall()
    assert [row["action"] for row in rows] == [f"teller_{action}", "teller_feedback"]
    assert all(json.loads(row["data"])["case_id"] == case["id"] for row in rows)


def test_cases_contact_default_privacy_owner_scope_and_flag(client):
    cooldown, case = scam_case(client)
    notice, = notices(client)
    assert notice["case_id"] == case["id"]
    assert notice["customer_display_name"] == case["customer_name"] and notice["customer_phone"]
    assert notice["details"] is None
    assert "500000" not in notice["message"] and "杜允森" not in notice["message"]
    assert notices(client, OTHER_CONTACT) == []
    path = f"/contact/notifications/{notice['id']}/flag"
    assert client.post(path, headers=OTHER_CONTACT).status_code == 404
    assert client.post(path, headers=CONTACT).json() == {"ok": True}
    assert client.post(path, headers=CONTACT).json() == {"ok": True}
    updated, = client.get("/teller/cases?status=open", headers=TELLER).json()
    assert updated["priority"] == "urgent"
    assert [item["kind"] for item in updated["timeline"]].count("contact_flag") == 1
    hold = get_hold(cooldown)
    assert hold.status == "escalated" and hold.release is None


def test_cases_contact_explicit_opt_in_includes_transaction_details(client):
    cooldown, question = held_journey(client, "scam")
    setting = propose(CUSTOMER, s.TrustedContactProposal(name="小安", phone="02-0000-0101", share_details=True), "agent")
    assert confirm(client, setting).json()["status"] == "executed"
    submit(client, question, choices=SCAM_ANSWERS)
    notice, = notices(client)
    assert notice["details"]["amount"] == cooldown.proposal.amount
    assert notice["details"]["payee"] == "杜允森" and notice["details"]["purpose"]
    assert "裝潢公司" in notice["details"]["conversation"]
    revoke = propose(CUSTOMER, s.TrustedContactProposal(name="小安", phone="02-0000-0101"), "agent")
    assert confirm(client, revoke).json()["status"] == "executed"
    assert notices(client) == []


def test_cases_contact_flag_revokes_pending_grant_after_another_attempt(client):
    cooldown, case = scam_case(client)
    notice, = notices(client)
    assert release(client, case).status_code == 200
    draft = released_draft(client, cooldown)
    retry = propose(CUSTOMER, cooldown.proposal.model_copy(update={"amount": 490_000}), "agent")
    assert retry.kind == "cooldown"
    assert client.post(f"/contact/notifications/{notice['id']}/flag", headers=CONTACT).json() == {"ok": True}
    before = balance()
    assert confirm(client, draft).status_code == 409
    assert balance() == before


def test_cases_list_orders_priority_before_recency(client):
    _, case = scam_case(client)
    notice, = notices(client)
    assert client.post(f"/contact/notifications/{notice['id']}/flag", headers=CONTACT).status_code == 200
    response = client.post("/chat", headers={"Authorization": "Bearer cust-demo-customer-2"},
                           json={"text": "我要轉真人"})
    assert response.status_code == 200
    urgent, normal = client.get("/teller/cases?status=open", headers=TELLER).json()
    assert urgent["id"] == case["id"] and urgent["priority"] == "urgent"
    assert normal["customer_id"] == "demo-customer-2" and normal["priority"] == "normal"
    assert normal["proposal_version"] is None


def test_cases_reset_removes_case_contact_grant_and_events(client):
    cooldown, case = scam_case(client)
    assert release(client, case).status_code == 200
    assert notices(client) and get_hold(cooldown).release
    assert client.post("/demo/reset", headers=DEMO).status_code == 200
    assert client.get("/teller/cases", headers=TELLER).json() == [] and notices(client) == []
    assert get_hold(cooldown) is None
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM stream_events").fetchone()[0] == 0


@pytest.mark.parametrize("token", [AUTH, AGENT, CONTACT, DEMO, {"Authorization": "Bearer teller-unknown"}])
def test_cases_teller_routes_reject_other_roles(client, token):
    for path in ("/teller/cases", "/teller/cases/example"):
        assert client.get(path, headers=token).status_code == 403
    for action, body in (("release", RELEASE | {"proposal_version": "example"}),
                         ("keep", {"note": ""}), ("report", {"note": ""}),
                         ("feedback", {"feedback": "correct"})):
        assert client.post(f"/teller/cases/example/{action}", headers=token, json=body).status_code == 403


@pytest.mark.parametrize("token", [AUTH, AGENT, TELLER, DEMO])
def test_cases_contact_routes_reject_other_roles(client, token):
    assert client.get("/contact/notifications", headers=token).status_code == 403
    assert client.post("/contact/notifications/example/flag", headers=token).status_code == 403
