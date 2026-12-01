"""Translate bank records into the guard's pure input model."""

import sqlite3
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel

from app import guard, schemas as s
from app.core import bank, clock

from . import storage

Stage = Literal["propose", "confirm", "reevaluate"]


class GuardInputs(BaseModel):
    """Used by proposal callers and by the answer flow when issuing a new card."""

    semantic: s.SemanticResult | None = None
    semantic_status: s.SemanticStatus = "not_run"
    answers: list[s.Answer] = []
    questionnaire_complete: bool = False
    message_ids: list[str] | None = None
    answer_next_ids: list[str] = []
    inherited_answer_count: int = 0


def proposal_version(customer_id: str, proposal: s.Proposal) -> str:
    return sha256(f"{customer_id}\0{guard.proposal_version(proposal)}".encode()).hexdigest()


def save_guard_inputs(conn: sqlite3.Connection, card_id: str, inputs: GuardInputs) -> None:
    conn.execute(
        "INSERT INTO card_inputs VALUES (?, ?) ON CONFLICT(card_id) DO UPDATE SET data = excluded.data",
        (card_id, inputs.model_dump_json()),
    )


def load_guard_inputs(conn: sqlite3.Connection, card_id: str) -> GuardInputs:
    if not storage.initialized(conn):
        return GuardInputs()
    row = conn.execute("SELECT data FROM card_inputs WHERE card_id = ?", (card_id,)).fetchone()
    return GuardInputs.model_validate_json(row["data"]) if row else GuardInputs()


def assessment_messages(conn, customer_id, inputs: GuardInputs) -> list[s.ConversationMessage]:
    messages = bank.list_messages(conn, customer_id)
    if inputs.message_ids is None:
        return messages
    ids = set(inputs.message_ids)
    return [message for message in messages if message.id in ids]


def source_account_id(proposal: s.Proposal) -> str | None:
    if isinstance(proposal, (s.TransferProposal, s.PayBillProposal)):
        return proposal.from_account_id
    if isinstance(proposal, s.ChangeLimitProposal):
        return proposal.account_id
    return None


def _recurring(conn, customer_id, payee_key, amount, now) -> bool:
    """R10: two consecutive prior months, within seven days of the payment's
    calendar day and within 10% of its amount, to the same verified account.
    """
    months = set()
    month_index = now.year * 12 + now.month
    for row in bank.list_transactions(conn, customer_id, since=now - timedelta(days=100)):
        if (row["kind"] != "transfer" or row["status"] != "completed"
                or row["payee_key"] != payee_key
                or abs(row["amount"] - amount) * 10 > amount
                or bank.get_account(conn, customer_id, row["from_account_id"]) is None):
            continue
        at = datetime.fromisoformat(row["at"]).astimezone(clock.TAIPEI)
        if at < now and abs(at.day - now.day) <= 7:
            months.add(at.year * 12 + at.month)
    return {month_index - 1, month_index - 2} <= months


def _has_new_events(conn, hold, now) -> bool:
    events = bank.list_events(conn, hold.customer_id, hold.created_at)
    if any(
        hold.created_at < event.at <= now
        and (
            event.type in ("limit_raised", "payee_added")
            or (event.type == "transfer" and event.data.get("new_payee") is True
                and event.data.get("payee_key") != hold.payee_key)
        )
        for event in events
    ):
        return True
    # Core emits a journey event only for a raise. The workflow audits decreases too.
    return conn.execute(
        """SELECT 1 FROM audit_log WHERE customer_id = ? AND action = 'limit_changed'
           AND at > ? AND at <= ? LIMIT 1""",
        (hold.customer_id, clock.timestamp(hold.created_at), clock.timestamp(now)),
    ).fetchone() is not None


def find_release(
    conn: sqlite3.Connection, customer_id: str, version: str, now: datetime, *,
    reservation: tuple[str, str] | None = None,
) -> s.Hold | None:
    """Find an owner-bound grant. A pending OTP may reuse only its own grant."""
    candidates = conn.execute(
        "SELECT data FROM holds WHERE customer_id = ? AND json_extract(data, '$.release.proposal_version') = ?",
        (customer_id, version),
    )
    eligible = []
    for row in candidates:
        hold = s.Hold.model_validate_json(row["data"])
        release = hold.release
        if release is None or not hold.created_at <= release.released_at <= now < release.expires_at:
            continue
        if hold.transaction_cancelled and any(
            event.type == "card_cancelled" and event.data.get("hold_id") == hold.id
            for event in bank.list_events(conn, customer_id, release.released_at)
        ):
            continue
        if reservation is None:
            if not release.used:
                eligible.append(hold)
        elif release.used and reservation == (hold.id, clock.timestamp(release.released_at)):
            eligible.append(hold)
    return max(eligible, key=lambda hold: hold.release.released_at, default=None)


