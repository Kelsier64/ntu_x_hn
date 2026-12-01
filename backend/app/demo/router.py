"""Presenter controls for the simulated bank."""

import sqlite3
from contextlib import closing
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.cards import storage
from app.cards.auth import demo_identity
from app.core import clock, db, seed

router = APIRouter(prefix="/demo", dependencies=[Depends(demo_identity)])


class ResetRequest(BaseModel):
    scenario: seed.Scenario = "baseline"


class ClockRequest(BaseModel):
    advance_minutes: int = Field(strict=True, ge=-(2**63), lt=2**63)


class ConfigRequest(BaseModel):
    cooldown_seconds: int = Field(strict=True, ge=0)


def _customers(conn: sqlite3.Connection):
    scenario = conn.execute("SELECT scenario FROM demo_state WHERE id = 1").fetchone()["scenario"]
    customers = [dict(row) for row in conn.execute("SELECT id, name FROM customers ORDER BY id")]
    for customer in customers:
        if customer["id"] == seed.ELDER_CUSTOMER_ID:
            customer["scenario"] = scenario
    return customers


@router.post("/reset")
def reset_demo(request: ResetRequest = ResetRequest()):
    with storage.write() as conn:
        # Workflow tables cascade from the cards, holds, watchlist and customers
        # deleted by seed.reset. Both storage.write and db.connect enforce FKs.
        seed.reset(conn, request.scenario)
        return {"ok": True, "customers": _customers(conn)}


@router.post("/clock")
def advance_clock(request: ClockRequest):
    with storage.write() as conn:
        try:
            now = clock.advance(conn, request.advance_minutes)
            now + timedelta(seconds=clock.get_cooldown_seconds(conn))
        except OverflowError as error:
            raise HTTPException(422, "Advance would put the clock or cooldown outside the supported date range") from error
        return {"now": clock.timestamp(now)}


@router.put("/config")
def configure_demo(request: ConfigRequest):
    with storage.write() as conn:
        try:
            clock.now(conn) + timedelta(seconds=request.cooldown_seconds)
        except OverflowError as error:
            raise HTTPException(422, "Cooldown would end outside the supported date range") from error
        clock.set_cooldown_seconds(conn, request.cooldown_seconds)
        return {"ok": True}


@router.get("/state")
def demo_state():
    with closing(db.connect()) as conn, db.atomic(conn):
        return {
            "now": clock.timestamp(clock.now(conn)),
            "cooldown_seconds": clock.get_cooldown_seconds(conn),
            "customers": _customers(conn),
        }
