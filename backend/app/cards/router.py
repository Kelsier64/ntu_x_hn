from contextlib import closing
from functools import partial
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ConfigDict
from starlette.concurrency import run_in_threadpool

from app import schemas as s
from app.agent.router import ChatRequest, get_proposer, get_runtime, run_turn
from app.agent.tools import Proposer
from app.config import model_id_for
from app.core import bank, db
from app.llm import ModelProvider, OpenAICredentialsError

from . import actions, answers, storage, uploads
from .auth import Customer

router = APIRouter()


@router.post("/cards/{card_id}/answer")
def answer(
    card_id: str, body: s.AnswerRequest, request: Request, customer_id: Customer,
    proposer: Annotated[Proposer, Depends(get_proposer)],
    runtime: Annotated[ModelProvider, Depends(get_runtime)],
) -> answers.AnswerResult:
    mode = request.app.state.ai_mode
    if body.free_text is not None:
        with closing(db.connect()) as conn:
            card = actions.owned_card(conn, customer_id, card_id)
            if not card.allow_free_text or card.kind == "verify":
                raise actions.conflict()
    if body.answers or body.free_text is None:
        result = answers.submit(
            customer_id, card_id, body.answers, mode=mode, runtime=runtime, model_id=model_id_for(mode),
        )
        if body.free_text is None:
            return result
        next_cards = {card.id: card for card in result.next_cards}
    else:
        next_cards = {}
    for event in run_turn(ChatRequest(text=body.free_text, card_id=card_id), customer_id, proposer, mode, runtime):
        if event.type == "error":
            if event.data["code"] == "openai_credentials":
                raise OpenAICredentialsError
            raise HTTPException(422, event.data["message"])
        if event.type in {"card", "card.updated"} and event.data["id"] != card_id:
            card = s.Card.model_validate(event.data)
            next_cards[card.id] = card
    with closing(db.connect()) as conn:
        return answers.AnswerResult(actions.owned_card(conn, customer_id, card_id), list(next_cards.values()))


class ConfirmBody(s.ConfirmRequest):
    model_config = ConfigDict(extra="forbid")


@router.post("/actions/{card_id}/confirm", response_model=s.ConfirmResult, openapi_extra={
    "requestBody": {"required": True, "content": {"application/json": {"schema": ConfirmBody.model_json_schema()}}},
})
async def confirm(
    card_id: str, request: Request, customer_id: Customer,
    runtime: Annotated[ModelProvider, Depends(get_runtime)],
):
    try:
        body = ConfirmBody.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, "請提供交易版本與重送識別碼") from None
    operation = partial(actions.confirm, customer_id=customer_id, card_id=card_id, request=body)
    return await run_in_threadpool(actions.with_release_evidence, operation, mode=request.app.state.ai_mode, runtime=runtime)


@router.post("/actions/{card_id}/cancel")
def cancel(card_id: str, customer_id: Customer):
    with storage.write() as conn:
        return {"card": actions.cancel(conn, customer_id, card_id)}


def _customer(conn, customer_id):
    customer = bank.get_customer(conn, customer_id)
    if customer is None:
        raise HTTPException(403, "找不到此客戶")
    return dict(customer)


@router.get("/me/summary")
def summary(customer_id: Customer):
    with closing(db.connect()) as conn:
        customer = _customer(conn, customer_id)
        customer["elder_mode"] = bool(customer["elder_mode"])
        customer["trusted_contact"] = json.loads(customer["trusted_contact"]) if customer["trusted_contact"] else None
        return {
            "customer": customer,
            "accounts": [dict(account) for account in bank.list_accounts(conn, customer_id)],
            "recent_transactions": [dict(row) for row in bank.list_transactions(conn, customer_id, limit=10)],
        }


@router.post("/uploads")
async def upload(request: Request, customer_id: Customer):
    return await uploads.upload(request, customer_id)
