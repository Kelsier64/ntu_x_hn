import json
from contextlib import closing
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.core import clock, db, seed
from app.main import app

DEMO = {"Authorization": "Bearer demo"}
CUSTOMER = {"Authorization": f"Bearer cust-{seed.ELDER_CUSTOMER_ID}"}


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "demo.sqlite3"))


@pytest.fixture
def client():
    with TestClient(app) as client:
        yield client


def _request(client, method, path, *, headers=DEMO, **kwargs):
    response = client.request(method, path, headers=headers, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def _state(client):
    return _request(client, "GET", "/demo/state")


def _chat_cards(client, message):
    response = client.post("/chat", headers=CUSTOMER, json={"text": message})
    assert response.status_code == 200
    prefix = "event: card\ndata: "
    return [json.loads(event.removeprefix(prefix)) for event in response.text.split("\n\n")
            if event.startswith(prefix)]


def _confirm(client, card):
    return _request(client, "POST", f"/actions/{card['id']}/confirm", headers=CUSTOMER, json={
        "proposal_version": card["proposal_version"], "idempotency_key": "confirm",
    })


def _confirm_with_otp(client, card):
    result = _confirm(client, card)
    assert result["status"] == "needs_verification"
    otp_id = result["next_card"]["id"]
    otp = _request(client, "GET", f"/demo/otp/{otp_id}")
    verified = client.post(f"/verify/{otp_id}", headers=CUSTOMER, json={"code": otp["code"]})
    assert verified.status_code == 200
    assert verified.json()["status"] == "executed"


def _scam_proposal(client):
    add, = _chat_cards(client, f"新增收款人 008-{seed.SCAM_ACCOUNT_NO} 暱稱 裝潢公司")
    _confirm_with_otp(client, add)
    _request(client, "POST", "/demo/clock", json={"advance_minutes": 1440})
    limit, = _chat_cards(client, "把轉帳限額提高到 50 萬")
    _confirm_with_otp(client, limit)
    return _chat_cards(client, "轉 50 萬給裝潢公司")


def _assert_clock_anchor(now):
    assert 0 <= (datetime.fromisoformat(now) - clock.DEMO_START).total_seconds() < 10
    assert now.endswith("+08:00")


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/demo/reset", {}),
    ("POST", "/demo/clock", {"advance_minutes": 1}),
    ("PUT", "/demo/config", {"cooldown_seconds": 30}),
    ("GET", "/demo/state", None),
])
@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401),
    (CUSTOMER, 403),
    ({"Authorization": "Bearer agent-svc"}, 403),
])
def test_demo_requires_demo_token(client, method, path, body, headers, status):
    assert client.request(method, path, headers=headers, json=body).status_code == status


def test_demo_state_and_reset_customer_shapes(client):
    for scenario in ("car", "scam", "baseline"):
        kwargs = {"json": {"scenario": scenario}} if scenario != "baseline" else {}
        result = _request(client, "POST", "/demo/reset", **kwargs)
        assert set(result) == {"ok", "customers"}
        assert result["ok"] is True
        customers = result["customers"]
        assert len(customers) == 5
        elder, = [customer for customer in customers if customer["id"] == seed.ELDER_CUSTOMER_ID]
        assert elder == {"id": seed.ELDER_CUSTOMER_ID, "name": "梁若芩", "scenario": scenario}
        assert all(set(customer) == {"id", "name"} for customer in customers if customer != elder)
        state = _state(client)
        assert set(state) == {"now", "cooldown_seconds", "customers"}
        assert state["customers"] == customers
        assert state["cooldown_seconds"] == 60
        _assert_clock_anchor(state["now"])


