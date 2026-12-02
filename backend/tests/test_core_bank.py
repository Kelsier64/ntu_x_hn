import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app import schemas
from app.core import bank, clock, db, seed

ELDER = seed.ELDER_CUSTOMER_ID
ACCOUNT = seed.ELDER_ACCOUNT_ID
LANDLORD = seed.LANDLORD_PAYEE_ID
DEMO_TIME = datetime(2026, 12, 4, 14, tzinfo=clock.TAIPEI)


@pytest.fixture
def wall_clock(monkeypatch):
    wall = Mock(wraps=datetime)
    wall.now.return_value = datetime(2026, 12, 2, 2, 7, 9, 123456, tzinfo=clock.TAIPEI)
    monkeypatch.setattr(clock, "datetime", wall)
    return wall


@pytest.fixture
def conn(monkeypatch, tmp_path, wall_clock):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "bank" / "demo.sqlite3"))
    with closing(db.connect()) as connection:
        seed.reset(connection, "baseline")
        yield connection


@pytest.mark.parametrize("scenario", ["baseline", "scam", "car"])
def test_core_each_scenario_loads_unstaged_demo(conn, scenario):
    seed.reset(conn, scenario)
    customers = bank.list_customers(conn)
    assert len(customers) == 5
    for customer in customers:
        transactions = bank.list_transactions(conn, customer["id"])
        for kind in ("salary", "transfer", "bill_payment", "purchase"):
            assert {row["at"][5:7] for row in transactions if row["kind"] == kind} == {"09", "10", "11"}
    state = conn.execute("SELECT * FROM demo_state").fetchone()
    assert (state["scenario"], state["cooldown_seconds"]) == (scenario, 60)
    assert clock.now(conn) == DEMO_TIME
    assert bank.get_balance(conn, ELDER, ACCOUNT) >= 515_000
    assert bank.get_account(conn, ELDER, ACCOUNT)["daily_limit"] == 100_000
    assert conn.execute("SELECT count(*) FROM account_directory").fetchone()[0] == 8
    assert {row["account_no"] for row in bank.list_payees(conn, ELDER)} == {
        seed.LANDLORD_ACCOUNT_NO, seed.OWN_ACCOUNT_NO,
    }
    assert bank.list_events(conn, ELDER, DEMO_TIME - timedelta(days=7)) == []


def test_core_reset_twice_reproduces_all_rows_and_restores_clock(conn):
    seed.reset(conn, "scam")
    original = list(conn.iterdump())
    clock.advance(conn, 1440)
    clock.set_cooldown_seconds(conn, 15)
    bank.add_payee(conn, ELDER, seed.BANK_CODE, seed.SCAM_ACCOUNT_NO, "裝潢公司", DEMO_TIME)
    bank.append_audit(conn, ELDER, "customer", "propose", DEMO_TIME, data={"kind": "transfer"})
    bank.add_message(conn, ELDER, schemas.ConversationMessage(id="m1", role="customer", text="房租", at=DEMO_TIME))
    seed.reset(conn, "scam")
    assert list(conn.iterdump()) == original
    assert clock.get_cooldown_seconds(conn) == 60
    assert clock.now(conn) == DEMO_TIME


def test_core_elder_profile_has_ninety_days_and_maximum_transfer_of_50000(conn):
    customer = bank.get_customer(conn, ELDER)
    profile = bank.customer_profile(conn, ELDER, DEMO_TIME)
    assert customer["elder_mode"] == 1
    assert profile.history_days >= 90
    assert profile.max_single_transfer == 50_000
    assert 500_000 > 3 * profile.max_single_transfer
    assert profile.daily_limit == 100_000
    assert profile.usual_daily_transfers == 1


def test_core_rent_payee_has_three_matching_monthly_payments(conn):
    landlord = bank.payee_facts(conn, ELDER, LANDLORD)
    rent = [row for row in bank.list_transactions(conn, ELDER) if row["payee_key"] == landlord.payee_key]
    assert landlord.effective_at < DEMO_TIME
    assert landlord.prior_transfers == 3
    assert DEMO_TIME - landlord.first_transfer_at >= timedelta(days=30)
    assert {row["amount"] for row in rent} == {15_000}
    assert {datetime.fromisoformat(row["at"]).month for row in rent} == {9, 10, 11}


@pytest.mark.parametrize("number", [seed.SCAM_ACCOUNT_NO, seed.CAR_ACCOUNT_NO])
def test_core_add_payee_fills_verified_name_and_holder_type_from_directory(conn, number):
    row = bank.add_payee(conn, ELDER, seed.BANK_CODE, number, "裝潢公司", DEMO_TIME)
    directory = conn.execute(
        "SELECT * FROM account_directory WHERE bank_code = ? AND account_no = ?", (seed.BANK_CODE, number)
    ).fetchone()
    assert row["verified_name"] == directory["verified_name"] != row["nickname"]
    assert row["holder_type"] == directory["holder_type"] == "individual"
    assert row["payee_key"] == seed.BANK_CODE + number
    with pytest.raises(LookupError, match="verified directory"):
        bank.add_payee(conn, ELDER, seed.BANK_CODE, "missing", "公司", DEMO_TIME)
    assert len(bank.list_events(conn, ELDER, DEMO_TIME)) == 1


def test_core_clock_advance_makes_payee_effective_after_one_day(conn, wall_clock):
    started = clock.now(conn)
    assert started == DEMO_TIME
    payee = bank.add_payee(conn, ELDER, seed.BANK_CODE, seed.CAR_ACCOUNT_NO, "車主", started)
    facts = bank.payee_facts(conn, ELDER, payee["id"])
    assert facts.effective_at == started + timedelta(days=1)
    with pytest.raises(ValueError, match="not yet effective"):
        bank.transfer(conn, ELDER, ACCOUNT, payee["id"], 10, facts.effective_at - timedelta(microseconds=1))
    elapsed = timedelta(seconds=12, microseconds=345678)
    wall_clock.now.return_value += elapsed
    assert clock.now(conn) == started + elapsed
    advanced = clock.advance(conn, 1440)
    assert advanced == facts.effective_at + elapsed
    bank.transfer(conn, ELDER, ACCOUNT, payee["id"], 10, advanced)
    clock.reset_clock(conn)
    assert clock.now(conn) == DEMO_TIME


@pytest.mark.parametrize("scenario, number", [("scam", seed.SCAM_ACCOUNT_NO), ("car", seed.CAR_ACCOUNT_NO)])
def test_core_demo_transfer_has_r03_events_within_24_hours(conn, wall_clock, scenario, number):
    seed.reset(conn, scenario)
    initial = bank.get_balance(conn, ELDER, ACCOUNT)
    added_at = clock.now(conn)
    payee = bank.add_payee(conn, ELDER, seed.BANK_CODE, number, "收款人", added_at)
    wall_clock.now.return_value += timedelta(seconds=30)
    limit_at = clock.advance(conn, 1440)
    facts = bank.payee_facts(conn, ELDER, payee["id"])
    assert facts.effective_at == added_at + timedelta(days=1) < limit_at
    assert facts.holder_type == "individual"
    assert facts.prior_transfers == 0
    assert bank.customer_profile(conn, ELDER, limit_at).daily_limit == 100_000
    bank.change_daily_limit(conn, ELDER, ACCOUNT, 500_000, limit_at)
    wall_clock.now.return_value += timedelta(seconds=30)
    transfer_at = clock.now(conn)
    assert transfer_at.hour == 14
    transaction_id = bank.transfer(conn, ELDER, ACCOUNT, payee["id"], 500_000, transfer_at)
    assert bank.get_balance(conn, ELDER, ACCOUNT) == initial - 500_000
    since = transfer_at - timedelta(hours=24)
    raised, sent = bank.list_events(conn, ELDER, since)
    assert [(event.type, event.at) for event in (raised, sent)] == [("limit_raised", limit_at), ("transfer", transfer_at)]
    assert sent.data["new_payee"] is True
    assert sent.data["payee_key"] == facts.payee_key
    assert sent.data["transaction_id"] == transaction_id


def test_core_event_window_keeps_exact_day_boundary_and_excludes_older_events(conn):
    bank.change_daily_limit(conn, ELDER, ACCOUNT, 500_000, DEMO_TIME)
    bank.add_payee(conn, ELDER, seed.BANK_CODE, seed.CAR_ACCOUNT_NO, "車主", DEMO_TIME)
    assert [event.type for event in bank.list_events(conn, ELDER, DEMO_TIME)] == ["limit_raised", "payee_added"]
    assert bank.list_events(conn, ELDER, DEMO_TIME + timedelta(microseconds=1)) == []


def test_core_watchlist_and_registry_lookup(conn):
    assert bank.get_watchlist(conn, seed.BANK_CODE + seed.SUSPICIOUS_ACCOUNT_NO) == "suspicious"
    assert bank.get_watchlist(conn, seed.BANK_CODE + seed.FORMAL_ALERT_ACCOUNT_NO) == "formal_alert"
    assert bank.get_watchlist(conn, seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO) == "none"
    assert bank.get_institution(conn, seed.BANK_CODE + seed.SCHOOL_ACCOUNT_NO) == "禾光實驗學校"
    assert bank.get_institution(conn, seed.BANK_CODE + seed.HOSPITAL_ACCOUNT_NO) == "晴渡醫院"
    assert bank.get_institution(conn, seed.BANK_CODE + seed.SCAM_ACCOUNT_NO) is None


def test_core_confirm_caller_sees_transfer_and_daily_total_before_commit(conn):
    before = bank.get_balance(conn, ELDER, ACCOUNT)
    conn.execute("BEGIN IMMEDIATE")
    transaction_id = bank.transfer(conn, ELDER, ACCOUNT, LANDLORD, 90_000, DEMO_TIME)
    assert bank.get_balance(conn, ELDER, ACCOUNT) == before - 90_000
    after_first = DEMO_TIME.astimezone(timezone.utc) + timedelta(seconds=1)
    assert bank.transferred_today(conn, ACCOUNT, after_first) == 90_000
    assert bank.transfers_count_24h(conn, ELDER, after_first) == 1
    assert bank.transfers_to_payee_24h(conn, ELDER, seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO, after_first) == 90_000
    assert bank.list_transactions(conn, ELDER, limit=1)[0]["id"] == transaction_id
    with pytest.raises(ValueError, match="daily limit"):
        bank.transfer(conn, ELDER, ACCOUNT, LANDLORD, 11_000, after_first)
    with closing(db.connect()) as other:
        assert bank.get_balance(other, ELDER, ACCOUNT) == before
    conn.rollback()
    assert bank.get_balance(conn, ELDER, ACCOUNT) == before
    assert bank.list_events(conn, ELDER, DEMO_TIME) == []


def test_core_bill_payment_is_atomic_and_cannot_be_paid_twice(conn):
    before = bank.get_balance(conn, ELDER, ACCOUNT)
    bill = bank.list_bills(conn, ELDER)[0]
    with pytest.raises(sqlite3.IntegrityError):
        bank.pay_bill(conn, ELDER, bill["id"], ACCOUNT, DEMO_TIME, channel="invalid")
    assert bank.get_balance(conn, ELDER, ACCOUNT) == before
    assert bank.get_bill(conn, ELDER, bill["id"])["transaction_id"] is None
    transaction_id = bank.pay_bill(conn, ELDER, bill["id"], ACCOUNT, DEMO_TIME)
    assert bank.get_bill(conn, ELDER, bill["id"])["transaction_id"] == transaction_id
    assert bank.get_balance(conn, ELDER, ACCOUNT) == before - bill["amount"]
    with pytest.raises(ValueError, match="already paid"):
        bank.pay_bill(conn, ELDER, bill["id"], ACCOUNT, DEMO_TIME)
    assert [event.type for event in bank.list_events(conn, ELDER, DEMO_TIME)] == ["bill_paid"]


