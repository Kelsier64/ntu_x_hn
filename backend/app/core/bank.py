"""Banking operations. Callers own authorization and the guard/confirm workflow.

Bank rows are sqlite3.Row objects. Shared guard and workflow types round-trip
through their Pydantic models. All writes participate in the caller's transaction.
"""

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from app import schemas
from app.core.clock import TAIPEI, timestamp
from app.core.db import atomic

Channel = Literal["App", "MCP"]


def get_customer(conn: sqlite3.Connection, customer_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()


def list_customers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM customers ORDER BY id").fetchall()


def set_trusted_contact(
    conn: sqlite3.Connection, customer_id: str, contact: schemas.TrustedContactProposal | None
) -> None:
    value = contact.model_dump_json() if contact else None
    with atomic(conn):
        customer = get_customer(conn, customer_id)
        if customer is None:
            raise LookupError("customer not found")
        if customer["trusted_contact"] != value:
            conn.execute("DELETE FROM contact_notifications WHERE customer_id = ?", (customer_id,))
            conn.execute("DELETE FROM stream_events WHERE channel = 'contact' AND recipient = ?", (customer_id,))
            conn.execute("UPDATE customers SET trusted_contact = ? WHERE id = ?", (value, customer_id))


def get_account(conn: sqlite3.Connection, customer_id: str, account_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM accounts WHERE customer_id = ? AND id = ?", (customer_id, account_id)
    ).fetchone()


def list_accounts(conn: sqlite3.Connection, customer_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM accounts WHERE customer_id = ? ORDER BY is_primary DESC, id", (customer_id,)
    ).fetchall()


def get_balance(conn: sqlite3.Connection, customer_id: str, account_id: str) -> int:
    account = get_account(conn, customer_id, account_id)
    if account is None:
        raise LookupError("account not found")
    return account["balance"]


def list_transactions(
    conn: sqlite3.Connection, customer_id: str, *, account_id: str | None = None,
    since: datetime | None = None, limit: int | None = None,
) -> list[sqlite3.Row]:
    accounts = "SELECT id FROM accounts WHERE customer_id = ?"
    params: list = [customer_id]
    if account_id is not None:
        accounts += " AND id = ?"
        params.append(account_id)
    query = f"""
        WITH owned AS ({accounts})
        SELECT * FROM transactions
        WHERE (from_account_id IN owned OR to_account_id IN owned)
    """
    if since is not None:
        query += " AND at >= ?"
        params.append(timestamp(since))
    query += " ORDER BY at DESC, id"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return conn.execute(query, params).fetchall()


def get_payee(conn: sqlite3.Connection, customer_id: str, payee_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM payees WHERE customer_id = ? AND id = ?", (customer_id, payee_id)
    ).fetchone()


def list_payees(conn: sqlite3.Connection, customer_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM payees WHERE customer_id = ? ORDER BY added_at, id", (customer_id,)
    ).fetchall()


def add_payee(
    conn: sqlite3.Connection, customer_id: str, bank_code: str, account_no: str,
    nickname: str, added_at: datetime, *, payee_id: str | None = None,
) -> sqlite3.Row:
    payee_id = payee_id or uuid4().hex
    with atomic(conn):
        payee = conn.execute(
            """
            INSERT INTO payees (id, customer_id, bank_code, account_no, verified_name,
                                holder_type, nickname, added_at, effective_at)
            SELECT ?, ?, d.bank_code, d.account_no, d.verified_name,
                   CASE WHEN d.holder_type = 'self' AND a.customer_id <> ?
                        THEN 'individual' ELSE d.holder_type END,
                   ?, ?, ?
            FROM account_directory d
            LEFT JOIN accounts a ON a.bank_code = d.bank_code AND a.account_no = d.account_no
            WHERE d.bank_code = ? AND d.account_no = ?
            RETURNING *
            """,
            (payee_id, customer_id, customer_id, nickname, timestamp(added_at),
             timestamp(added_at.astimezone(TAIPEI) + timedelta(days=1)), bank_code, account_no),
        ).fetchone()
        if payee is None:
            raise LookupError("account is absent from the verified directory")
        _record_event(conn, customer_id, "payee_added", added_at,
                      {"payee_id": payee_id, "payee_key": payee["payee_key"]})
        return payee


def get_watchlist(conn: sqlite3.Connection, payee_key: str) -> Literal["none", "suspicious", "formal_alert"]:
    row = conn.execute("SELECT status FROM watchlist WHERE payee_key = ?", (payee_key,)).fetchone()
    return row["status"] if row else "none"


def get_institution(conn: sqlite3.Connection, payee_key: str) -> str | None:
    row = conn.execute("SELECT name FROM institution_registry WHERE payee_key = ?", (payee_key,)).fetchone()
    return row["name"] if row else None


def payee_facts(conn: sqlite3.Connection, customer_id: str, payee_id: str) -> schemas.PayeeFacts:
    payee = get_payee(conn, customer_id, payee_id)
    if payee is None:
        raise LookupError("payee not found")
    payee_key = payee["payee_key"]
    count, first_at = conn.execute(
        """
        SELECT COUNT(*), MIN(t.at) FROM transactions t JOIN accounts a ON a.id = t.from_account_id
        WHERE a.customer_id = ? AND t.payee_key = ? AND t.kind = 'transfer' AND t.status = 'completed'
        """, (customer_id, payee_key),
    ).fetchone()
    return schemas.PayeeFacts(
        payee_id=payee_id, payee_key=payee_key, added_at=payee["added_at"],
        effective_at=payee["effective_at"], verified_name=payee["verified_name"],
        holder_type=payee["holder_type"], prior_transfers=count, first_transfer_at=first_at,
        watchlist=get_watchlist(conn, payee_key), institution=get_institution(conn, payee_key),
    )


def change_daily_limit(
    conn: sqlite3.Connection, customer_id: str, account_id: str, new_daily_limit: int, at: datetime
) -> None:
    if type(new_daily_limit) is not int or new_daily_limit <= 0:
        raise ValueError("daily limit must be a positive whole amount")
    with atomic(conn):
        account = get_account(conn, customer_id, account_id)
        if account is None:
            raise LookupError("account not found")
        previous = account["daily_limit"]
        conn.execute("UPDATE accounts SET daily_limit = ? WHERE id = ?", (new_daily_limit, account_id))
        if new_daily_limit > previous:
            _record_event(conn, customer_id, "limit_raised", at, {
                "account_id": account_id, "old_daily_limit": previous, "new_daily_limit": new_daily_limit,
            })


def customer_profile(
    conn: sqlite3.Connection, customer_id: str, now: datetime, *, account_id: str | None = None,
) -> schemas.CustomerProfile:
    """Use pre-window transfers for R02 and all completed transfers for the daily norm."""
    customer = get_customer(conn, customer_id)
    accounts = list_accounts(conn, customer_id) if account_id is None else [get_account(conn, customer_id, account_id)]
    if customer is None or not accounts or accounts[0] is None:
        raise LookupError("customer or account not found")
    window_start, as_of = _last_24h(now)
    first_at = conn.execute(
        """
        WITH owned AS (SELECT id FROM accounts WHERE customer_id = ?)
        SELECT MIN(at) FROM transactions WHERE status = 'completed' AND at <= ?
          AND (from_account_id IN owned OR to_account_id IN owned)
        """, (customer_id, as_of),
    ).fetchone()[0]
    maximum, count, days = conn.execute(
        """
        SELECT COALESCE(MAX(CASE WHEN t.at < ? THEN t.amount END), 0),
               COUNT(*), COUNT(DISTINCT substr(t.at, 1, 10))
        FROM transactions t JOIN accounts a ON a.id = t.from_account_id
        WHERE a.customer_id = ? AND t.kind = 'transfer' AND t.status = 'completed' AND t.at <= ?
        """, (window_start, customer_id, as_of),
    ).fetchone()
    history_days = (now - datetime.fromisoformat(first_at)).days if first_at else 0
    return schemas.CustomerProfile(
        customer_id=customer_id, name=customer["name"], history_days=history_days,
        max_single_transfer=maximum, usual_daily_transfers=count / days if days else 0.0,
        daily_limit=accounts[0]["daily_limit"],
    )


def transfers_to_payee_24h(conn: sqlite3.Connection, customer_id: str, payee_key: str, now: datetime) -> int:
    start, end = _last_24h(now)
    return conn.execute(
        """
        SELECT COALESCE(SUM(t.amount), 0) FROM transactions t JOIN accounts a ON a.id = t.from_account_id
        WHERE a.customer_id = ? AND t.kind = 'transfer' AND t.status = 'completed'
          AND t.payee_key = ? AND t.at BETWEEN ? AND ?
        """, (customer_id, payee_key, start, end),
    ).fetchone()[0]


def transfers_count_24h(conn: sqlite3.Connection, customer_id: str, now: datetime) -> int:
    start, end = _last_24h(now)
    return conn.execute(
        """
        SELECT COUNT(*) FROM transactions t JOIN accounts a ON a.id = t.from_account_id
        WHERE a.customer_id = ? AND t.kind = 'transfer' AND t.status = 'completed' AND t.at BETWEEN ? AND ?
        """, (customer_id, start, end),
    ).fetchone()[0]


def _last_24h(now: datetime) -> tuple[str, str]:
    end = timestamp(now)
    return timestamp(now.astimezone(TAIPEI) - timedelta(hours=24)), end


def transferred_today(conn: sqlite3.Connection, account_id: str, now: datetime) -> int:
    end = timestamp(now)
    start = timestamp(now.astimezone(TAIPEI).replace(hour=0, minute=0, second=0, microsecond=0))
    return conn.execute(
        """
        SELECT COALESCE(SUM(amount), 0) FROM transactions
        WHERE from_account_id = ? AND kind = 'transfer' AND status = 'completed' AND at BETWEEN ? AND ?
        """, (account_id, start, end),
    ).fetchone()[0]


def transfer(
    conn: sqlite3.Connection, customer_id: str, from_account_id: str, payee_id: str,
    amount: int, at: datetime, *, memo: str | None = None, channel: Channel = "App",
) -> str:
    """Post a confirmed transfer and its event as one ledger operation."""
    if type(amount) is not int or amount <= 0:
        raise ValueError("amount must be a positive whole number")
    transaction_id = uuid4().hex
    posted_at = timestamp(at)
    with atomic(conn):
        source = get_account(conn, customer_id, from_account_id)
        payee = get_payee(conn, customer_id, payee_id)
        if source is None or payee is None:
            raise LookupError("source account or payee not found")
        if posted_at < payee["effective_at"]:
            raise ValueError("payee is not yet effective")
        if amount + transferred_today(conn, from_account_id, at) > source["daily_limit"]:
            raise ValueError("transfer exceeds the daily limit")
        destination = conn.execute(
            "SELECT id FROM accounts WHERE bank_code = ? AND account_no = ?",
            (payee["bank_code"], payee["account_no"]),
        ).fetchone()
        to_account_id = destination["id"] if destination else None
        if to_account_id == from_account_id:
            raise ValueError("source and destination must be different accounts")
        _debit(conn, from_account_id, amount)
        if to_account_id is not None:
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, to_account_id))
        conn.execute(
            """
            INSERT INTO transactions (id, from_account_id, to_account_id, payee_key, amount, at,
                                      status, kind, channel, memo)
            VALUES (?, ?, ?, ?, ?, ?, 'completed', 'transfer', ?, ?)
            """, (transaction_id, from_account_id, to_account_id, payee["payee_key"],
                  amount, posted_at, channel, memo),
        )
        _record_event(conn, customer_id, "transfer", at, {
            "transaction_id": transaction_id, "account_id": from_account_id, "amount": amount,
            "payee_key": payee["payee_key"], "payee_id": payee_id,
            "new_payee": posted_at < timestamp(datetime.fromisoformat(payee["added_at"]) + timedelta(hours=72)),
        })
    return transaction_id


