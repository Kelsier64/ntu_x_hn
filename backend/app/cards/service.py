"""Create guarded cards and holds. The agent's entry point is propose()."""

import sqlite3
from datetime import timedelta
from uuid import uuid4

from app import guard, schemas as s
from app.core import bank, clock

from . import display, storage
from .context import (
    GuardInputs, build_context as build_context, find_release, proposal_version, save_guard_inputs, source_account_id,
)

CONFIRM_TTL = timedelta(minutes=15)


def _event(conn, customer_id, kind, now, **data):
    bank.add_event(conn, s.Event(id=uuid4().hex, customer_id=customer_id, type=kind, at=now, data=data))


def evaluate(conn, proposal, ctx):
    """Run C2 and enforce account/bill facts outside the transfer-only guard."""
    result = guard.evaluate(proposal, ctx)
    customer_id = ctx.customer.customer_id
    account_id = source_account_id(proposal)
    account = bank.get_account(conn, customer_id, account_id) if account_id is not None else None
    extra = []

    def block(code, message):
        extra.append(s.ReasonItem(code=f"L1:{code}", text=message, basis="bank_verified"))

    if account_id is not None and account is None:
        block("source_account", "目前找不到您選擇的轉出帳戶。")
    if isinstance(proposal, s.TransferProposal):
        payee = bank.get_payee(conn, customer_id, proposal.payee_id)
        if account and payee and account["bank_code"] == payee["bank_code"] and account["account_no"] == payee["account_no"]:
            block("same_account", "請選擇不同的轉出帳戶與收款帳戶。")
        if account and proposal.amount > account["balance"]:
            block("balance", "轉出帳戶目前的餘額不足，請確認金額。")
    elif isinstance(proposal, s.PayBillProposal):
        bill = bank.get_bill(conn, customer_id, proposal.bill_id)
        if bill is None or bill["transaction_id"] is not None:
            block("bill_unavailable", "目前找不到可繳納的這筆帳單。")
        elif account and bill["amount"] > account["balance"]:
            block("balance", "轉出帳戶目前的餘額不足，請確認金額。")
    elif isinstance(proposal, s.AddPayeeProposal):
        if not conn.execute(
            "SELECT 1 FROM account_directory WHERE bank_code = ? AND account_no = ?",
            (proposal.bank_code, proposal.account_no),
        ).fetchone():
            block("payee_unverified", "銀行目前無法核實這個收款帳戶，請確認銀行代碼與帳號。")
        elif any(p["bank_code"] == proposal.bank_code and p["account_no"] == proposal.account_no
                 for p in bank.list_payees(conn, customer_id)):
            block("duplicate_payee", "這個收款帳戶已在您的約定清單中。")
    elif isinstance(proposal, s.PredeclareProposal):
        if bank.get_payee(conn, customer_id, proposal.payee_id) is None:
            block("payee_unverified", "請先選擇一個已核實的約定收款帳戶。")
        if proposal.amount > 2**63 - 1:
            block("amount", "報備金額超過可輸入的範圍。")
    elif isinstance(proposal, s.ChangeLimitProposal) and proposal.new_daily_limit > 2**63 - 1:
        block("daily_limit", "限額超過可輸入的範圍。")

    if extra:
        return result.model_copy(update={
            "decision": "blocked", "layer": 1, "score": 0, "release_policy": None,
            "background_question": False, "reasons": [r for r in result.reasons if result.layer == 1] + extra,
        })
    return result


def audit_decision(conn, customer_id, actor, action, card, ctx):
    bank.append_audit(conn, customer_id, actor, action, ctx.now, data={
        "card_id": card.id, "proposal_version": card.proposal_version,
        "guard": card.guard.model_dump(mode="json"),
        "semantic": ctx.semantic.model_dump(mode="json") if ctx.semantic else None,
    })