def _hold_inputs(conn, customer_id, payee, version, guard_version, initialized) -> list[s.Hold]:
    aliases = set()
    if payee is not None and initialized:
        aliases = {
            row["hold_id"] for row in conn.execute(
                "SELECT hold_id FROM card_hold_payees WHERE payee_key = ?", (payee.payee_key,),
            )
        }
    holds = bank.list_open_holds(conn, customer_id)
    if initialized:
        # Teller authorization is scoped to a version. Keep the underlying concern
        # active for other versions until the authorized transaction actually posts.
        rows = conn.execute(
            """SELECT h.data, c.release_at FROM holds h
               LEFT JOIN card_completed_releases c ON c.hold_id = h.id
               WHERE h.customer_id = ? AND h.status = 'released'
                 AND json_extract(h.data, '$.release.released_at') IS NOT NULL""",
            (customer_id,),
        )
        for row in rows:
            hold = s.Hold.model_validate_json(row["data"])
            if row["release_at"] != clock.timestamp(hold.release.released_at):
                holds.append(hold.model_copy(update={"status": "open"}))
    return [
        hold.model_copy(update={
            "proposal_version": guard_version if hold.proposal_version == version else hold.proposal_version,
            "payee_key": payee.payee_key if hold.id in aliases else hold.payee_key,
        })
        for hold in holds
    ]


def build_context(
    conn: sqlite3.Connection, customer_id: str, proposal: s.Proposal, stage: Stage,
    *, now: datetime | None = None, inputs: GuardInputs | None = None, hold_id: str | None = None,
    reservation: tuple[str, str] | None = None,
) -> s.GuardContext:
    now = now or clock.now(conn)
    inputs = inputs or GuardInputs()
    initialized = storage.initialized(conn)
    account_id = source_account_id(proposal)
    account = bank.get_account(conn, customer_id, account_id) if account_id is not None else None
    profile = bank.customer_profile(conn, customer_id, now, account_id=account["id"] if account else None)
    payee = None
    if isinstance(proposal, s.TransferProposal) and bank.get_payee(conn, customer_id, proposal.payee_id):
        payee = bank.payee_facts(conn, customer_id, proposal.payee_id)
        row = conn.execute(
            "SELECT updated_at FROM card_watchlist_changes WHERE payee_key = ?", (payee.payee_key,),
        ).fetchone() if initialized else None
        if row:
            payee.watchlist_updated_at = datetime.fromtimestamp(row["updated_at"], clock.TAIPEI)

    version = proposal_version(customer_id, proposal)
    guard_version = guard.proposal_version(proposal)
    release_hold = find_release(conn, customer_id, version, now, reservation=reservation)
    release = None
    # C2 uses a content-only hash. Translate owner-bound records for its pure evaluator.
    holds = _hold_inputs(conn, customer_id, payee, version, guard_version, initialized)
    if stage == "reevaluate" and hold_id and not any(hold.id == hold_id for hold in holds):
        # Confirmation and OTP recheck this specific automatic clearance against
        # current bank facts. Other proposals never inherit its R16 credit.
        hold = bank.get_hold(conn, hold_id, customer_id=customer_id)
        if (hold and hold.status == "released" and hold.release is None
                and hold.release_policy == "reevaluate"
                and hold.proposal_version == version and payee and hold.payee_key == payee.payee_key):
            holds.append(hold.model_copy(update={"status": "open", "proposal_version": guard_version}))
    if release_hold and release_hold.release:
        release = release_hold.release.model_copy(update={"proposal_version": guard_version, "used": False})
        holds = [
            hold.model_copy(update={"proposal_version": guard_version, "release": release})
            if hold.id == release_hold.id else hold for hold in holds
        ]
    evaluated_hold = None
    if stage == "reevaluate":
        evaluated_hold = next(
            (hold for hold in holds if hold.id == hold_id or (
                hold_id is None and payee and hold.payee_key == payee.payee_key
                and hold.proposal_version == guard_version
            )), None,
        )
    since = now - timedelta(days=7)
    if evaluated_hold is not None:
        since = min(since, evaluated_hold.created_at - timedelta(days=1))
    return s.GuardContext(
        now=now, stage=stage, customer=profile, payee=payee,
        events=bank.list_events(conn, customer_id, since),
        transferred_today=bank.transferred_today(conn, account["id"], now) if account else 0,
        transfers_to_payee_24h=bank.transfers_to_payee_24h(conn, customer_id, payee.payee_key, now) if payee else 0,
        transfers_count_24h=bank.transfers_count_24h(conn, customer_id, now),
        recurring_payment_match=bool(payee and _recurring(conn, customer_id, payee.payee_key, proposal.amount, now)),
        predeclarations=bank.list_predeclarations(conn, customer_id),
        open_holds=holds, release=release, conversation=assessment_messages(conn, customer_id, inputs),
        new_suspicious_events_since_hold=bool(evaluated_hold and _has_new_events(conn, evaluated_hold, now)),
        **inputs.model_dump(exclude={"message_ids", "answer_next_ids", "inherited_answer_count"}),
    )
