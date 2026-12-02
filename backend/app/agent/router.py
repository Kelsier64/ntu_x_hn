"""Authenticated chat, SSE serialization, and conversation history."""

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from functools import cache
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from app.bedrock import BedrockRuntime
from app.cases import service as cases
from app.config import AIMode, model_id_for
from app.core import bank, clock, db
from app.llm import BedrockProvider, ModelProvider, OpenAIProvider
from app.privacy import CODE_ONLY, VERIFICATION_CODE
from app.scam.display import ACKNOWLEDGE_LABEL, REPORT_LABEL
from app.schemas import Card, ConversationMessage, StreamEvent

from . import loop, offline
from .tools import AgentTools, CardsProposer, Proposer, ToolError

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    card_id: str | None = None
    attachment_id: str | None = None


class ChatHistory(BaseModel):
    messages: list[ConversationMessage]
    cards: list[Card]


def get_proposer() -> Proposer:
    return CardsProposer()


@cache
def _runtime_for(mode: AIMode) -> ModelProvider:
    return OpenAIProvider() if mode == "openai" else BedrockProvider(BedrockRuntime())


def get_runtime(request: Request) -> ModelProvider:
    return _runtime_for(request.app.state.ai_mode)


def _customer(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> str:
    if credentials:
        token = credentials.credentials
        if token.startswith("cust-"):
            customer_id = token.removeprefix("cust-")
            with closing(db.connect()) as conn:
                if bank.get_customer(conn, customer_id) is not None:
                    return customer_id
        elif token in {"agent-svc", "demo"} or token.startswith(("teller-", "contact-")):
            raise HTTPException(403, "Customer permission required")
    raise HTTPException(401, "Customer authentication required", headers={"WWW-Authenticate": "Bearer"})


Customer = Annotated[str, Depends(_customer)]


def _add_message(
    customer_id: str, message_id: str, role: Literal["customer", "agent"], text: str, *, at: datetime | None = None,
) -> None:
    with closing(db.connect()) as conn:
        bank.add_message(conn, customer_id, ConversationMessage(
            id=message_id, role=role, text=text, at=at if at is not None else clock.now(conn),
        ))


def _encode(event: StreamEvent) -> str:
    data = json.dumps(event.data, ensure_ascii=False)
    return f"event: {event.type}\ndata: {data}\n\n"


def _error(code: str, message: str) -> Iterator[StreamEvent]:
    yield StreamEvent(type="error", data={"code": code, "message": message})


def _card_events(customer_id: str, card: Card, context_card: Card | None) -> Iterator[StreamEvent]:
    updated = None
    companions = []
    if context_card is not None or card.kind == "cooldown":
        with closing(db.connect()) as conn:
            if context_card is not None:
                updated = bank.get_card(conn, context_card.id, customer_id=customer_id)
            if card.kind == "cooldown" and card.hold_id is not None:
                companions = [
                    other for other in bank.list_cards(conn, customer_id, status="proposed")
                    if other.kind == "questionnaire" and other.hold_id == card.hold_id
                    and other.proposal_version == card.proposal_version
                ]
    if updated is not None and updated.status != context_card.status:
        yield StreamEvent(type="card.updated", data=updated.model_dump(mode="json"))
        if updated.id == card.id:
            return
    for item in (card, *companions):
        yield StreamEvent(type="card", data=item.model_dump(mode="json"))


def _scam_option_reply(customer_id: str, card_id: str, text: str) -> Iterator[str | Card]:
    updated = None
    with closing(db.connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            card = bank.get_card(conn, card_id, customer_id=customer_id)
            if (card is not None and card.status == "proposed"
                    and (card.expires_at is None or card.expires_at > clock.now(conn))):
                if text == REPORT_LABEL:
                    cases.request_callback(conn, customer_id)
                updated = card.model_copy(update={"status": "answered"})
                bank.save_card(conn, customer_id, updated, expected_status="proposed")
    if updated is None:
        yield "這張判讀卡片已處理或已過期。若需要協助，您可以請我聯絡真人行員。"
    else:
        yield updated
        yield "已為您聯絡真人行員，請稍候。" if text == REPORT_LABEL else "好的，如果還有疑問，我可以再協助您。"


def _attachment_reply(tools: AgentTools, text: str, attachment_id: str) -> Iterator[str | Card | StreamEvent]:
    try:
        if tools.mode == "offline":
            yield from offline.reply(text, tools, attachment_id=attachment_id)
        else:
            yield tools.call("analyze_scam_content", {"text": text, "attachment_id": attachment_id})
    except ToolError as error:
        yield StreamEvent(type="error", data={"code": "attachment_unavailable", "message": str(error)})


def _turn_events(
    customer_id: str, customer_message_id: str, text: str, proposer: Proposer, mode: AIMode, runtime: ModelProvider,
    context_card: Card | None, attachment_id: str | None,
) -> Iterator[StreamEvent]:
    model_id = model_id_for(mode)
    if type(proposer) is CardsProposer:
        proposer = CardsProposer(mode=mode, runtime=runtime, model_id=model_id, message_id=customer_message_id)
    tools = AgentTools(
        customer_id, proposer, can_escalate=offline.wants_human(text), context_card=context_card,
        mode=mode, runtime=runtime, model_id=model_id,
    )
    if attachment_id is not None:
        reply = _attachment_reply(tools, text, attachment_id)
    elif context_card is not None and context_card.kind == "scam_analysis" and text in (REPORT_LABEL, ACKNOWLEDGE_LABEL):
        reply = _scam_option_reply(customer_id, context_card.id, text)
    else:
        with closing(db.connect()) as conn:
            history = bank.list_messages(conn, customer_id)
        turn_end = next((index + 1 for index, message in enumerate(history) if message.id == customer_message_id), 0)
        if not turn_end:
            yield from _error("conversation_reset", "對話已重設，請重新送出您的訊息。")
            return
        if mode == "offline":
            reply = offline.reply(text, tools, history=history[:turn_end - 1])
        else:
            reply = loop.reply(history[:turn_end], tools, runtime, model_id)

    message_id = f"m-{uuid4().hex}"
    chunks = []
    error_event = None
    message_at = None
    try:
        for item in reply:
            if isinstance(item, StreamEvent):
                error_event = item
                break
            if isinstance(item, Card):
                if mode == "offline" and message_at is None:
                    # History displays messages before cards that share a timestamp.
                    message_at = item.created_at
                yield from _card_events(customer_id, item, context_card)
            else:
                chunks.append(item)
                yield StreamEvent(type="message.delta", data={"message_id": message_id, "text": item})
        if not chunks and error_event is None:
            text = "請查看本輪的卡片，或告訴我還需要什麼協助。"
            chunks.append(text)
            yield StreamEvent(type="message.delta", data={"message_id": message_id, "text": text})
    except ToolError:
        text = "我無法準備這筆申請，請確認提供的資料。"
        chunks.append(text)
        yield StreamEvent(type="message.delta", data={"message_id": message_id, "text": text})
    except (HTTPException, ImportError, LookupError):
        error_event = StreamEvent(type="error", data={"code": "proposal_unavailable", "message": "目前無法準備卡片，請稍後再試。"})
    finally:
        reply.close()
        if chunks:
            _add_message(customer_id, message_id, "agent", "".join(chunks), at=message_at)
    if error_event:
        yield error_event
    else:
        yield StreamEvent(type="message.done", data={"message_id": message_id})


def run_turn(
    body: ChatRequest, customer_id: str, proposer: Proposer, mode: AIMode, runtime: ModelProvider,
) -> Iterator[StreamEvent]:
    text = normalize("NFKC", body.text).strip()
    if CODE_ONLY.fullmatch(text) or VERIFICATION_CODE.search(text):
        return _error("verification_in_chat", "請在銀行驗證卡上輸入驗證碼。")
    elif not text and body.attachment_id is None:
        return _error("empty_message", "請輸入您想查詢的內容。")
    context_card = None
    if body.card_id is not None:
        with closing(db.connect()) as conn:
            context_card = bank.get_card(conn, body.card_id, customer_id=customer_id)
        if context_card is None:
            raise HTTPException(404, "Card not found")
    message_id = f"m-{uuid4().hex}"
    if text:
        _add_message(customer_id, message_id, "customer", body.text)
    return _turn_events(customer_id, message_id, text, proposer, mode, runtime, context_card, body.attachment_id)


@router.post("/chat")
def chat(
    body: ChatRequest, request: Request, customer_id: Customer,
    proposer: Annotated[Proposer, Depends(get_proposer)],
    runtime: Annotated[ModelProvider, Depends(get_runtime)],
) -> StreamingResponse:
    events = run_turn(body, customer_id, proposer, request.app.state.ai_mode, runtime)
    return StreamingResponse(map(_encode, events), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.get("/chat/history")
def history(customer_id: Customer) -> ChatHistory:
    with closing(db.connect()) as conn:
        return ChatHistory(messages=bank.list_messages(conn, customer_id), cards=bank.list_cards(conn, customer_id))
