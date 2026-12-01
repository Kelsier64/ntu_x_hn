"""SQLite connections and transaction boundaries for the simulated bank."""

import os
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from app.config import project_path

SCHEMA = """
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    language TEXT NOT NULL,
    elder_mode INTEGER NOT NULL CHECK (elder_mode IN (0, 1)),
    trusted_contact TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    bank_code TEXT NOT NULL,
    account_no TEXT NOT NULL,
    balance INTEGER NOT NULL CHECK (balance >= 0),
    daily_limit INTEGER NOT NULL CHECK (daily_limit > 0),
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    UNIQUE (bank_code, account_no)
);
CREATE INDEX IF NOT EXISTS accounts_customer ON accounts(customer_id);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_primary ON accounts(customer_id) WHERE is_primary = 1;

CREATE TABLE IF NOT EXISTS account_directory (
    bank_code TEXT NOT NULL,
    account_no TEXT NOT NULL,
    verified_name TEXT NOT NULL,
    holder_type TEXT NOT NULL CHECK (holder_type IN ('self', 'individual', 'company', 'institution')),
    PRIMARY KEY (bank_code, account_no)
);

CREATE TABLE IF NOT EXISTS payees (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    bank_code TEXT NOT NULL,
    account_no TEXT NOT NULL,
    payee_key TEXT GENERATED ALWAYS AS (bank_code || account_no) STORED,
    verified_name TEXT NOT NULL,
    holder_type TEXT NOT NULL CHECK (holder_type IN ('self', 'individual', 'company', 'institution')),
    nickname TEXT NOT NULL,
    added_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    FOREIGN KEY (bank_code, account_no) REFERENCES account_directory(bank_code, account_no),
    UNIQUE (customer_id, payee_key)
);

CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY,
    from_account_id TEXT REFERENCES accounts(id),
    to_account_id TEXT REFERENCES accounts(id),
    payee_key TEXT,
    amount INTEGER NOT NULL CHECK (amount > 0),
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    kind TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('App', 'MCP')),
    memo TEXT,
    CHECK (from_account_id IS NOT NULL OR to_account_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS transactions_source_at ON transactions(from_account_id, at);
CREATE INDEX IF NOT EXISTS transactions_destination_at ON transactions(to_account_id, at);
CREATE INDEX IF NOT EXISTS transactions_payee_at ON transactions(payee_key, at);

CREATE TABLE IF NOT EXISTS bills (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    due_at TEXT NOT NULL,
    transaction_id TEXT UNIQUE REFERENCES transactions(id)
);
CREATE INDEX IF NOT EXISTS bills_customer ON bills(customer_id);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    type TEXT NOT NULL,
    at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_customer_at ON events(customer_id, at);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL,
    payee_key TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cards_customer_status ON cards(customer_id, status);
CREATE INDEX IF NOT EXISTS cards_customer_payee ON cards(customer_id, payee_key);

CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL,
    payee_key TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS holds_customer_status ON holds(customer_id, status);
CREATE INDEX IF NOT EXISTS holds_customer_payee ON holds(customer_id, payee_key);

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL,
    payee_key TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cases_customer_status ON cases(customer_id, status);
CREATE INDEX IF NOT EXISTS cases_customer_payee ON cases(customer_id, payee_key);
CREATE INDEX IF NOT EXISTS cases_status ON cases(status);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_customer_at ON audit_log(customer_id, at);

CREATE TABLE IF NOT EXISTS watchlist (
    payee_key TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('suspicious', 'formal_alert'))
);

CREATE TABLE IF NOT EXISTS institution_registry (
    payee_key TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS predeclarations (
    id INTEGER PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    payee_key TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    declared_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS predeclarations_customer_at ON predeclarations(customer_id, declared_at);

CREATE TABLE IF NOT EXISTS conversation_messages (
    customer_id TEXT NOT NULL REFERENCES customers(id),
    id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (customer_id, id)
);
CREATE INDEX IF NOT EXISTS messages_customer_at ON conversation_messages(customer_id, at);

CREATE TABLE IF NOT EXISTS demo_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    clock_offset_minutes REAL NOT NULL DEFAULT 0,
    cooldown_seconds INTEGER NOT NULL DEFAULT 60 CHECK (cooldown_seconds >= 0),
    scenario TEXT NOT NULL DEFAULT 'baseline' CHECK (scenario IN ('baseline', 'scam', 'car'))
);
INSERT OR IGNORE INTO demo_state (id) VALUES (1);

PRAGMA user_version = 1;
COMMIT;
"""


def connect() -> sqlite3.Connection:
    """Open the configured database. Callers may use explicit BEGIN IMMEDIATE."""
    path = project_path(os.getenv("SQLITE_PATH", ".cache/data/demo.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            conn.executescript(SCHEMA)
        if conn.execute("PRAGMA user_version").fetchone()[0] == 1:
            conn.executescript(CASE_WORKFLOW_SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


CASE_WORKFLOW_SCHEMA = """
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS teller_identities (
    id TEXT PRIMARY KEY
);
INSERT OR IGNORE INTO teller_identities VALUES ('1');

CREATE TABLE IF NOT EXISTS contact_notifications (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL UNIQUE REFERENCES cases(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    flagged_at TEXT
);
CREATE INDEX IF NOT EXISTS contact_notifications_owner ON contact_notifications(customer_id);

-- Record the same committed changes for all subscribers, including changes
-- made through chat, confirm, care answers, and the cooldown worker.
CREATE TABLE IF NOT EXISTS stream_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stream_events_recipient ON stream_events(channel, recipient, id);

CREATE TRIGGER IF NOT EXISTS stream_case_create AFTER INSERT ON cases
BEGIN
    INSERT INTO stream_events (channel, recipient, type, data)
    VALUES ('teller', '', 'case.created', NEW.data);
END;
CREATE TRIGGER IF NOT EXISTS stream_case_update AFTER UPDATE ON cases
WHEN OLD.data <> NEW.data
BEGIN
    INSERT INTO stream_events (channel, recipient, type, data)
    VALUES ('teller', '', 'case.updated', NEW.data);
END;
CREATE TRIGGER IF NOT EXISTS stream_contact_create AFTER INSERT ON contact_notifications
BEGIN
    INSERT INTO stream_events (channel, recipient, type, data)
    VALUES ('contact', NEW.customer_id, 'contact.notification', NEW.data);
END;
CREATE TRIGGER IF NOT EXISTS stream_hold_card_create AFTER INSERT ON cards
WHEN json_extract(NEW.data, '$.hold_id') IS NOT NULL
BEGIN
    INSERT INTO stream_events (channel, recipient, type, data)
    VALUES ('customer', NEW.customer_id, 'card.updated', NEW.data);
END;
CREATE TRIGGER IF NOT EXISTS stream_hold_card_update AFTER UPDATE ON cards
WHEN OLD.data <> NEW.data AND json_extract(NEW.data, '$.hold_id') IS NOT NULL
BEGIN
    INSERT INTO stream_events (channel, recipient, type, data)
    VALUES ('customer', NEW.customer_id, 'card.updated', NEW.data);
END;

PRAGMA user_version = 2;
COMMIT;
"""


@contextmanager
def atomic(conn: sqlite3.Connection):
    """Group writes while preserving the caller's transaction, if any."""
    savepoint = f"core_{uuid4().hex}"
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        yield
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except BaseException:
        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise
