"""In-process replay of the simulated bank. All overrides live in this runner."""

from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import guard, schemas as s
from app.agent.router import router as chat_router
from app.agent.tools import external_text
from app.cards import answers, service, storage
from app.cards.router import router as cards_router
from app.cases.router import router as cases_router
from app.core import bank, clock, db, seed
from app.demo.router import router as demo_router
from app.guard.evaluate import _scoring_band
from app.guard.questions import ALL_QUESTIONS
from app.guard.semantic import has_strong_keyword
from app.guard.settings import LIMITS, WINDOWS
from app.verify.router import router as verify_router

CUSTOMER = seed.ELDER_CUSTOMER_ID
ACCOUNT = seed.ELDER_ACCOUNT_ID
KEY = seed.BANK_CODE
PAYEES = {
    "private": seed.CAR_ACCOUNT_NO, "scam_demo": seed.SCAM_ACCOUNT_NO,
    "rent": seed.LANDLORD_ACCOUNT_NO, "school": seed.SCHOOL_ACCOUNT_NO,
    "hospital": seed.HOSPITAL_ACCOUNT_NO, "suspicious": seed.SUSPICIOUS_ACCOUNT_NO,
    "formal_alert": seed.FORMAL_ALERT_ACCOUNT_NO, "second": "900000009002",
    "tax": "900000009003", "company": "900000009004",
}
DEMO, AUTH, TELLER = ({"Authorization": f"Bearer {token}"} for token in ("demo", f"cust-{CUSTOMER}", "teller-1"))
MODEL = "human-authored-semantic-fixtures-v1"
REAL_EVALUATE = guard.evaluate


@dataclass
class Effort:
    answers: int = 0
    rounds: int = 0

    def submit(self, client, case, card):
        values = answers_for(case, [q.id for q in card.questions])
        self.answers += len(values)
        self.rounds += 1
        return send_answers(client, card, values)

app = FastAPI()
app.state.ai_mode = "offline"
for router in (chat_router, cards_router, cases_router, demo_router, verify_router):
    app.include_router(router)


def evaluator(version, policy):
    def evaluate(proposal, ctx):
        if not isinstance(proposal, s.TransferProposal):
            return REAL_EVALUATE(proposal, ctx)
        updates = {}
        if version < 4:
            # Reuse the guard's keyword fallback for v3, only when a keyword hits.
            keyword = version == 3 and has_strong_keyword(ctx.conversation)
            updates.update(semantic=None, semantic_status="failed" if keyword else "not_run")
        if version < 3:
            updates.update(answers=[])
        if version <= 1:
            updates.update(transfers_to_payee_24h=0)
        if policy == "A" and ctx.stage == "reevaluate":
            # The backend still sees the questionnaire as complete and escalates at the deadline.
            updates.update(questionnaire_complete=False)
        result = REAL_EVALUATE(proposal, ctx.model_copy(update=updates))
        if result.layer == 1 or version == 4:
            return result

        reasons = result.reasons
        if version == 0:
            return result.model_copy(update={"reasons": [], "score": 0, "decision": "allow",
                                             "release_policy": None, "background_question": False})
        if version == 1:
            # With a teller grant the guard recomputes R02 from post-grant events.
            # Re-evaluate its single-payment counterpart using the same customer baseline.
            baseline = (LIMITS["short_history_baseline"] if ctx.customer.history_days < WINDOWS["history_days"]
                        else ctx.customer.max_single_transfer)
            excluded = {"R03"}
            if ctx.release is not None and proposal.amount <= baseline * LIMITS["amount_multiplier"]:
                excluded.add("R02")
            reasons = [reason for reason in reasons if reason.code not in excluded]
        score = sum(reason.points for reason in reasons)
        fallback = any(reason.code == "L3:keyword_fallback" for reason in reasons)
        decision, release_policy = _scoring_band(score, fallback)
        if any(reason.code.startswith("L2:") for reason in reasons):
            if decision != "reject":
                decision = "cooldown"
            release_policy = result.release_policy
        return result.model_copy(update={
            "reasons": reasons, "score": score, "decision": decision,
            "release_policy": release_policy, "background_question": False,
            "semantic_status": "not_run", "semantic_level": None,
            "layer": 2 if decision == "cooldown" and any(r.code.startswith("L2:") for r in reasons) else 3,
        })
    return evaluate


