"""Persistence owned by the card workflow, on the same connection as the ledger."""

from contextlib import closing, contextmanager

from app.core import db


_TABLES = (
    """CREATE TABLE IF NOT EXISTS card_inputs (
        card_id TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
        data TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS card_confirm_receipts (
        card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY (card_id, key)
    )""",
    """CREATE TABLE IF NOT EXISTS card_otp (
        card_id TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
        parent_id TEXT NOT NULL UNIQUE REFERENCES cards(id) ON DELETE CASCADE,
        code TEXT NOT NULL,
        release_hold_id TEXT REFERENCES holds(id) ON DELETE SET NULL,
        release_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS card_hold_payees (
        hold_id TEXT NOT NULL REFERENCES holds(id) ON DELETE CASCADE,
        payee_key TEXT NOT NULL,
        PRIMARY KEY (hold_id, payee_key)
    )""",
    """CREATE TABLE IF NOT EXISTS card_completed_releases (
        hold_id TEXT PRIMARY KEY REFERENCES holds(id) ON DELETE CASCADE,
        release_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS card_watchlist_changes (
        payee_key TEXT PRIMARY KEY REFERENCES watchlist(payee_key) ON DELETE CASCADE,
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS customer_uploads (
        id TEXT PRIMARY KEY,
        customer_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
        media_type TEXT NOT NULL,
        content BLOB NOT NULL
    )""",
)

_WATCHLIST_CHANGE = """
    INSERT INTO card_watchlist_changes VALUES (
        NEW.payee_key, (julianday('now') - 2440587.5) * 86400
                      + 60 * (SELECT clock_offset_minutes FROM demo_state WHERE id = 1)
    ) ON CONFLICT(payee_key) DO UPDATE SET updated_at = excluded.updated_at;
"""


def initialized(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'card_completed_releases'").fetchone() is not None


@contextmanager
def write():
    """Serialize state checks, workflow changes and ledger writes."""
    with closing(db.connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            for statement in _TABLES:
                conn.execute(statement)
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS card_watchlist_insert AFTER INSERT ON watchlist
                BEGIN {_WATCHLIST_CHANGE} END
            """)
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS card_watchlist_update AFTER UPDATE OF status ON watchlist
                WHEN OLD.status <> NEW.status BEGIN {_WATCHLIST_CHANGE} END
            """)
            yield conn