def test_core_workflow_records_round_trip_and_card_transition_checks_owner_and_status(conn):
    proposal = schemas.TransferProposal(from_account_id=ACCOUNT, payee_id=LANDLORD, amount=15_000)
    card = schemas.Card(id="card-1", kind="confirm", title="確認", body="房租", status="proposed",
                        created_at=DEMO_TIME, proposal=proposal, proposal_version="v1")
    key = seed.BANK_CODE + seed.LANDLORD_ACCOUNT_NO
    hold = schemas.Hold(id="hold-1", customer_id=ELDER, payee_key=key, card_id=card.id, proposal_version="v1",
                        reasons=["R11"], release_policy="teller_only", status="escalated", created_at=DEMO_TIME)
    case = schemas.Case(id="case-1", customer_id=ELDER, customer_name="梁若芩", hold_ids=[hold.id], priority="high",
                        status="open", headline="款項暫緩", proposal=proposal, score=80, reasons=[], timeline=[],
                        created_at=DEMO_TIME, updated_at=DEMO_TIME)
    bank.save_card(conn, ELDER, card)
    bank.save_hold(conn, hold)
    bank.save_case(conn, case)
    assert bank.get_card(conn, card.id, customer_id=ELDER) == card
    assert bank.list_cards(conn, ELDER, status="proposed", payee_key=key) == [card]
    assert bank.get_hold(conn, hold.id) == hold
    assert bank.list_open_holds(conn, ELDER, payee_key=key) == [hold]
    assert bank.get_case(conn, case.id) == case
    assert bank.list_cases(conn, customer_id=ELDER, status="open", payee_key=key) == [case]
    confirmed = card.model_copy(update={"status": "confirmed"})
    assert not bank.save_card(conn, "demo-customer-2", confirmed, expected_status="proposed")
    assert bank.save_card(conn, ELDER, confirmed, expected_status="proposed")
    assert not bank.save_card(conn, ELDER, confirmed, expected_status="proposed")


def test_core_conversation_and_predeclaration_stay_customer_scoped(conn):
    message = schemas.ConversationMessage(id="m1", role="customer", text="房租", at=DEMO_TIME)
    declaration = schemas.Predeclaration(payee_key=seed.BANK_CODE + seed.CAR_ACCOUNT_NO, amount=500_000,
                                         declared_at=DEMO_TIME)
    bank.add_message(conn, ELDER, message)
    bank.add_predeclaration(conn, ELDER, declaration)
    assert bank.list_messages(conn, ELDER) == [message]
    assert bank.list_messages(conn, "demo-customer-2") == []
    assert bank.list_predeclarations(conn, ELDER) == [declaration]
    assert bank.list_predeclarations(conn, "demo-customer-2") == []


def test_seed_stamps_watchlist_changes_at_demo_time_not_wall_time(monkeypatch, tmp_path):
    # SQL triggers stamp rows with wall time plus the demo offset; the clock must be set
    # before seeding, or a reset after 14:00 on 12/4 dates rows after the demo clock.
    from app.cards import storage

    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "bank" / "demo.sqlite3"))
    with storage.write():
        pass
    with closing(db.connect()) as connection:
        seed.reset(connection, "baseline")
        stamps = [row[0] for row in connection.execute("SELECT updated_at FROM card_watchlist_changes")]
    assert stamps
    assert all(abs(stamp - DEMO_TIME.timestamp()) < 120 for stamp in stamps)
