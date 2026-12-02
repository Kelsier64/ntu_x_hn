"""Confirm and post a stored proposal within the caller's write transaction."""

from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response

from app import schemas as s
from app.agent import semantic
from app.cases import actions as case_actions, service as cases
from app.config import model_id_for
from app.core import bank, clock, db
from app.guard.semantic import evidence_source
from app.verify import service as otp

from . import service, storage
from .context import GuardInputs, build_context, find_release, load_guard_inputs, proposal_version


class _ReleaseEvidenceNeeded(Exception):
    def __init__(self, messages: list[s.ConversationMessage]):
        self.messages = messages


def with_release_evidence(operation, *, mode, runtime):
    """Assess new messages outside the write lock and check them again before posting."""
    refreshed = None
    while True:
        try:
            with storage.write() as conn:
                return operation(conn, refreshed=refreshed)
        except _ReleaseEvidenceNeeded as needed:
            result, status = semantic.extract(needed.messages, mode, runtime, model_id_for(mode))
            refreshed = GuardInputs(
                message_ids=[message.id for message in needed.messages], semantic=result, semantic_status=status,
            )


def _refresh_release_inputs(conn, customer_id, release, now, inputs, refreshed):
    messages = [
        message for message in bank.list_messages(conn, customer_id)
        if release.released_at < message.at <= now and evidence_source(message)
    ]
    if not messages:
        return inputs
    ids = [message.id for message in messages]
    if refreshed is None or ids != refreshed.message_ids:
        raise _ReleaseEvidenceNeeded(messages)
    return inputs.model_copy(update={
        "message_ids": None if inputs.message_ids is None else list(dict.fromkeys([*inputs.message_ids, *ids])),
        "semantic": refreshed.semantic, "semantic_status": refreshed.semantic_status,
    })


def owned_card(conn, customer_id, card_id):
    card = bank.get_card(conn, card_id, customer_id=customer_id)
    if card is None:
        raise HTTPException(404, "找不到這張卡片")
    return card


def conflict(code="card_closed"):
    return HTTPException(409, {"code": code})


def _transition(conn, customer_id, card, previous):
    if not bank.save_card(conn, customer_id, card, expected_status=previous):
        raise conflict()


def _post(conn, customer_id, proposal, now):
    match proposal:
        case s.TransferProposal():
            return bank.transfer(conn, customer_id, proposal.from_account_id, proposal.payee_id,
                                 proposal.amount, now, memo=proposal.memo or proposal.purpose)
        case s.PayBillProposal():
            return bank.pay_bill(conn, customer_id, proposal.bill_id, proposal.from_account_id, now)
        case s.AddPayeeProposal():
            bank.add_payee(conn, customer_id, proposal.bank_code, proposal.account_no, proposal.nickname, now)
        case s.ChangeLimitProposal():
            account = bank.get_account(conn, customer_id, proposal.account_id)
            bank.change_daily_limit(conn, customer_id, proposal.account_id, proposal.new_daily_limit, now)
            if account["daily_limit"] != proposal.new_daily_limit:
                bank.append_audit(conn, customer_id, "customer", "limit_changed", now, data={
                    "account_id": proposal.account_id, "old_daily_limit": account["daily_limit"],
                    "new_daily_limit": proposal.new_daily_limit,
                })
        case s.TrustedContactProposal():
            bank.set_trusted_contact(conn, customer_id, proposal)
            bank.append_audit(conn, customer_id, "customer", "trusted_contact_set", now,
                              data={"share_details": proposal.share_details})
        case s.PredeclareProposal():
            payee = bank.get_payee(conn, customer_id, proposal.payee_id)
            bank.add_predeclaration(conn, customer_id, s.Predeclaration(
                payee_key=payee["payee_key"], amount=proposal.amount, declared_at=now,
            ))
    return None


def _result(status_code, status, card, *, next_card=None, transaction_id=None):
    result = s.ConfirmResult(
        status=status, card=card, next_card=next_card, transaction_id=transaction_id,
    ).model_dump(mode="json")
    return status_code, result


def _finish_otp(conn, customer_id, verify, status):
    verify.status = status
    _transition(conn, customer_id, verify, "proposed")
    conn.execute("DELETE FROM card_otp WHERE card_id = ?", (verify.id,))


