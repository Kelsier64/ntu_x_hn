"""Simulated OTP challenges. Codes are kept out of card and audit data."""

import sqlite3
from datetime import timedelta
from secrets import compare_digest, randbelow
from uuid import uuid4

from app import schemas as s
from app.cards.context import find_release
from app.cards.display import CANCEL
from app.core import bank, clock


def issue(conn: sqlite3.Connection, card: s.Card, *, release_hold: s.Hold | None = None) -> s.Card:
    row = conn.execute("SELECT customer_id FROM cards WHERE id = ? AND status = 'confirmed'", (card.id,)).fetchone()
    if row is None:
        raise LookupError("confirmed parent card not found")
    now = clock.now(conn)
    release = release_hold.release if release_hold else None
    verify = s.Card(
        id=uuid4().hex, kind="verify", title="請完成安全驗證", body="輸入驗證碼後，銀行會再確認並辦理。",
        status="proposed", created_at=now, expires_at=now + timedelta(minutes=5),
        proposal=card.proposal, proposal_version=card.proposal_version, hold_id=card.hold_id,
        options=[CANCEL], allow_free_text=False, required=True, guard=card.guard,
        data={"hint": "請在 5 分鐘內輸入模擬驗證碼。"},
    )
    bank.save_card(conn, row["customer_id"], verify)
    conn.execute(
        "INSERT INTO card_otp VALUES (?, ?, ?, ?, ?)",
        (verify.id, card.id, f"{randbelow(1_000_000):06}", release_hold.id if release_hold else None,
         clock.timestamp(release.released_at) if release else None),
    )
    return verify


def active_challenge(conn, card_id, now):
    row = conn.execute(
        "SELECT otp.*, c.customer_id FROM card_otp otp JOIN cards c ON c.id = otp.card_id WHERE otp.card_id = ?",
        (card_id,),
    ).fetchone()
    if row is None:
        return None
    verify = bank.get_card(conn, card_id)
    parent = bank.get_card(conn, row["parent_id"])
    if (verify and parent and verify.kind == "verify" and verify.status == "proposed"
            and verify.expires_at is not None and now < verify.expires_at
            and parent.kind == "confirm" and parent.status == "confirmed"
            and verify.proposal_version == parent.proposal_version):
        if row["release_at"] and find_release(
            conn, row["customer_id"], parent.proposal_version, now,
            reservation=(row["release_hold_id"], row["release_at"]),
        ) is None:
            return None
        return dict(row) | {"expires_at": verify.expires_at.isoformat()}
    return None


def check(conn: sqlite3.Connection, card_id: str, code: str, *, now=None) -> bool:
    challenge = active_challenge(conn, card_id, now or clock.now(conn))
    return challenge is not None and compare_digest(challenge["code"], code)
