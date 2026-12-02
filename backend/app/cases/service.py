"""Build the teller read model and write case history in the caller's transaction."""

from hashlib import sha256
from uuid import uuid4

from app import schemas as s
from app.core import bank, clock
from app.guard.semantic import unscored_evidence

from . import contacts

TIMELINE_LABELS = {
    "login": "登入網路銀行",
    "limit_raised": "調高每日轉帳限額",
    "payee_added": "新增約定帳戶",
    "transfer": "完成轉帳",
    "bill_paid": "完成繳費",
    "hold_created": "建立交易暫緩",
    "card_cancelled": "客戶取消交易",
    "predeclared": "完成轉帳報備",
}
PRIORITY = {"normal": 0, "high": 1, "urgent": 2}
UNSCORED_LABELS = {
    "negated": "否定描述",
    "unrelated": "與本筆付款無關",
    "past": "過去的事件",
    "hypothetical": "假設情境",
}


def restore_proposal_version(conn, case):
    """Recover the reviewed version for cases saved before the field was added."""
    if case.proposal is not None and case.proposal_version is None:
        for card in reversed(bank.list_cards(conn, case.customer_id)):
            if card.hold_id in case.hold_ids and card.proposal == case.proposal and card.proposal_version:
                case.proposal_version = card.proposal_version
                break
    return case


def list_cases(conn, status=None):
    return sorted(
        (restore_proposal_version(conn, case) for case in bank.list_cases(conn, status=status)),
        key=lambda case: (PRIORITY[case.priority], case.updated_at, case.id),
        reverse=True,
    )


def record(conn, case, actor, action, now, text, **data):
    restore_proposal_version(conn, case)
    case.updated_at = now
    case.timeline.append(s.TimelineItem(at=now, kind=action, text=text))
    case.conversation = bank.list_messages(conn, case.customer_id)
    bank.save_case(conn, case)
    bank.append_audit(conn, case.customer_id, actor, action, now, data={"case_id": case.id, **data})
    return case


def _unscored_reasons(ctx: s.GuardContext) -> list[s.ReasonItem]:
    if ctx.semantic is None or ctx.semantic_status == "failed":
        return []
    messages = [message for message in ctx.conversation if message.at <= ctx.now]
    reasons = []
    for evidence, why in unscored_evidence(ctx.semantic, messages):
        # Keep separate quotes and deduplicate repeated assessments on case updates.
        quote_id = sha256(f"{evidence.message_id}\0{evidence.quote}".encode("utf-8")).hexdigest()
        reasons.append(s.ReasonItem(
            code=f"evidence:unscored:{why}:{quote_id}", text=UNSCORED_LABELS[why],
            basis="ai_inference", quote=evidence.quote,
        ))
    return reasons


def open_or_merge_case(conn, hold, card, ctx, suggested_questions, *, actor):
    decision = card.guard
    open_cases = bank.list_cases(conn, customer_id=hold.customer_id, status="open")
    case = min(open_cases, key=lambda item: item.created_at, default=None)
    if case is None and hold.case_id:
        linked = bank.get_case(conn, hold.case_id, customer_id=hold.customer_id)
        if linked and linked.status in {"kept", "reported"}:
            case = linked

    conversation = bank.list_messages(conn, hold.customer_id)
    timeline = [
        s.TimelineItem(at=event.at, kind=event.type, text=TIMELINE_LABELS[event.type])
        for event in ctx.events if event.at <= ctx.now and event.type in TIMELINE_LABELS
    ]
    timeline.extend(
        s.TimelineItem(at=message.at, kind="conversation", text="客戶與銀行對話")
        for message in conversation if message.role == "customer" and message.at >= hold.created_at
    )
    timeline.extend(case.timeline if case else [])
    timeline = sorted(
        {(item.at, item.kind, item.text): item for item in timeline}.values(), key=lambda item: item.at,
    )
    reasons = {reason.code: reason for reason in [*(case.reasons if case else []), *decision.reasons, *_unscored_reasons(ctx)]}
    first_reason = next(
        (reason.text for reason in decision.reasons if reason.code.startswith(("R11:", "R12", "R04", "R07:high"))),
        next((reason.text for reason in decision.reasons if reason.points > 0), "請協助確認這筆轉帳。"),
    )
    payee = bank.get_payee(conn, hold.customer_id, ctx.payee.payee_id) if ctx.payee else None
    updated = s.Case(
        id=case.id if case else uuid4().hex, customer_id=hold.customer_id, customer_name=ctx.customer.name,
        hold_ids=list(dict.fromkeys([*(case.hold_ids if case else []), hold.id])),
        payee=s.CasePayee(
            nickname=payee["nickname"], account_masked=f"{payee['bank_code']}-****-{payee['account_no'][-4:]}",
            verified_name=ctx.payee.verified_name, holder_type=ctx.payee.holder_type, added_at=ctx.payee.added_at,
        ) if payee else None,
        release_policy=hold.release_policy, earliest_reeval_at=hold.earliest_reeval_at,
        priority="urgent" if decision.decision == "reject" or (case and case.priority == "urgent") else "high",
        status=case.status if case else "open",
        headline=case.headline if case and case.status != "open" else f"暫緩中，請行員協助核實：{first_reason}",
        proposal=card.proposal, proposal_version=card.proposal_version,
        score=decision.score, scam_type=ctx.semantic.scam_type if ctx.semantic else None,
        reasons=list(reasons.values()), timeline=timeline,
        suggested_questions=suggested_questions, conversation=conversation, feedback=case.feedback if case else None,
        created_at=case.created_at if case else ctx.now, updated_at=ctx.now,
    )
    action = "case_updated" if case else "case_created"
    record(conn, updated, actor, action, ctx.now, "更新暫緩交易" if case else "這筆轉帳需要行員協助核實",
           hold_id=hold.id, proposal_version=card.proposal_version)
    if updated.status == "open":
        contacts.notify(conn, updated, hold, ctx, actor)
    return updated.id


def request_callback(conn, customer_id):
    now = clock.now(conn)
    cases = bank.list_cases(conn, customer_id=customer_id, status="open")
    if cases:
        case = cases[0]
        if not any(item.kind == "escalate_to_human" for item in case.timeline):
            record(conn, case, "agent", "escalate_to_human", now, "客戶要求真人服務")
        return case.id
    customer = bank.get_customer(conn, customer_id)
    assert customer is not None
    case = s.Case(
        id=uuid4().hex, customer_id=customer_id, customer_name=customer["name"],
        hold_ids=[], priority="normal", status="open", headline="客戶要求真人服務",
        score=0, reasons=[], timeline=[], created_at=now, updated_at=now,
    )
    record(conn, case, "agent", "escalate_to_human", now, "客戶要求真人服務")
    return case.id