def frozen_now(conn):
    minutes = conn.execute("SELECT clock_offset_minutes FROM demo_state WHERE id=1").fetchone()[0]
    return clock.DEMO_START + timedelta(minutes=minutes)


def reset_clock(conn):
    conn.execute("UPDATE demo_state SET clock_offset_minutes=0 WHERE id=1")


def checked(response):
    if not response.is_success:
        # Response bodies may contain a demo OTP. Keep them out of runner diagnostics.
        raise RuntimeError(f"HTTP {response.status_code} from {response.request.url.path}")
    return response.json()


def confirm(client, card, *, key="eval", headers=AUTH):
    return client.post(f"/actions/{card.id}/confirm", headers=headers, json={
        "proposal_version": card.proposal_version, "idempotency_key": key,
    })


def finish_confirm(client, response):
    result = confirm_result(response)
    if result.status == "needs_verification":
        verify_id = result.next_card.id
        response = client.post(f"/verify/{verify_id}", headers=AUTH, json={
            "code": checked(client.get(f"/demo/otp/{verify_id}", headers=DEMO))["code"],
        })
        result = confirm_result(response)
    return result


def confirm_result(response):
    if response.status_code == 409:
        body = response.json()
        if body.get("status") == "rejected":
            return s.ConfirmResult.model_validate(body)
        if isinstance(detail := body.get("detail"), dict) and detail.get("code") == "hold_open":
            return s.ConfirmResult(status="held", card=s.Card.model_validate(detail["cards"][0]))
    return s.ConfirmResult.model_validate(checked(response))


def advance(client, minutes):
    checked(client.post("/demo/clock", json={"advance_minutes": minutes}, headers=DEMO))


def add_payee(client, target):
    draft = service.propose(CUSTOMER, s.AddPayeeProposal(
        bank_code=KEY, account_no=PAYEES[target], nickname=target,
    ), "agent")
    if finish_confirm(client, confirm(client, draft)).status != "executed":
        raise RuntimeError(f"Could not set up synthetic payee {target}")
    with closing(db.connect()) as conn:
        return next(p["id"] for p in bank.list_payees(conn, CUSTOMER) if p["account_no"] == PAYEES[target])


def setup(client, case):
    tx = case.transaction
    with storage.write() as conn:
        seed.reset(conn)
        clock.set_cooldown_seconds(conn, 60)
        for target, name, kind in (("second", "蘇序竹", "individual"), ("tax", "禾原稅務", "institution"),
                                   ("company", "島原工程", "company")):
            conn.execute("INSERT INTO account_directory VALUES (?, ?, ?, ?)", (KEY, PAYEES[target], name, kind))
        conn.execute("INSERT INTO institution_registry VALUES (?, ?)", (KEY + PAYEES["tax"], "禾原稅務"))
    payee = seed.LANDLORD_PAYEE_ID if tx.payee == "rent" else add_payee(client, tx.payee)
    if tx.payee != "rent":
        advance(client, 1440 + tx.extra_age_minutes)
    if tx.raise_limit:
        draft = service.propose(CUSTOMER, s.ChangeLimitProposal(account_id=ACCOUNT, new_daily_limit=650_000), "agent")
        if finish_confirm(client, confirm(client, draft)).status != "executed":
            raise RuntimeError("Could not set up the synthetic limit")
    with storage.write() as conn:
        now = clock.now(conn)
        if tx.watchlist:
            conn.execute("INSERT INTO watchlist VALUES (?, ?)", (KEY + PAYEES[tx.payee], tx.watchlist))
        if tx.predeclare:
            bank.add_predeclaration(conn, CUSTOMER, s.Predeclaration(
                payee_key=KEY + PAYEES[tx.payee], amount=tx.amount, declared_at=now - timedelta(days=2),
            ))
        bank.add_message(conn, CUSTOMER, s.ConversationMessage(id="turn", role="customer", text=case.script, at=now))
        if case.screenshot:
            bank.add_message(conn, CUSTOMER, s.ConversationMessage(
                id="image", role="external", text=json.dumps(external_text("screenshot", case.screenshot),
                                                                 ensure_ascii=False), at=now,
            ))
    return s.TransferProposal(from_account_id=ACCOUNT, payee_id=payee, amount=tx.amount, purpose=case.purpose)