def open_or_merge_case(conn, hold: s.Hold, card: s.Card, ctx: s.GuardContext) -> s.Case:
    decision = card.guard
    case = bank.get_case(conn, hold.case_id, customer_id=hold.customer_id) if hold.case_id else None
    labels = {
        "login": "登入網路銀行", "limit_raised": "調高每日轉帳限額", "payee_added": "新增約定帳戶",
        "transfer": "完成轉帳", "bill_paid": "完成繳費", "hold_created": "建立交易暫緩",
        "hold_released": "行員核實後授權放行", "card_cancelled": "取消交易", "predeclared": "完成轉帳報備",
    }
    timeline = [
        s.TimelineItem(at=event.at, kind=event.type, text=labels[event.type])
        for event in ctx.events if event.at <= ctx.now and event.type in labels
    ]
    timeline.append(s.TimelineItem(at=ctx.now, kind="hold_created", text="這筆轉帳需要行員協助核實"))
    timeline = sorted(
        {(item.at, item.kind, item.text): item for item in [*(case.timeline if case else []), *timeline]}.values(),
        key=lambda item: item.at,
    )
    reasons = {reason.code: reason for reason in [*(case.reasons if case else []), *decision.reasons]}
    first = next(
        (reason.text for reason in decision.reasons if reason.code.startswith(("R11:", "R12", "R04", "R07:high"))),
        next((reason.text for reason in decision.reasons if reason.points > 0), "請協助確認這筆轉帳。"),
    )
    payee = bank.get_payee(conn, hold.customer_id, ctx.payee.payee_id) if ctx.payee else None
    record = s.Case(
        id=case.id if case else uuid4().hex, customer_id=hold.customer_id, customer_name=ctx.customer.name,
        hold_ids=list(dict.fromkeys([*(case.hold_ids if case else []), hold.id])),
        payee={
            "nickname": payee["nickname"], "account_masked": f"{payee['bank_code']}-****-{payee['account_no'][-4:]}",
            "verified_name": ctx.payee.verified_name, "holder_type": ctx.payee.holder_type,
            "added_at": ctx.payee.added_at,
        } if payee else None,
        release_policy=hold.release_policy, earliest_reeval_at=hold.earliest_reeval_at,
        priority="urgent" if decision.decision == "reject" or (case and case.priority == "urgent") else "high",
        status=case.status if case and case.status != "released" else "open",
        headline=f"暫緩中，請行員協助核實：{first}", proposal=card.proposal,
        score=decision.score, reasons=list(reasons.values()), timeline=timeline,
        suggested_questions=[question.text for question in guard.select_questions(decision, ctx)],
        conversation=bank.list_messages(conn, hold.customer_id), feedback=case.feedback if case else None,
        created_at=case.created_at if case else ctx.now, updated_at=ctx.now,
    )
    bank.save_case(conn, record, payee_key=hold.payee_key)
    return record


def hold_cards(conn, customer_id: str, card: s.Card) -> list[s.Card]:
    """Find the cooldown and questionnaire for this attempt, including its inherited hold."""
    if card.hold_id is None:
        return []
    candidates = [
        item for item in bank.list_cards(conn, customer_id)
        if item.kind in ("cooldown", "questionnaire") and item.hold_id == card.hold_id
        and item.proposal_version == card.proposal_version and item.status in ("held", "proposed", "answered")
    ]
    if not candidates:
        return []
    latest = max(item.created_at for item in candidates)
    return [item for item in candidates if item.created_at == latest]


def supersede_hold_cards(conn, customer_id: str, card: s.Card) -> None:
    for old in hold_cards(conn, customer_id, card):
        old.status = "superseded"
        bank.save_card(conn, customer_id, old)


def _existing_hold(conn, proposal, ctx, decision):
    if not ctx.payee:
        return None
    if any(reason.code == "L2:open_hold" for reason in decision.reasons):
        candidates = [
            hold for hold in ctx.open_holds if hold.payee_key == ctx.payee.payee_key
            and (ctx.release is None or hold.release != ctx.release)
        ]
        if candidates:
            chosen = min(candidates, key=lambda hold: (hold.release_policy != "teller_only", hold.created_at, hold.id))
            return bank.get_hold(conn, chosen.id, customer_id=ctx.customer.customer_id)
    if merged := guard.find_merge_hold(proposal, ctx):
        return bank.get_hold(conn, merged.id, customer_id=ctx.customer.customer_id)
    return None


