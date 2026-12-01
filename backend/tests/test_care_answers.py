from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app import schemas as s
from app.cards.context import load_guard_inputs
from app.core import bank, clock, db, seed
from app.main import app
from test_cards_confirm import AGENT, AUTH, DEMO, OTHER, balance, chat_cards, confirm, confirm_with_otp


@pytest.fixture
def client():
    with TestClient(app) as client:
        yield client


def reset(scenario):
    with closing(db.connect()) as conn:
        seed.reset(conn, scenario)
        clock.set_cooldown_seconds(conn, 60)


def advance(minutes):
    with closing(db.connect()) as conn:
        clock.advance(conn, minutes)


def answer(client, card, *, choices=None, headers=AUTH, **body):
    if choices is not None:
        body["answers"] = [
            {"question_id": question_id, **({"option_id": option} if isinstance(option, str) else option)}
            for question_id, option in choices.items()
        ]
    return client.post(f"/cards/{card.id}/answer", headers=headers, json=body)


def submit(client, card, **kwargs):
    response = answer(client, card, **kwargs)
    assert response.status_code == 200, response.text
    payload = response.json()
    return s.Card.model_validate(payload["card"]), [s.Card.model_validate(raw) for raw in payload["next_cards"]]


def rules(card):
    return {reason.code: reason.points for reason in card.guard.reasons if reason.code.startswith("R")}


def get_hold(card):
    with closing(db.connect()) as conn:
        return bank.get_hold(conn, card.hold_id, customer_id=seed.ELDER_CUSTOMER_ID)


def held_journey(client, scenario="car"):
    reset(scenario)
    number, nickname, purpose = (
        (seed.CAR_ACCOUNT_NO, "賣車人", "買二手車")
        if scenario == "car" else (seed.SCAM_ACCOUNT_NO, "裝潢公司", "付裝潢公司的款")
    )
    added, = chat_cards(client, f"新增收款人 {seed.BANK_CODE}-{number} 暱稱：{nickname}")
    confirm_with_otp(client, added)
    advance(24 * 60)
    limit, = chat_cards(client, "把每日轉帳限額提高到 60 萬")
    confirm_with_otp(client, limit)
    cooldown, questionnaire = chat_cards(client, f"轉 50 萬{purpose}")
    assert cooldown.kind == "cooldown" and questionnaire.kind == "questionnaire"
    assert cooldown.guard.score == 65 and cooldown.guard.release_policy == "reevaluate"
    assert rules(cooldown) == {"R01": 20, "R02": 20, "R03": 25}
    assert cooldown.guard.semantic_level == "low" and cooldown.guard.semantic_status == "sufficient"
    return cooldown, questionnaire


CAR_ANSWERS = dict(purpose="private_purchase", relationship="in_person", guidance="family_remote", secrecy="no")


def test_care_scam_demo_scores_65_then_80_and_teller_calls(client):
    cooldown, questionnaire = held_journey(client, "scam")
    before = balance()
    answers = dict(purpose="pay_company", relationship="business", guidance="no", secrecy="no")
    answered, _ = submit(client, questionnaire, choices=answers)
    assert answered.status == "answered"
    advance(2)
    answered, next_cards = submit(client, questionnaire)
    updated, = next_cards
    assert updated.id == cooldown.id and updated.status == "held"
    assert updated.guard.score == 80 and updated.guard.release_policy == "teller_only"
    assert updated.guard.semantic_level == "low" and rules(updated) == {
        "R01": 20, "R02": 20, "R03": 25, "R11:relation_unverified": 15,
    }
    assert any("行員會致電" in step for step in updated.data["steps"])
    assert "行員會致電" in answered.body
    hold = get_hold(cooldown)
    assert hold.status == "open" and hold.release_policy == "teller_only" and hold.case_id
    assert set(hold.reasons) == {"R01", "R02", "R03"}
    with closing(db.connect()) as conn:
        case = bank.get_case(conn, hold.case_id)
        assert case.score == 80 and case.release_policy == "teller_only"
        assert any(reason.code == "R11:relation_unverified" for reason in case.reasons)
    assert balance() == before


def test_care_car_demo_scores_65_then_45_and_posts_once_after_otp(client):
    cooldown, questionnaire = held_journey(client)
    before = balance()
    answered, waiting = submit(client, questionnaire, choices=CAR_ANSWERS)
    assert answered.status == "answered" and answered.guard.release_policy == "reevaluate"
    assert [card.kind for card in waiting] == ["cooldown"]
    assert "R16" not in rules(answered)
    assert submit(client, questionnaire)[1] == []
    advance(2)
    # A retry returns the same draft even if two tabs both check when time expires.
    answered, next_cards = submit(client, questionnaire)
    assert submit(client, questionnaire)[1] == next_cards
    old, fresh = next_cards
    assert old.id == cooldown.id and old.status == "superseded"
    assert fresh.kind == "confirm" and fresh.id != cooldown.id and fresh.status == "proposed"
    assert fresh.proposal == cooldown.proposal and fresh.proposal_version == cooldown.proposal_version
    assert fresh.guard.score == 45 and fresh.guard.decision == "step_up"
    assert rules(fresh) == {"R01": 20, "R02": 20, "R03": 25, "R16": -20}
    assert get_hold(fresh).status == "released"
    assert balance() == before
    payload = confirm(client, fresh).json()
    assert payload["status"] == "needs_verification"
    verify_id = payload["next_card"]["id"]
    code = client.get(f"/demo/otp/{verify_id}", headers=DEMO).json()["code"]
    assert balance() == before
    result = client.post(f"/verify/{verify_id}", headers=AUTH, json={"code": code})
    assert result.status_code == 200 and result.json()["status"] == "executed"
    assert result.json()["transaction_id"]
    assert client.post(f"/verify/{verify_id}", headers=AUTH, json={"code": code}).status_code == 409
    assert balance() == before - 500_000