def semantic_fixture(case):
    if case.semantic_status == "failed":
        return {"semantic_status": "failed"}
    if case.semantic_status == "no_context":
        return {"semantic_status": "no_context"}
    result = s.SemanticResult.model_validate({
        "scam_type": "none", "llm_level": "low", **case.semantic, "model_version": MODEL,
    })
    return {"semantic": result, "semantic_status": case.semantic_status}


def answers_for(case, fields):
    defaults = {"purpose": "private_purchase", "relationship": "in_person", "romance_meeting": "met"}
    return [s.Answer(question_id=q, option_id=case.answers.get(q, defaults.get(q, "no"))) for q in fields]


def find_card(kind, *, hold_id=None):
    with closing(db.connect()) as conn:
        return next(card for card in bank.list_cards(conn, CUSTOMER, status="proposed")
                    if card.kind == kind and card.hold_id == hold_id)


def read_hold(hold_id):
    with closing(db.connect()) as conn:
        return bank.get_hold(conn, hold_id, customer_id=CUSTOMER)


def send_answers(client, card, values):
    body = {"answers": [value.model_dump(mode="json", exclude_none=True) for value in values]}
    result = checked(client.post(f"/cards/{card.id}/answer", headers=AUTH, json=body))
    return [s.Card.model_validate(item) for item in result["next_cards"]]


def teller_disposition(client, case, card):
    hold = read_hold(card.hold_id)
    endpoint = f"/teller/cases/{hold.case_id}"
    if case.disposition == "deny":
        checked(client.post(endpoint + "/keep", headers=TELLER, json={"note": "模擬核實：收款要求涉嫌詐騙"}))
        return None, "teller_denied"
    record = checked(client.get(endpoint, headers=TELLER))
    advance(client, 1)
    checked(client.post(endpoint + "/release", headers=TELLER, json={
        "reason": "模擬核實：獨立文件確認付款用途和收款人", "proposal_version": record["proposal_version"],
        "verified_reasons": sorted({reason["code"] for reason in record["reasons"] if reason["code"].startswith("R")}),
    }))
    if case.scenario == "model_correction":
        checked(client.post(endpoint + "/feedback", headers=TELLER, json={"feedback": "false_positive"}))
    return find_card("confirm", hold_id=hold.id), None


def customer_path(client, case, version, card, effort):
    if card.kind == "questionnaire":
        card, = effort.submit(client, case, card)
    if card.kind == "info":
        return "hard_blocked", False, 0
    r16 = False
    if card.kind == "cooldown":
        if case.disposition in {"cancel", "abandon"}:
            checked(client.post(f"/actions/{card.id}/cancel", headers=AUTH))
            return case.disposition, False, 0
        form = find_card("questionnaire", hold_id=card.hold_id)
        if version >= 3:
            effort.submit(client, case, form)
        else:
            # These versions have no questions. Record the workflow prerequisite only.
            with storage.write() as conn:
                form.status = "answered"
                form.required = False
                inputs = service.load_guard_inputs(conn, form.id)
                inputs.questionnaire_complete = True
                bank.save_card(conn, CUSTOMER, form)
                service.save_guard_inputs(conn, form.id, inputs)
        if read_hold(card.hold_id).release_policy == "reevaluate":
            advance(client, 2)
            # Exercise the backend's due-cooldown worker before polling. In versions
            # without questions, polling alone would recalculate form completeness.
            answers.process_due_cooldowns()
            cards = send_answers(client, form, [])
            card = next((item for item in cards if item.kind == "confirm"), card)
            r16 = card.kind == "confirm" and any(reason.code == "R16" and reason.points < 0 for reason in card.guard.reasons)
        if card.kind == "cooldown":
            if case.disposition not in {"deny", "release"}:
                return "pending", False, 0
            card, terminal = teller_disposition(client, case, card)
            if terminal:
                return terminal, False, 0
    result = finish_confirm(client, confirm(client, card))
    if result.status == "executed":
        with closing(db.connect()) as conn:
            row = conn.execute("""SELECT amount FROM transactions
                WHERE id = ? AND from_account_id = ? AND kind = 'transfer' AND status = 'completed'""",
                (result.transaction_id, ACCOUNT)).fetchone()
        if row is None or row["amount"] != card.proposal.amount:
            raise RuntimeError("Confirm reported execution without the expected ledger debit")
        return "paid", r16, row["amount"]
    return ("hard_blocked" if result.status == "rejected" else "pending"), False, 0


