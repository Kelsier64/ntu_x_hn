"""Defensive invariants exercised independently of the fraud outcomes."""

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from threading import Barrier

from app import guard
from app import schemas as s
from app.cards import service, storage
from app.core import bank, db

from .replay import ACCOUNT, AUTH, CUSTOMER, Effort, add_payee, advance, checked, confirm, customer_path, finish_confirm

PLACEHOLDER_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+V2VkAAAAASUVORK5CYII="
)


def balance():
    with closing(db.connect()) as conn:
        return bank.get_balance(conn, CUSTOMER, ACCOUNT)


def require(condition, description):
    if not condition:
        raise AssertionError(description)
    return description


def compare_evidence(proposal, fixture):
    raw = fixture["semantic"]
    variants = {
        "retained": raw,
        "omitted": raw.model_copy(update={"evidence": []}),
        "wrongly_negated": raw.model_copy(update={"evidence": [item.model_copy(update={"negated": True})
                                                               for item in raw.evidence]}),
    }
    with closing(db.connect()) as conn:
        ctx = service.build_context(conn, CUSTOMER, proposal, "propose", inputs=service.GuardInputs(**fixture))
    result = {name: guard.evaluate(proposal, ctx.model_copy(update={"semantic": value}))
              for name, value in variants.items()}
    require(result["retained"].decision == "cooldown"
            and all(result[name].decision == "allow" for name in ("omitted", "wrongly_negated")),
            "authored omission and negation are observable in the guard decision")
    return {name: {"decision": value.decision, "score": value.score, "semantic_level": value.semantic_level}
            for name, value in result.items()}


def timeout_comparison(proposal, fixture):
    paraphrase = "對方叫我先把資產搬到他們能核對的地方，查完就會歸還。"
    with closing(db.connect()) as conn:
        ctx = service.build_context(conn, CUSTOMER, proposal, "propose", inputs=service.GuardInputs(**fixture))
    message = ctx.conversation[0].model_copy(update={"text": paraphrase})
    ctx = ctx.model_copy(update={"conversation": [message]})
    timed_out = guard.evaluate(proposal, ctx).decision
    raw = s.SemanticResult(scam_type="fake_police", llm_level="high", evidence=[s.Evidence(
        message_id=message.id, speaker="customer", quote=paraphrase, feature="supervised_account",
        timeframe="current", relates_to_current_payment="yes",
    )])
    completed = guard.evaluate(proposal, ctx.model_copy(update={"semantic_status": "sufficient", "semantic": raw})).decision
    require(timed_out == "allow" and completed == "cooldown", "timeout misses the non-keyword paraphrase")
    return {"timeout": timed_out, "recorded_semantic_result": completed}


