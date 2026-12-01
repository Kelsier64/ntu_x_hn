"""Read the transactional event outbox as role-scoped server-sent events."""

import asyncio
import logging
from contextlib import closing
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.cards import answers
from app.cards.auth import Authorization, customer_identity
from app.cases.router import contact_identity, teller_identity
from app.core import bank, db

router = APIRouter()
log = logging.getLogger(__name__)
POLL_SECONDS = 0.5


def _latest():
    with closing(db.connect()) as conn:
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'stream_events'").fetchone()
        return row["seq"] if row else 0


def _read(channel, recipient, cursor):
    with closing(db.connect()) as conn:
        return conn.execute(
            """SELECT id, type, data FROM stream_events
               WHERE channel = ? AND recipient = ? AND id > ? ORDER BY id LIMIT 100""",
            (channel, recipient, cursor),
        ).fetchall()


async def _stream(request, channel, recipient, cursor):
    yield ": connected\n\n"
    idle = 0
    while not await request.is_disconnected():
        rows = await run_in_threadpool(_read, channel, recipient, cursor)
        if rows:
            idle = 0
            for row in rows:
                cursor = row["id"]
                yield f"id: {cursor}\nevent: {row['type']}\ndata: {row['data']}\n\n"
            continue
        idle += POLL_SECONDS
        if idle >= 15:
            yield ": keepalive\n\n"
            idle = 0
        await asyncio.sleep(POLL_SECONDS)


@router.get("/events")
def events(
    request: Request, channel: Literal["customer", "teller", "contact"],
    authorization: Authorization = None,
    last_event_id: Annotated[int | None, Header(ge=0, le=2**63 - 1)] = None,
):
    if channel == "customer":
        recipient = customer_identity(authorization)
        with closing(db.connect()) as conn:
            if bank.get_customer(conn, recipient) is None:
                raise HTTPException(403, "找不到這個客戶身分")
    elif channel == "contact":
        recipient = contact_identity(authorization)
    else:
        teller_identity(authorization)
        recipient = ""
    latest = _latest()
    cursor = latest if last_event_id is None else min(latest, last_event_id)
    return StreamingResponse(
        _stream(request, channel, recipient, cursor), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def watch_cooldowns():
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            await run_in_threadpool(answers.process_due_cooldowns)
        except Exception:
            log.exception("Could not advance due cooldowns")