def create_hold_cards(conn, card: s.Card, ctx: s.GuardContext, inputs: GuardInputs) -> list[s.Card]:
    customer_id = ctx.customer.customer_id
    decision = card.guard
    hold = _existing_hold(conn, card.proposal, ctx, decision)
    created = hold is None
    if hold is None:
        hold = s.Hold(
            id=uuid4().hex, customer_id=customer_id, payee_key=ctx.payee.payee_key,
            card_id=card.id, proposal_version=card.proposal_version,
            reasons=[reason.code for reason in decision.reasons], release_policy=decision.release_policy,
            earliest_reeval_at=ctx.now + timedelta(seconds=clock.get_cooldown_seconds(conn)),
            created_at=ctx.now,
        )
    elif decision.release_policy == "teller_only":
        hold.release_policy = "teller_only"
    if hold.status == "released" and hold.release is None:
        hold.status = "open"

    if hold.release_policy == "teller_only":
        hold.case_id = open_or_merge_case(conn, hold, card, ctx).id
    bank.save_hold(conn, hold)
    conn.execute("INSERT OR IGNORE INTO card_hold_payees VALUES (?, ?)", (hold.id, ctx.payee.payee_key))
    if created:
        _event(conn, customer_id, "hold_created", ctx.now, hold_id=hold.id, payee_key=hold.payee_key,
               proposal_version=hold.proposal_version)

    supersede_hold_cards(conn, customer_id, card.model_copy(update={"hold_id": hold.id}))

    cooldown = cooldown_view(card, hold)
    questionnaire = _questionnaire(
        card.model_copy(update={"id": uuid4().hex, "hold_id": hold.id, "expires_at": None}), ctx,
    )
    questionnaire_inputs = inputs.model_copy(update={
        "questionnaire_complete": False, "answer_next_ids": [], "inherited_answer_count": len(inputs.answers),
    })
    for item in (cooldown, questionnaire):
        bank.save_card(conn, customer_id, item)
        save_guard_inputs(conn, item.id, questionnaire_inputs)
    return [cooldown, questionnaire]


def cooldown_view(card, hold, *, questionnaire_complete=False):
    teller = hold.release_policy == "teller_only"
    steps = (
        ["銀行已收到您的回答。"]
        if questionnaire_complete else ["請回答下方幾個問題，讓我們了解這筆款項。"]
    )
    steps.append("行員會致電與您確認這筆款項。" if teller else "冷靜期結束後，銀行會重新評估這筆轉帳。")
    data = {"rows": card.data["rows"], "steps": steps}
    if not teller and hold.earliest_reeval_at is not None:
        data["until"] = hold.earliest_reeval_at.isoformat()
    return card.model_copy(update={
        "kind": "cooldown", "status": "held", "title": "這筆轉帳先暫緩",
        "body": "這筆款項還沒轉出。我們想多了解一點，您也可以請行員陪您確認。",
        "hold_id": hold.id, "required": False, "expires_at": None,
        "options": [display.ESCALATE, s.CardOption(id="acknowledge", label="我了解了", action="message")],
        "data": data,
    })


def _questionnaire(card, ctx):
    questions = guard.select_questions(card.guard, ctx)
    background = card.hold_id is None
    body = "請告訴我們這筆款項的背景，您也可以請行員協助。"
    if card.guard.release_policy == "teller_only":
        body = "請告訴我們這筆款項的背景，行員會致電與您確認。"
    return card.model_copy(update={
        "kind": "questionnaire", "title": "想和您確認這筆款項",
        "body": body,
        "status": "proposed", "required": True, "questions": questions[:1] if background else questions,
        "options": [display.ESCALATE, display.CANCEL], "data": {},
    })


def blocked_card(card: s.Card) -> s.Card:
    return card.model_copy(update={
        "kind": "info", "title": "目前無法辦理", "status": "held", "options": [],
        "expires_at": None, "required": False,
        "body": " ".join(reason.text for reason in card.guard.reasons),
    })