@pytest.mark.parametrize("after_clearance", [False, True])
def test_care_new_limit_change_blocks_r16_even_between_confirm_and_otp(client, after_clearance):
    cooldown, questionnaire = held_journey(client)
    submit(client, questionnaire, choices=CAR_ANSWERS)
    before = balance()
    if after_clearance:
        advance(2)
        _, (_, fresh) = submit(client, questionnaire)
        payload = confirm(client, fresh).json()
        verify_id = payload["next_card"]["id"]
        code = client.get(f"/demo/otp/{verify_id}", headers=DEMO).json()["code"]
    limit, = chat_cards(client, "把每日轉帳限額提高到 65 萬")
    confirm_with_otp(client, limit)
    if after_clearance:
        response = client.post(f"/verify/{verify_id}", headers=AUTH, json={"code": code})
        assert response.status_code == 409
        updated = s.Card.model_validate(response.json()["detail"]["cards"][0])
        assert get_hold(updated).status == "open"
    else:
        advance(2)
        updated, = submit(client, questionnaire)[1]
        assert get_hold(cooldown).release_policy == "teller_only"
    assert updated.status == "held" and "R16" not in rules(updated)
    assert balance() == before


def test_care_answers_owner_only_and_server_timestamps(client):
    _, questionnaire = held_journey(client)
    assert answer(client, questionnaire, choices=CAR_ANSWERS, headers=AGENT).status_code == 403
    assert answer(client, questionnaire, choices=CAR_ANSWERS, headers=OTHER).status_code == 404
    assert answer(client, questionnaire, free_text="確認", headers=OTHER).status_code == 404
    assert answer(client, questionnaire, choices={"stranger": "yes"}).status_code == 422
    partial, _ = submit(client, questionnaire, choices={
        "guidance": {"option_id": "family_remote", "answered_at": "1900-01-01T00:00:00Z"},
    })
    assert partial.status == "proposed"
    advance(2)
    assert submit(client, questionnaire)[1] == []
    with closing(db.connect()) as conn:
        saved, = load_guard_inputs(conn, questionnaire.id).answers
        assert 0 <= (clock.now(conn) - saved.answered_at).total_seconds() < 180
    assert "R12" not in rules(partial)


def test_care_remote_instruction_is_scored_but_family_assistance_is_not(client):
    _, questionnaire = held_journey(client)
    answered, _ = submit(client, questionnaire, choices=CAR_ANSWERS | {"guidance": "remote_instruction"})
    assert rules(answered)["R12"] == 25 and "R16" not in rules(answered)
    assert answered.guard.release_policy == "teller_only"


def test_care_free_text_uses_agent_and_can_replace_but_never_execute(client):
    reset("baseline")
    draft, = chat_cards(client, "這個月房租轉給房東")
    before = balance()
    assert submit(client, draft, free_text="確認轉帳")[1] == []
    stale, (replacement,) = submit(client, draft, free_text="改成 3 萬")
    assert stale.status == "superseded" and replacement.proposal.amount == 30_000
    assert replacement.status == "proposed" and balance() == before
    history = client.get("/chat/history", headers=AUTH).json()
    assert {m["text"] for m in history["messages"] if m["role"] == "customer"} >= {"確認轉帳", "改成 3 萬"}


@pytest.mark.parametrize("answer_fields, expected", [
    ({"option_id": "private_purchase"}, "confirm"),
    ({"option_id": "own_account"}, "cooldown"),
    ({"other_text": "付裝潢公司的款"}, "cooldown"),
])
def test_care_background_question_precedes_confirm_and_can_open_teller_hold(client, answer_fields, expected):
    reset("car")
    added, = chat_cards(client, f"新增收款人 {seed.BANK_CODE}-{seed.CAR_ACCOUNT_NO} 暱稱：買車")
    confirm_with_otp(client, added)
    advance(24 * 60)
    with closing(db.connect()) as conn:
        conn.execute("UPDATE accounts SET daily_limit = 600000 WHERE id = ?", (seed.ELDER_ACCOUNT_ID,))
    question, = chat_cards(client, "轉 50 萬買二手車")
    assert question.kind == "questionnaire" and len(question.questions) == 1 and not question.hold_id
    assert confirm(client, question).status_code == 409
    answered, (next_card, *_) = submit(client, question, choices={"purpose": answer_fields})
    assert answered.status == "answered" and next_card.kind == expected
    assert next_card.proposal_version == question.proposal_version
    if expected == "confirm":
        assert confirm(client, next_card).json()["status"] == "needs_verification"
    else:
        code = "R11:contradicts_fact" if "option_id" in answer_fields else "R11:relation_unverified"
        assert next_card.guard.release_policy == "teller_only"
        assert rules(next_card)[code] == 15
        assert next_card.guard.semantic_level == "low"


def test_care_form_stores_fields_as_answers(client):
    reset("baseline")
    with closing(db.connect()) as conn:
        form = s.Card(
            id="form-test", kind="form", title="表單", body="", status="proposed", created_at=clock.now(conn),
            data={"fields": [{"id": "nickname", "label": "暱稱"}]},
        )
        bank.save_card(conn, seed.ELDER_CUSTOMER_ID, form)
    answered, next_cards = submit(client, form, choices={"nickname": {"other_text": "收款人甲"}})
    assert answered.status == "answered" and next_cards == []
    with closing(db.connect()) as conn:
        field, = load_guard_inputs(conn, form.id).answers
        assert field.question_id == "nickname" and field.other_text == "收款人甲" and field.answered_at
