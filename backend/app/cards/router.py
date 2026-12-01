from contextlib import closing
import json

from fastapi import APIRouter, HTTPException, Request
from pydantic import ConfigDict
from starlette.concurrency import run_in_threadpool

from app import schemas as s
from app.core import bank, db

from . import actions, storage, uploads
from .auth import Customer

router = APIRouter()


class ConfirmBody(s.ConfirmRequest):
    model_config = ConfigDict(extra="forbid")


@router.post("/actions/{card_id}/confirm", response_model=s.ConfirmResult, openapi_extra={
    "requestBody": {"required": True, "content": {"application/json": {"schema": ConfirmBody.model_json_schema()}}},
})
async def confirm(card_id: str, request: Request, customer_id: Customer):
    try:
        body = ConfirmBody.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, "請提供交易版本與重送識別碼") from None
    return await run_in_threadpool(_confirm, card_id, body, customer_id)


def _confirm(card_id: str, body: ConfirmBody, customer_id: str):
    with storage.write() as conn:
        return actions.confirm(conn, customer_id, card_id, body)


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
