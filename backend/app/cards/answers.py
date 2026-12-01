"""Record care answers and advance the guarded proposal in one write transaction."""

from contextlib import closing
from dataclasses import dataclass
from unicodedata import normalize
from uuid import uuid4

from fastapi import HTTPException

from app import schemas as s
from app.agent import semantic
from app.agent.tools import CODE_ONLY, VERIFICATION_CODE
from app.core import bank, clock, db

from . import service, storage
from .actions import conflict, owned_card
from .context import assessment_messages, load_guard_inputs, save_guard_inputs


@dataclass(frozen=True)
class AnswerResult:
    card: s.Card
    next_cards: list[s.Card]


def process_due_cooldowns():
    """Advance completed questionnaires using only persisted inputs and the demo clock."""
    with closing(db.connect()) as conn:
        if not storage.initialized(conn):
            return
        due = conn.execute(
            """SELECT c.id, c.customer_id FROM cards c
               JOIN card_inputs i ON i.card_id = c.id
               JOIN holds h ON h.id = json_extract(c.data, '$.hold_id')
               WHERE c.status = 'answered' AND json_extract(c.data, '$.kind') = 'questionnaire'
                 AND h.status = 'open' AND json_extract(h.data, '$.release_policy') = 'reevaluate'
                 AND julianday(json_extract(h.data, '$.earliest_reeval_at')) <= julianday(?)
                 AND json_extract(i.data, '$.questionnaire_complete') = 1
                 AND json_array_length(i.data, '$.answer_next_ids') = 0""",
            (clock.timestamp(clock.now(conn)),),
        ).fetchall()
    if not due:
        return
    with storage.write() as conn:
        now = clock.now(conn)
        for row in due:
            customer_id = row["customer_id"]
            card = bank.get_card(conn, row["id"], customer_id=customer_id)
            if card is None or card.status != "answered" or not card.hold_id:
                continue
            hold = bank.get_hold(conn, card.hold_id, customer_id=customer_id)
            if (hold is None or hold.status != "open" or hold.release_policy != "reevaluate"
                    or hold.earliest_reeval_at is None or hold.earliest_reeval_at > now):
                continue
            inputs = load_guard_inputs(conn, card.id)
            if inputs.questionnaire_complete and not inputs.answer_next_ids:
                next_cards = _advance(conn, customer_id, card, inputs, hold, now)
                inputs.answer_next_ids = [item.id for item in next_cards]
                save_guard_inputs(conn, card.id, inputs)
                bank.save_card(conn, customer_id, card)


def _fields(card):
    if card.kind == "form":
        return {field["id"]: (field["label"], {}, True) for field in card.data.get("fields", [])}
    return {
        question.id: (question.text, {option.id: option.label for option in question.options}, question.allow_other)
        for question in card.questions
    }


def _validate(card, answers):
    fields = _fields(card)
    received = {}
    if card.kind not in {"questionnaire", "form"}:
        raise conflict()
    for answer in answers:
        field = fields.get(answer.question_id)
        if field is None or answer.question_id in received:
            raise HTTPException(422, "請回答卡片列出的問題")
        _, options, allow_other = field
        text = answer.other_text.strip() if answer.other_text is not None else None
        if answer.option_id is not None:
            valid = answer.option_id in options and text is None
        else:
            valid = allow_other and bool(text)
        if not valid:
            raise HTTPException(422, "請選擇卡片提供的答案，或填寫其他說明")
        if text and card.kind == "questionnaire":
            normalized = normalize("NFKC", text)
            if CODE_ONLY.fullmatch(normalized) or VERIFICATION_CODE.search(normalized):
                raise HTTPException(422, "請在銀行驗證卡上輸入驗證碼。")
        received[answer.question_id] = s.Answer(
            question_id=answer.question_id, option_id=answer.option_id, other_text=text,
        )
    return fields, received


def _replay(conn, customer_id, card, inputs):
    return AnswerResult(card, [
        item for card_id in inputs.answer_next_ids
        if (item := bank.get_card(conn, card_id, customer_id=customer_id)) is not None
    ])


def _hold_for_card(conn, customer_id, card):
    if card.hold_id is None:
        return None
    hold = bank.get_hold(conn, card.hold_id, customer_id=customer_id)
    if hold is None or hold.status == "released":
        raise conflict()
    return hold


def _advance(conn, customer_id, card, inputs, hold, now):
    ctx = service.build_context(
        conn, customer_id, card.proposal, "reevaluate" if hold else "propose",
        now=now, inputs=inputs, hold_id=card.hold_id,
    )
    decision = service.evaluate(conn, card.proposal, ctx).model_copy(update={"background_question": False})
    card.guard = decision
    service.audit_decision(conn, customer_id, "customer", "care_evaluated", card, ctx)
    if not hold:
        followup = service.confirm_card(conn, customer_id, card.proposal, now, card.proposal_version, decision)
        if decision.decision in {"cooldown", "reject"}:
            return service.create_hold_cards(conn, followup, ctx, inputs, actor="customer")
        if decision.decision == "blocked":
            followup = service.blocked_card(followup)
        bank.save_card(conn, customer_id, followup)
        save_guard_inputs(conn, followup.id, inputs)
        return [followup]

    ready = inputs.questionnaire_complete and (hold.earliest_reeval_at is None or now >= hold.earliest_reeval_at)
    can_release = (
        ready and hold.status == "open" and hold.release_policy == "reevaluate"
        and hold.proposal_version == card.proposal_version and decision.decision in {"allow", "step_up"}
    )
    if can_release:
        hold.status = "released"
        bank.save_hold(conn, hold)
        service._event(conn, customer_id, "hold_released", now, hold_id=hold.id, payee_key=hold.payee_key,
                       proposal_version=hold.proposal_version, release_policy="reevaluate")
    elif ready or decision.release_policy == "teller_only" or hold.release_policy == "teller_only":
        hold.release_policy = "teller_only"
        if decision.decision != "blocked":
            decision.release_policy = "teller_only"
        service.open_case(conn, hold, card, ctx, actor="customer")
        bank.save_hold(conn, hold)

    next_cards = []
    for prior in service.hold_cards(conn, customer_id, card):
        if prior.kind != "cooldown":
            continue
        updated = prior.model_copy(update={"guard": decision})
        if can_release:
            updated.status = "superseded"
        else:
            updated = service.cooldown_view(updated, hold, questionnaire_complete=inputs.questionnaire_complete)
        bank.save_card(conn, customer_id, updated)
        save_guard_inputs(conn, updated.id, inputs)
        next_cards.append(updated)
    if can_release:
        confirm = service.confirm_card(
            conn, customer_id, card.proposal, now, card.proposal_version, decision, hold_id=hold.id,
        )
        bank.save_card(conn, customer_id, confirm)
        save_guard_inputs(conn, confirm.id, inputs)
        next_cards.append(confirm)
    if hold.release_policy == "teller_only":
        card.body = "行員會致電與您確認這筆款項。"
    return next_cards


def submit(customer_id, card_id, answers, *, mode, runtime, model_id) -> AnswerResult:
    with closing(db.connect()) as conn, db.atomic(conn):
        card = owned_card(conn, customer_id, card_id)
        fields, received = _validate(card, answers)
        previous = load_guard_inputs(conn, card.id)
        saved = {answer.question_id: answer for answer in previous.answers[previous.inherited_answer_count:]}
        for question_id, answer in received.items():
            if question_id in saved and saved[question_id].model_copy(update={"answered_at": None}) != answer:
                raise conflict("answer_already_submitted")
        additions = [answer for question_id, answer in received.items() if question_id not in saved]
        if not additions and previous.answer_next_ids:
            return _replay(conn, customer_id, card, previous)
        if card.status not in {"proposed", "answered"} or (additions and card.status == "answered"):
            raise conflict()
        hold = _hold_for_card(conn, customer_id, card)
        now = clock.now(conn)
        if card.expires_at is not None and now >= card.expires_at:
            raise conflict()
        if not additions and (
            not hold or not previous.questionnaire_complete or (hold.earliest_reeval_at and now < hold.earliest_reeval_at)
        ):
            return AnswerResult(card, [])
        complete = bool(fields) and fields.keys() <= (saved.keys() | received.keys())
        conversation = assessment_messages(conn, customer_id, previous) if card.kind == "questionnaire" else []

    # Keep network work outside the SQLite write lock. Persist messages and
    # their answers only if this card and its input snapshot are still current.
    messages = []
    typed = []
    for answer in additions if card.kind == "questionnaire" else ():
        question, options, _ = fields[answer.question_id]
        message = s.ConversationMessage(
            id=f"m-{uuid4().hex}", role="customer",
            text=f"{question}\n{answer.other_text or options[answer.option_id]}", at=now,
        )
        messages.append(message)
        if answer.other_text is not None:
            typed.append(message)

    result, status = previous.semantic, previous.semantic_status
    if typed or (additions and card.kind == "questionnaire" and status == "not_run"):
        result, status = semantic.extract([*conversation, *typed], mode, runtime, model_id)
    if status == "no_context" and ("purpose" in saved or "purpose" in received):
        result = s.SemanticResult(
            scam_type="none", llm_level="low",
            model_version=semantic.OFFLINE_VERSION if mode == "offline" else model_id,
        )
        status = "sufficient"

    with storage.write() as conn:
        current = owned_card(conn, customer_id, card_id)
        current_inputs = load_guard_inputs(conn, card_id)
        if current != card or current_inputs != previous:
            if not additions and current_inputs.answer_next_ids:
                return _replay(conn, customer_id, current, current_inputs)
            raise conflict()
        hold = _hold_for_card(conn, customer_id, card)
        now = clock.now(conn)
        if card.expires_at is not None and now >= card.expires_at:
            raise conflict()
        for message in messages:
            message.at = now
            bank.add_message(conn, customer_id, message)
        inputs = previous.model_copy(update={
            "answers": [*previous.answers, *(answer.model_copy(update={"answered_at": now}) for answer in additions)],
            "questionnaire_complete": complete,
            "semantic": result,
            "semantic_status": status,
            "message_ids": [message.id for message in [*conversation, *typed]],
        })
        if complete:
            card.status = "answered"
            card.required = False
        next_cards = []
        if card.kind == "questionnaire" and card.proposal is not None and (hold or complete):
            next_cards = _advance(conn, customer_id, card, inputs, hold, now)
        if not hold or hold.release_policy == "teller_only" or hold.status == "released":
            inputs.answer_next_ids = [item.id for item in next_cards]
        save_guard_inputs(conn, card.id, inputs)
        bank.save_card(conn, customer_id, card)
        return AnswerResult(card, next_cards)