def test_demo_config_and_clock_response_shapes(client):
    assert _request(client, "PUT", "/demo/config", json={"cooldown_seconds": 0}) == {"ok": True}
    assert _state(client)["cooldown_seconds"] == 0
    advanced = _request(client, "POST", "/demo/clock", json={"advance_minutes": 1440})
    assert set(advanced) == {"now"}
    elapsed = datetime.fromisoformat(advanced["now"]) - clock.DEMO_START
    assert 86400 <= elapsed.total_seconds() < 86410


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/demo/reset", {"scenario": "other"}),
    ("POST", "/demo/clock", {"advance_minutes": 0.5}),
    ("POST", "/demo/clock", {"advance_minutes": 10**12}),
    ("PUT", "/demo/config", {"cooldown_seconds": -1}),
    ("PUT", "/demo/config", {"cooldown_seconds": 10**15}),
])
def test_demo_rejects_invalid_controls_without_changing_state(client, method, path, body):
    assert client.request(method, path, headers=DEMO, json=body).status_code == 422
    state = _state(client)
    assert state["cooldown_seconds"] == 60
    _assert_clock_anchor(state["now"])


def test_demo_reset_clears_ledger_and_workflow(client):
    seeded = _request(client, "GET", "/me/summary", headers=CUSTOMER)
    _request(client, "PUT", "/demo/config", json={"cooldown_seconds": 42})
    rent, = _chat_cards(client, "這個月房租轉給房東")
    assert _confirm(client, rent)["status"] == "executed"
    after_rent = _request(client, "GET", "/me/summary", headers=CUSTOMER)
    assert after_rent["accounts"][0]["balance"] == seeded["accounts"][0]["balance"] - 15_000
    cooldown, _ = _scam_proposal(client)
    assert cooldown["kind"] == "cooldown"
    pending, = _chat_cards(client, f"新增收款人 008-{seed.CAR_ACCOUNT_NO} 暱稱 賣車的")
    assert _confirm(client, pending)["status"] == "needs_verification"
    _request(client, "POST", "/uploads", headers=CUSTOMER, files={
        "file": ("fixture.png", b"\x89PNG\r\n\x1a\n", "image/png"),
    })

    with closing(db.connect()) as conn:
        for table in ("cards", "holds", "card_confirm_receipts", "card_otp",
                      "card_inputs", "card_hold_payees", "customer_uploads", "conversation_messages"):
            assert conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None, table

    _request(client, "POST", "/demo/reset", json={})
    assert _request(client, "GET", "/me/summary", headers=CUSTOMER) == seeded
    assert _request(client, "GET", "/chat/history", headers=CUSTOMER) == {"messages": [], "cards": []}
    with closing(db.connect()) as conn:
        for table in ("cards", "holds", "cases", "card_confirm_receipts", "card_otp", "card_inputs",
                      "card_hold_payees", "card_completed_releases", "customer_uploads", "conversation_messages"):
            assert conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None, table
    state = _state(client)
    _assert_clock_anchor(state["now"])
    assert state["cooldown_seconds"] == 60


def test_demo_scam_replays_at_score_65(client):
    for _ in range(2):
        _request(client, "POST", "/demo/reset", json={"scenario": "scam"})
        cooldown, question = _scam_proposal(client)
        assert (cooldown["kind"], question["kind"]) == ("cooldown", "questionnaire")
        assert cooldown["proposal"]["amount"] == 500_000
        assert cooldown["guard"]["score"] == 65
        assert [reason["code"] for reason in cooldown["guard"]["reasons"]] == ["R01", "R02", "R03"]


def test_demo_lifespan_seeds_empty_database_once():
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
    with TestClient(app) as client:
        state = _state(client)
        _assert_clock_anchor(state["now"])
        assert len(state["customers"]) == 5
        assert {"baseline"} == {customer["scenario"] for customer in state["customers"] if "scenario" in customer}
        rent, = _chat_cards(client, "這個月房租轉給房東")
        assert _confirm(client, rent)["status"] == "executed"
        _request(client, "PUT", "/demo/config", json={"cooldown_seconds": 42})
        summary = _request(client, "GET", "/me/summary", headers=CUSTOMER)
    with TestClient(app) as client:
        assert _state(client)["cooldown_seconds"] == 42
        assert _request(client, "GET", "/me/summary", headers=CUSTOMER) == summary