def _supersede(conn, customer_id, version, actor, replaces_card_id, now):
    replacement = bank.get_card(conn, replaces_card_id, customer_id=customer_id) if replaces_card_id else None
    if replaces_card_id and (replacement is None or replacement.proposal is None):
        raise LookupError("replacement card not found")
    otp_parents = {
        row["card_id"]: row["parent_id"]
        for row in conn.execute(
            "SELECT o.card_id, o.parent_id FROM card_otp o JOIN cards c ON c.id = o.card_id WHERE c.customer_id = ?",
            (customer_id,),
        )
    }
    cards = bank.list_cards(conn, customer_id)
    for old in cards:
        if old.proposal is None or old.status not in ("proposed", "confirmed"):
            continue
        explicit = replacement and (
            old.id == replacement.id or otp_parents.get(old.id) == replacement.id
            or otp_parents.get(replacement.id) == old.id
        )
        # Edited drafts carry their parent ID. A repeated identical agent proposal
        # also replaces the prior draft; unrelated proposals keep independent cards.
        implicit = (
            not replaces_card_id and actor == "agent" and old.proposal_version == version
            and old.kind in ("confirm", "verify", "questionnaire")
            and (old.hold_id is None or old.kind != "questionnaire")
        )
        if explicit or implicit:
            old.status = "superseded"
            bank.save_card(conn, customer_id, old)
            conn.execute("DELETE FROM card_otp WHERE card_id = ?", (old.id,))
            bank.append_audit(conn, customer_id, actor, "card_superseded", now, data={"card_id": old.id})


def propose(
    customer_id: str, proposal: s.Proposal, actor: s.Actor, *,
    semantic: s.SemanticResult | None = None, semantic_status: s.SemanticStatus | None = None,
    replaces_card_id: str | None = None, message_ids: list[str] | None = None,
) -> s.Card:
    """Create an owner-bound proposal. A held proposal returns its cooldown card."""
    with storage.write() as conn:
        now = clock.now(conn)
        inputs = GuardInputs(semantic=semantic, message_ids=message_ids, semantic_status=semantic_status or (
            "sufficient" if semantic else "not_run"
        ))
        ctx = build_context(conn, customer_id, proposal, "propose", now=now, inputs=inputs)
        decision = evaluate(conn, proposal, ctx)
        version = proposal_version(customer_id, proposal)
        _supersede(conn, customer_id, version, actor, replaces_card_id, now)
        card = confirm_card(conn, customer_id, proposal, now, version, decision)
        if decision.decision in ("cooldown", "reject"):
            card, _ = create_hold_cards(conn, card, ctx, inputs)
        else:
            if decision.decision == "blocked":
                card = blocked_card(card)
            elif decision.background_question and ctx.release is None:
                card = _questionnaire(card, ctx)
            elif release := find_release(conn, customer_id, version, now):
                card.hold_id = release.id
                supersede_hold_cards(conn, customer_id, card)
            bank.save_card(conn, customer_id, card)
            save_guard_inputs(conn, card.id, inputs)
        audit_decision(conn, customer_id, actor, "proposal_evaluated", card, ctx)
        return card


def confirm_card(conn, customer_id, proposal, now, version, decision, *, hold_id=None):
    title, rows = display.proposal_display(conn, customer_id, proposal)
    return s.Card(
        id=uuid4().hex, kind="confirm", title=title, body="請確認下方資料，再決定是否繼續。",
        status="proposed", created_at=now, expires_at=now + CONFIRM_TTL, guard=decision,
        proposal=proposal, proposal_version=version, hold_id=hold_id, data={"rows": rows},
        options=[s.CardOption(id="confirm", label="確認", action="confirm"),
                 s.CardOption(id="edit", label="修改", action="message"), display.CANCEL],
    )


def record_cancel(conn, customer_id: str, card: s.Card, now) -> None:
    if card.hold_id and (hold := bank.get_hold(conn, card.hold_id, customer_id=customer_id)):
        hold.transaction_cancelled = True
        bank.save_hold(conn, hold)
    _event(conn, customer_id, "card_cancelled", now, card_id=card.id, hold_id=card.hold_id,
           proposal_version=card.proposal_version)