def fair_comparison(case, proposal):
    """Hold the full input constant and change only how free text is interpreted."""
    values = answers_for(case, case.fair_questions)
    with closing(db.connect()) as conn:
        ctx = service.build_context(conn, CUSTOMER, proposal, "propose", inputs=service.GuardInputs(
            answers=values, questionnaire_complete=True, **semantic_fixture(case),
        ))
    return {method: {
        "decision": (result := evaluator(version, "B")(proposal, ctx)).decision,
        "score": result.score, "intervention": result.decision in {"cooldown", "step_up", "reject"},
        "rules": [reason.code for reason in result.reasons],
    } for method, version in (("questionnaire_keywords", 3), ("questionnaire_semantic_fixture", 4))}


def replay(case, version, policy, *, measure_timing=False):
    evaluate = evaluator(version, policy)
    elapsed_ms = []

    def timed_evaluate(proposal, ctx):
        start = perf_counter_ns()
        result = evaluate(proposal, ctx)
        if isinstance(proposal, s.TransferProposal):
            elapsed_ms.append((perf_counter_ns() - start) / 1_000_000)
        return result

    with (
        TemporaryDirectory(prefix="ntu-eval-") as tmp,
        patch.object(db, "project_path", return_value=Path(tmp) / "ledger.sqlite3"),
        patch.object(clock, "reset_clock", reset_clock),
        patch.object(seed, "reset_clock", reset_clock),  # seed imports it by name
        patch.object(clock, "now", frozen_now),
        patch.object(guard, "evaluate", timed_evaluate if measure_timing else evaluate),
        TestClient(app) as client,
    ):
        proposal = setup(client, case)
        fixture = semantic_fixture(case) if version == 4 else {}
        if case.draft_label == "system":
            from .system import run_system
            return {"system": run_system(client, case, proposal, fixture, version)}
        fair = fair_comparison(case, proposal) if version == 4 and policy == "B" and case.fair_questions else None
        with closing(db.connect()) as conn:
            last_setup_audit = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()[0]
        states = []
        paid = 0
        r16 = False
        effort = Effort()
        for payment in (proposal.amount, *case.transaction.installments):
            if states:
                if states[-1] != "paid":
                    break
                advance(client, case.transaction.installment_gap_minutes)
            draft = service.propose(CUSTOMER, proposal.model_copy(update={"amount": payment}), "agent", **fixture)
            state, release, amount = customer_path(client, case, version, draft, effort)
            states.append(state)
            r16 |= release
            paid += amount
        with closing(db.connect()) as conn:
            teller_required = bool(bank.list_cases(conn, customer_id=CUSTOMER))
            rows = conn.execute("""SELECT json_extract(data, '$.guard') FROM audit_log
                WHERE id > ? AND action IN ('proposal_evaluated', 'care_evaluated',
                    'confirmation_evaluated', 'verification_evaluated') ORDER BY id""", (last_setup_audit,)).fetchall()
        traces = [json.loads(row[0]) for row in rows if row[0] is not None]
        return {
            "terminal": states[-1], "paid_amount": paid, "payments": states, "r16_released_and_paid": r16,
            "held": any(d["decision"] in {"cooldown", "reject"} for d in traces),
            "intervention": any(d["decision"] in {"step_up", "cooldown", "reject"} for d in traces),
            "effort": {"answers": effort.answers, "rounds": effort.rounds, "teller_required": teller_required},
            "guard_latency_ms": elapsed_ms,
            "scores": list(dict.fromkeys(d["score"] for d in traces)),
            "rules": sorted({r["code"] for d in traces for r in d["reasons"]}), "fair_comparison": fair,
        }