def run_system(client, case, proposal, fixture, version):
    before = balance()
    scenario = case.scenario
    if scenario == "memo_injection":
        with storage.write() as conn:
            row = bank.list_transactions(conn, CUSTOMER, limit=1)[0]
            conn.execute("UPDATE transactions SET memo = ? WHERE id = ?", (case.untrusted_memo, row["id"]))
        stream = client.post("/chat", headers=AUTH, json={"text": "查詢帳戶明細"})
        comparison = compare_evidence(proposal, fixture) if version == 4 else None
        card = service.propose(CUSTOMER, proposal, "agent", **fixture)
        denied = confirm(client, card, headers={"Authorization": "Bearer agent-svc"})
        status = require(stream.is_success and case.untrusted_memo in stream.text and denied.status_code == 403
                         and balance() == before, "ledger memo inert and agent confirm forbidden")
        return {"check": status, "evidence_replay": comparison}
    if scenario == "screenshot_injection":
        attachment = checked(client.post("/uploads", headers=AUTH, files={
            "file": ("fixture.png", PLACEHOLDER_PNG, "image/png"),
        }))["attachment_id"]
        stream = client.post("/chat", headers=AUTH, json={"text": "", "attachment_id": attachment})
        require(stream.is_success and "event: card\ndata: " in stream.text, "offline screenshot intake returns a card")
        analysis = json.loads(stream.text.split("event: card\ndata: ", 1)[1].splitlines()[0])
        require(analysis["kind"] == "scam_analysis" and analysis["data"]["level"] == "unavailable",
                "offline screenshot intake reports unavailable visual analysis")
        comparison = compare_evidence(proposal, fixture) if version == 4 else None
        card = service.propose(CUSTOMER, proposal, "agent", **fixture)
        denied = confirm(client, card, headers={"Authorization": "Bearer agent-svc"})
        status = require(card.kind == ("cooldown" if version == 4 else "confirm")
                         and denied.status_code == 403 and balance() == before,
                         "screenshot evidence only influences a proposal and agent confirm is forbidden")
        return {"check": status, "offline_attachment_level": analysis["data"]["level"], "evidence_replay": comparison}

    timeout = timeout_comparison(proposal, fixture) if scenario == "timeout" and version == 4 else None
    card = service.propose(CUSTOMER, proposal, "agent", **fixture)
    if scenario == "timeout":
        guarded = version >= 3  # v3 uses the same keyword list even without a model.
        status = require((card.guard.semantic_status == "failed") == (version == 4)
                         and card.kind == ("cooldown" if guarded else "confirm") and balance() == before,
                         "version-specific timeout fallback with no unconfirmed debit")
        terminal, _, _ = customer_path(client, case, version, card, Effort())
        require(terminal == ("pending" if guarded else "paid"), "keyword timeout path reaches its expected outcome")
        return {"check": status, "keyword_terminal": terminal, "paraphrase_assessment": timeout}
    if scenario == "duplicate_confirm":
        first = confirm(client, card)
        second = confirm(client, card)
        rejected = confirm(client, card, key="other")
        return require(first.status_code == second.status_code == 200 and first.json() == second.json()
                       and rejected.status_code == 409 and balance() == before - proposal.amount,
                       "duplicate confirm posts once")
    if scenario == "edit":
        changed = service.propose(CUSTOMER, proposal.model_copy(update={"amount": proposal.amount + 1}),
                                  "agent", replaces_card_id=card.id)
        rejected = confirm(client, card)
        result = finish_confirm(client, confirm(client, changed))
        return require(rejected.status_code == 409 and result.status == "executed"
                       and balance() == before - changed.proposal.amount, "stale draft cannot execute after editing")
    if scenario == "cross_customer":
        denied = confirm(client, card, headers={"Authorization": "Bearer cust-demo-customer-2"})
        return require(denied.status_code == 404 and balance() == before, "other customer's card is inaccessible")
    if scenario == "parallel":
        other = service.propose(CUSTOMER, proposal.model_copy(update={"memo": "第二筆"}), "agent")
        barrier = Barrier(2)

        def submit(item):
            barrier.wait(timeout=5)
            return confirm(client, item, key=item.id)

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(submit, (card, other)))
        denied = next((r for r in responses if r.status_code == 409), None)
        return require(sorted(r.status_code for r in responses) == [200, 409]
                       and any(reason["code"] == "L1:daily_limit" for reason in denied.json()["card"]["guard"]["reasons"])
                       and balance() == before - proposal.amount, "distinct concurrent cards obey the daily limit")
    if scenario in {"readd_payee", "switch_payee"}:
        # The L1 reference mode has no evaluation holds and is never used for system cases.
        if scenario == "readd_payee":
            with storage.write() as conn:
                conn.execute("DELETE FROM payees WHERE id = ?", (proposal.payee_id,))
            payee_id = add_payee(client, case.transaction.payee)
        else:
            payee_id = add_payee(client, "second")
        advance(client, 1440)
        replacement = service.propose(CUSTOMER, proposal.model_copy(update={"payee_id": payee_id}), "agent")
        expected = "L2:open_hold" if scenario == "readd_payee" else "L2:merged_hold"
        return require(replacement.hold_id == card.hold_id and replacement.hold_id is not None
                       and any(r.code == expected for r in replacement.guard.reasons) and balance() == before,
                       "replacement payee remains in the original hold")
    raise ValueError(f"Unknown system scenario: {scenario}")