def process(
    conn, customer_id, card, now, *, refreshed, verify=None, reservation: tuple[str, str] | None = None,
):
    proposal = card.proposal
    expected_status = "confirmed" if verify else "proposed"
    if card.status != expected_status or card.kind != "confirm" or proposal is None:
        raise conflict()
    if not verify and card.expires_at is not None and now >= card.expires_at:
        raise conflict()
    if card.proposal_version != proposal_version(customer_id, proposal):
        raise conflict("version_mismatch")

    inputs = load_guard_inputs(conn, card.id)
    release_hold = find_release(conn, customer_id, card.proposal_version, now, reservation=reservation)
    if reservation is not None and release_hold is None:
        raise conflict()
    if release_hold is not None:
        inputs = _refresh_release_inputs(conn, customer_id, release_hold.release, now, inputs, refreshed)
    hold = bank.get_hold(conn, card.hold_id, customer_id=customer_id) if card.hold_id else None
    automatic_clearance = (
        hold and hold.status == "released" and hold.release is None
        and hold.release_policy == "reevaluate" and inputs.questionnaire_complete
        and hold.proposal_version == card.proposal_version
    )
    ctx = build_context(
        conn, customer_id, proposal, "reevaluate" if automatic_clearance else "confirm",
        now=now, inputs=inputs, reservation=reservation, hold_id=card.hold_id,
    )
    previous_decision = card.guard.decision if card.guard else None
    card.guard = service.evaluate(conn, proposal, ctx)
    service.audit_decision(conn, customer_id, "customer", "verification_evaluated" if verify else "confirmation_evaluated",
                           card, ctx)

    if card.guard.decision == "blocked":
        info = service.blocked_card(card)
        _transition(conn, customer_id, info, expected_status)
        if verify:
            _finish_otp(conn, customer_id, verify, "cancelled")
        return _result(409, "rejected", info)

    if card.guard.decision in ("cooldown", "reject"):
        new = card.model_copy(update={"id": uuid4().hex, "created_at": now})
        cards = service.create_hold_cards(conn, new, ctx, inputs, actor="customer")
        card.status, card.hold_id, card.options = "held", cards[0].hold_id, []
        _transition(conn, customer_id, card, expected_status)
        if verify:
            _finish_otp(conn, customer_id, verify, "cancelled")
        return 409, {"detail": {"code": "hold_open", "cards": [item.model_dump(mode="json") for item in cards]}}

    if release_hold is not None:
        card.hold_id = release_hold.id
        service.supersede_hold_cards(conn, customer_id, card)
        release_hold.release.used = True
        bank.save_hold(conn, release_hold)
    if not verify:
        card.status = "confirmed"
        _transition(conn, customer_id, card, "proposed")
        if ("step_up" in (previous_decision, card.guard.decision)
                or isinstance(proposal, (s.AddPayeeProposal, s.ChangeLimitProposal))):
            return _result(200, "needs_verification", card, next_card=otp.issue(conn, card, release_hold=release_hold))

    transaction_id = _post(conn, customer_id, proposal, now)
    card.status = "executed"
    _transition(conn, customer_id, card, "confirmed")
    if verify:
        _finish_otp(conn, customer_id, verify, "executed")
    if release_hold is not None:
        # An inherited hold may cover a previous proposal or another payee.
        # Posting the approved version does not settle those concerns.
        shared_payee = conn.execute(
            "SELECT COUNT(*) FROM card_hold_payees WHERE hold_id = ?", (release_hold.id,),
        ).fetchone()[0] > 1
        active_other_attempt = any(
            candidate.kind == "cooldown" and candidate.hold_id == release_hold.id
            and candidate.proposal_version != card.proposal_version
            for candidate in bank.list_cards(conn, customer_id, status="held")
        )
        if release_hold.proposal_version == card.proposal_version and not shared_payee and not active_other_attempt:
            release_hold.status = "released"
        bank.save_hold(conn, release_hold)
        conn.execute("INSERT OR REPLACE INTO card_completed_releases VALUES (?, ?)",
                     (release_hold.id, clock.timestamp(release_hold.release.released_at)))
        if case := case_actions.grant_case(conn, release_hold):
            cases.record(conn, case, "customer", "teller_release_used", now, "客戶已確認，這筆轉帳已完成",
                         hold_id=release_hold.id, card_id=card.id, transaction_id=transaction_id)
    bank.append_audit(conn, customer_id, "customer", "proposal_executed", now,
                      data={"card_id": card.id, "transaction_id": transaction_id})
    return _result(200, "executed", card, transaction_id=transaction_id)


def confirm(conn, *, customer_id, card_id, request, refreshed):
    card = owned_card(conn, customer_id, card_id)
    if request.proposal_version != card.proposal_version:
        raise conflict("version_mismatch")
    receipt = conn.execute(
        "SELECT status_code, body FROM card_confirm_receipts WHERE card_id = ? AND key = ?",
        (card.id, request.idempotency_key),
    ).fetchone()
    if receipt:
        return Response(receipt["body"], status_code=receipt["status_code"], media_type="application/json")
    try:
        with db.atomic(conn):
            status, body = process(conn, customer_id, card, clock.now(conn), refreshed=refreshed)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        status, body = error.status_code, {"detail": error.detail}
    response = JSONResponse(body, status_code=status)
    conn.execute(
        "INSERT INTO card_confirm_receipts VALUES (?, ?, ?, ?)",
        (card.id, request.idempotency_key, status, response.body.decode()),
    )
    return response


def cancel(conn, customer_id, card_id):
    card = owned_card(conn, customer_id, card_id)
    if card.status == "cancelled":
        return card
    now = clock.now(conn)
    if (card.kind not in ("confirm", "verify", "cooldown", "questionnaire", "form")
            or card.status not in ("proposed", "confirmed", "held")
            or (card.expires_at is not None and card.status == "proposed" and now >= card.expires_at)):
        raise conflict()

    cancelled = {card.id: card}
    challenge = conn.execute(
        "SELECT card_id, parent_id FROM card_otp WHERE card_id = ? OR parent_id = ?", (card.id, card.id),
    ).fetchone()
    if challenge:
        for key in ("card_id", "parent_id"):
            peer = owned_card(conn, customer_id, challenge[key])
            cancelled.setdefault(peer.id, peer)
        conn.execute("DELETE FROM card_otp WHERE card_id = ?", (challenge["card_id"],))

    if card.hold_id and card.kind in ("cooldown", "questionnaire", "confirm") and card.status != "confirmed":
        for peer in service.hold_cards(conn, customer_id, card):
            if peer.status in ("proposed", "held", "answered"):
                cancelled.setdefault(peer.id, peer)
    for peer in cancelled.values():
        previous, peer.status = peer.status, "cancelled"
        _transition(conn, customer_id, peer, previous)
    service.record_cancel(conn, customer_id, card, now)
    return card