def _debit(conn: sqlite3.Connection, account_id: str, amount: int) -> None:
    result = conn.execute(
        "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?", (amount, account_id, amount)
    )
    if result.rowcount == 0:
        raise ValueError("insufficient balance")


def get_bill(conn: sqlite3.Connection, customer_id: str, bill_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bills WHERE customer_id = ? AND id = ?", (customer_id, bill_id)).fetchone()


def list_bills(conn: sqlite3.Connection, customer_id: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM bills WHERE customer_id = ? ORDER BY due_at, id", (customer_id,)).fetchall()


def pay_bill(
    conn: sqlite3.Connection, customer_id: str, bill_id: str, from_account_id: str,
    at: datetime, *, channel: Channel = "App",
) -> str:
    transaction_id = uuid4().hex
    with atomic(conn):
        bill = get_bill(conn, customer_id, bill_id)
        if bill is None or get_account(conn, customer_id, from_account_id) is None:
            raise LookupError("bill or source account not found")
        if bill["transaction_id"] is not None:
            raise ValueError("bill is already paid")
        _debit(conn, from_account_id, bill["amount"])
        conn.execute(
            """
            INSERT INTO transactions (id, from_account_id, amount, at, status, kind, channel, memo)
            VALUES (?, ?, ?, ?, 'completed', 'bill_payment', ?, ?)
            """, (transaction_id, from_account_id, bill["amount"], timestamp(at), channel, bill["kind"]),
        )
        conn.execute("UPDATE bills SET transaction_id = ? WHERE id = ?", (transaction_id, bill_id))
        _record_event(conn, customer_id, "bill_paid", at, {"bill_id": bill_id, "transaction_id": transaction_id})
    return transaction_id


def add_event(conn: sqlite3.Connection, event: schemas.Event) -> None:
    conn.execute(
        "INSERT INTO events (id, customer_id, type, at, data) VALUES (?, ?, ?, ?, ?)",
        (event.id, event.customer_id, event.type, timestamp(event.at),
         json.dumps(event.model_dump(mode="json", include={"data"})["data"])),
    )


def _record_event(
    conn: sqlite3.Connection, customer_id: str, event_type: str, at: datetime, data: dict,
) -> None:
    add_event(conn, schemas.Event(id=uuid4().hex, customer_id=customer_id, type=event_type, at=at, data=data))


def list_events(conn: sqlite3.Connection, customer_id: str, since: datetime) -> list[schemas.Event]:
    rows = conn.execute(
        "SELECT * FROM events WHERE customer_id = ? AND at >= ? ORDER BY at, rowid",
        (customer_id, timestamp(since)),
    )
    return [schemas.Event.model_validate(dict(row) | {"data": json.loads(row["data"])}) for row in rows]


def _save_record(
    conn: sqlite3.Connection, table: str, record_id: str, customer_id: str,
    status: str, payee_key: str | None, model: BaseModel, *, expected_status: str | None = None,
) -> bool:
    # Table names are fixed by the public wrappers below.
    data = model.model_dump_json()
    if expected_status is not None:
        result = conn.execute(
            f"UPDATE {table} SET status = ?, payee_key = ?, data = ? "
            "WHERE id = ? AND customer_id = ? AND status = ?",
            (status, payee_key, data, record_id, customer_id, expected_status),
        )
        return result.rowcount == 1
    result = conn.execute(
        f"INSERT INTO {table} (id, customer_id, status, payee_key, data) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (id) DO UPDATE SET status = excluded.status, payee_key = excluded.payee_key, "
        f"data = excluded.data WHERE {table}.customer_id = excluded.customer_id",
        (record_id, customer_id, status, payee_key, data),
    )
    if result.rowcount == 0:
        raise ValueError("record ID belongs to a different customer")
    return True


def _get_record[Model: BaseModel](
    conn: sqlite3.Connection, table: str, model: type[Model], record_id: str, customer_id: str | None,
) -> Model | None:
    row = conn.execute(
        f"SELECT data FROM {table} WHERE id = ? AND (? IS NULL OR customer_id = ?)",
        (record_id, customer_id, customer_id),
    ).fetchone()
    return model.model_validate_json(row["data"]) if row else None


def _list_records[Model: BaseModel](
    conn: sqlite3.Connection, table: str, model: type[Model], *,
    customer_id: str | None, statuses: tuple[str, ...], payee_key: str | None,
) -> list[Model]:
    query = f"SELECT data FROM {table} WHERE 1 = 1"
    params: list[str] = []
    if customer_id is not None:
        query += " AND customer_id = ?"
        params.append(customer_id)
    if statuses:
        query += " AND status IN (" + ", ".join("?" for _ in statuses) + ")"
        params.extend(statuses)
    if payee_key is not None:
        query += " AND payee_key = ?"
        params.append(payee_key)
    return [model.model_validate_json(row["data"]) for row in conn.execute(query + " ORDER BY rowid", params)]


def _proposal_payee_key(
    conn: sqlite3.Connection, customer_id: str, proposal: schemas.Proposal | None,
) -> str | None:
    if isinstance(proposal, (schemas.TransferProposal, schemas.PredeclareProposal)):
        payee = get_payee(conn, customer_id, proposal.payee_id)
        return payee["payee_key"] if payee else None
    if isinstance(proposal, schemas.AddPayeeProposal):
        return proposal.bank_code + proposal.account_no
    return None


def save_card(
    conn: sqlite3.Connection, customer_id: str, card: schemas.Card, *,
    payee_key: str | None = None, expected_status: schemas.CardStatus | None = None,
) -> bool:
    key = payee_key if payee_key is not None else _proposal_payee_key(conn, customer_id, card.proposal)
    return _save_record(conn, "cards", card.id, customer_id, card.status, key, card, expected_status=expected_status)


def get_card(conn: sqlite3.Connection, card_id: str, *, customer_id: str | None = None) -> schemas.Card | None:
    return _get_record(conn, "cards", schemas.Card, card_id, customer_id)


def list_cards(
    conn: sqlite3.Connection, customer_id: str, *, status: schemas.CardStatus | None = None,
    payee_key: str | None = None,
) -> list[schemas.Card]:
    return _list_records(conn, "cards", schemas.Card, customer_id=customer_id,
                         statuses=(status,) if status else (), payee_key=payee_key)


def save_hold(conn: sqlite3.Connection, hold: schemas.Hold) -> None:
    _save_record(conn, "holds", hold.id, hold.customer_id, hold.status, hold.payee_key, hold)


def get_hold(conn: sqlite3.Connection, hold_id: str, *, customer_id: str | None = None) -> schemas.Hold | None:
    return _get_record(conn, "holds", schemas.Hold, hold_id, customer_id)


def list_open_holds(
    conn: sqlite3.Connection, customer_id: str, *, payee_key: str | None = None,
) -> list[schemas.Hold]:
    return _list_records(conn, "holds", schemas.Hold, customer_id=customer_id,
                         statuses=("open", "escalated"), payee_key=payee_key)


def save_case(conn: sqlite3.Connection, case: schemas.Case, *, payee_key: str | None = None) -> None:
    key = payee_key if payee_key is not None else _proposal_payee_key(conn, case.customer_id, case.proposal)
    _save_record(conn, "cases", case.id, case.customer_id, case.status, key, case)


def get_case(conn: sqlite3.Connection, case_id: str, *, customer_id: str | None = None) -> schemas.Case | None:
    return _get_record(conn, "cases", schemas.Case, case_id, customer_id)


def list_cases(
    conn: sqlite3.Connection, *, customer_id: str | None = None, status: str | None = None,
    payee_key: str | None = None,
) -> list[schemas.Case]:
    return _list_records(conn, "cases", schemas.Case, customer_id=customer_id,
                         statuses=(status,) if status else (), payee_key=payee_key)


def append_audit(
    conn: sqlite3.Connection, customer_id: str, actor: schemas.Actor, action: str, at: datetime, *, data: dict,
) -> None:
    conn.execute(
        "INSERT INTO audit_log (customer_id, actor, action, at, data) VALUES (?, ?, ?, ?, ?)",
        (customer_id, actor, action, timestamp(at), json.dumps(data)),
    )


def add_predeclaration(conn: sqlite3.Connection, customer_id: str, declaration: schemas.Predeclaration) -> None:
    with atomic(conn):
        conn.execute(
            "INSERT INTO predeclarations (customer_id, payee_key, amount, declared_at) VALUES (?, ?, ?, ?)",
            (customer_id, declaration.payee_key, declaration.amount, timestamp(declaration.declared_at)),
        )
        _record_event(conn, customer_id, "predeclared", declaration.declared_at,
                      {"payee_key": declaration.payee_key, "amount": declaration.amount})


def list_predeclarations(conn: sqlite3.Connection, customer_id: str) -> list[schemas.Predeclaration]:
    rows = conn.execute(
        "SELECT payee_key, amount, declared_at FROM predeclarations WHERE customer_id = ? ORDER BY declared_at, id",
        (customer_id,),
    )
    return [schemas.Predeclaration.model_validate(dict(row)) for row in rows]


def add_message(conn: sqlite3.Connection, customer_id: str, message: schemas.ConversationMessage) -> None:
    conn.execute(
        "INSERT INTO conversation_messages (customer_id, id, role, text, at) VALUES (?, ?, ?, ?, ?)",
        (customer_id, message.id, message.role, message.text, timestamp(message.at)),
    )


def list_messages(conn: sqlite3.Connection, customer_id: str) -> list[schemas.ConversationMessage]:
    rows = conn.execute(
        "SELECT id, role, text, at FROM conversation_messages WHERE customer_id = ? ORDER BY at, rowid",
        (customer_id,),
    )
    return [schemas.ConversationMessage.model_validate(dict(row)) for row in rows]
