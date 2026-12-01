"""Role-scoped endpoints for tellers and trusted contacts."""

from contextlib import closing
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import schemas as s
from app.cards import service as cards, storage
from app.cards.auth import Authorization, _token
from app.core import bank, db

from . import actions, contacts, service

router = APIRouter()
CaseStatus = Literal["open", "released", "kept", "reported"]


def teller_identity(authorization: Authorization = None) -> str:
    token = _token(authorization)
    prefix, _, teller_id = token.partition("-")
    if prefix == "teller" and teller_id:
        with closing(db.connect()) as conn:
            if conn.execute("SELECT 1 FROM teller_identities WHERE id = ?", (teller_id,)).fetchone():
                return teller_id
    raise HTTPException(403, "這項操作需要行員身分")


def contact_identity(authorization: Authorization = None) -> str:
    token = _token(authorization)
    prefix, _, customer_id = token.partition("-")
    if prefix == "contact" and customer_id:
        with closing(db.connect()) as conn:
            if bank.get_customer(conn, customer_id) is not None:
                return customer_id
    raise HTTPException(403, "這項操作需要信任聯絡人身分")


Teller = Annotated[str, Depends(teller_identity)]
Contact = Annotated[str, Depends(contact_identity)]


class NoteRequest(BaseModel):
    note: str


class FeedbackRequest(BaseModel):
    feedback: Literal["correct", "false_positive"]


@router.get("/teller/cases")
def list_cases(teller: Teller, status: CaseStatus | None = None) -> list[s.Case]:
    with closing(db.connect()) as conn:
        return service.list_cases(conn, status)


@router.get("/teller/cases/{case_id}")
def get_case(case_id: str, teller: Teller) -> s.Case:
    with closing(db.connect()) as conn:
        case = actions.get_case(conn, case_id)
        case.conversation = bank.list_messages(conn, case.customer_id)
        return case


@router.post("/teller/cases/{case_id}/release")
def release(case_id: str, body: s.ReleaseRequest, teller: Teller) -> s.Case:
    with storage.write() as conn:
        case, hold, target = actions.release(conn, case_id, teller, body)
        cards.prepare_teller_confirm(conn, hold, target)
        return case


@router.post("/teller/cases/{case_id}/keep")
def keep(case_id: str, body: NoteRequest, teller: Teller) -> s.Case:
    with storage.write() as conn:
        return actions.disposition(conn, case_id, teller, "keep", body.note.strip())


@router.post("/teller/cases/{case_id}/report")
def report(case_id: str, body: NoteRequest, teller: Teller) -> s.Case:
    with storage.write() as conn:
        return actions.disposition(conn, case_id, teller, "report", body.note.strip())


@router.post("/teller/cases/{case_id}/feedback")
def feedback(case_id: str, body: FeedbackRequest, teller: Teller) -> s.Case:
    with storage.write() as conn:
        return actions.feedback(conn, case_id, teller, body.feedback)


@router.get("/contact/notifications")
def notifications(customer_id: Contact) -> list[s.ContactNotification]:
    with closing(db.connect()) as conn:
        return contacts.list_notifications(conn, customer_id)


@router.post("/contact/notifications/{notification_id}/flag")
def flag(notification_id: str, customer_id: Contact) -> dict[str, bool]:
    with storage.write() as conn:
        actions.flag(conn, customer_id, notification_id)
        return {"ok": True}
