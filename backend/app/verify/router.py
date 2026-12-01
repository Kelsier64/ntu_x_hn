from contextlib import closing
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from starlette.concurrency import run_in_threadpool

from app import schemas as s
from app.cards import actions, storage
from app.cards.auth import Customer, demo_identity
from app.core import clock, db

from . import service

router = APIRouter()


class VerifyBody(s.VerifyRequest):
    model_config = ConfigDict(extra="forbid")


@router.post("/verify/{card_id}", response_model=s.ConfirmResult, openapi_extra={
    "requestBody": {"required": True, "content": {"application/json": {"schema": VerifyBody.model_json_schema()}}},
})
async def verify(card_id: str, request: Request, customer_id: Customer):
    # FastAPI's default validation response can echo the submitted code.
    try:
        body = VerifyBody.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, "請輸入六位數驗證碼") from None
    if re.fullmatch(r"[0-9]{6}", body.code) is None:
        raise HTTPException(422, "請輸入六位數驗證碼")
    return await run_in_threadpool(_verify, card_id, customer_id, body.code)


def _verify(card_id, customer_id, code):
    with storage.write() as conn:
        now = clock.now(conn)
        card = actions.owned_card(conn, customer_id, card_id)
        challenge = service.active_challenge(conn, card_id, now)
        if challenge is None:
            raise actions.conflict()
        if not service.check(conn, card_id, code, now=now):
            raise HTTPException(400, "驗證碼不符，請再試一次")
        parent = actions.owned_card(conn, customer_id, challenge["parent_id"])
        reservation = (challenge["release_hold_id"], challenge["release_at"]) if challenge["release_at"] else None
        status, body = actions.process(conn, customer_id, parent, now, verify=card, reservation=reservation)
        return JSONResponse(body, status_code=status)


@router.get("/demo/otp/{card_id}", dependencies=[Depends(demo_identity)])
def demo_otp(card_id: str):
    with closing(db.connect()) as conn:
        challenge = service.active_challenge(conn, card_id, clock.now(conn)) if storage.initialized(conn) else None
        if challenge is None:
            raise HTTPException(404, "目前沒有可用的驗證碼")
        return JSONResponse(
            {"code": challenge["code"], "expires_at": challenge["expires_at"]}, headers={"Cache-Control": "no-store"},
        )
