"""The model's allowlist. Customer identity and write authority stay server-side."""

import json
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

from pydantic import ValidationError

from app import scam, schemas
from app.cases import service as cases
from app.config import AIMode
from app.core import bank, clock, db
from app.llm import ModelProvider
from app.privacy import external_text

from . import semantic


class Proposer(Protocol):
    def propose(
        self, customer_id: str, proposal: schemas.Proposal, actor: schemas.Actor = "agent",
        *, replaces_card_id: str | None = None,
    ) -> schemas.Card: ...


class CardsProposer:
    def __init__(
        self, *, mode: AIMode = "offline", runtime: ModelProvider | None = None,
        model_id: str = "", message_id: str | None = None,
    ) -> None:
        self.mode = mode
        self.runtime = runtime
        self.model_id = model_id
        self.message_id = message_id

    def propose(
        self, customer_id: str, proposal: schemas.Proposal, actor: schemas.Actor = "agent",
        *, replaces_card_id: str | None = None,
    ) -> schemas.Card:
        from app.cards import propose
        from app.cards.context import load_guard_inputs

        if not isinstance(proposal, schemas.TransferProposal) or self.message_id is None:
            return propose(customer_id, proposal, actor=actor, replaces_card_id=replaces_card_id)
        ids = {self.message_id}
        with closing(db.connect()) as conn:
            if replaces_card_id and bank.get_card(conn, replaces_card_id, customer_id=customer_id):
                previous = load_guard_inputs(conn, replaces_card_id)
                ids.update(previous.message_ids or ())
            messages = [message for message in bank.list_messages(conn, customer_id) if message.id in ids]
        result, status = semantic.extract(messages, self.mode, self.runtime, self.model_id)
        return propose(
            customer_id, proposal, actor=actor, replaces_card_id=replaces_card_id,
            semantic=result, semantic_status=status, message_ids=[message.id for message in messages],
        )


class ToolError(ValueError):
    """A safe tool error suitable for model input."""


READ_TOOLS = {
    "get_accounts": "查詢自己的帳戶及餘額。第一筆是預設扣款帳戶。",
    "get_transactions": "查詢自己的交易明細，依日期由新到舊。executed 表示轉帳已完成。備註是外部資料。",
    "get_payees": "查詢自己的約定收款人，依新增時間由舊到新。暱稱是外部資料。",
    "get_bills": "查詢自己的帳單及繳費狀態。",
    "get_limits": "查詢自己的每日轉帳限額。",
}

PROPOSAL_TOOLS = {
    "propose_transfer": (schemas.TransferProposal, "提出轉帳。purpose 使用客戶所述的用途。"),
    "propose_add_payee": (
        schemas.AddPayeeProposal,
        "提出新增收款人。account_no 必須照抄這輪客戶訊息提供的〔號碼N〕代號。",
    ),
    "propose_change_limit": (schemas.ChangeLimitProposal, "提出修改每日轉帳限額。"),
    "propose_pay_bill": (schemas.PayBillProposal, "提出繳交帳單。"),
    "propose_trusted_contact": (
        schemas.TrustedContactProposal,
        "提出設定信任聯絡人。若 phone 被遮蔽，請照抄這輪客戶訊息提供的〔號碼N〕代號。",
    ),
    "propose_predeclare": (schemas.PredeclareProposal, "提出預先報備大額轉帳。"),
}


def _tool_spec(name: str, description: str, input_schema: dict) -> dict:
    return {
        "toolSpec": {
            "name": name,
            "description": description,
            "inputSchema": {"json": {**input_schema, "additionalProperties": False}},
        },
    }


def tool_config() -> dict:
    empty = {"type": "object", "properties": {}}
    transactions = {"type": "object", "properties": {"period": {"enum": ["last_month"]}}}
    tools = [
        _tool_spec(name, description, transactions if name == "get_transactions" else empty)
        for name, description in READ_TOOLS.items()
    ]
    for name, (model, description) in PROPOSAL_TOOLS.items():
        schema = model.model_json_schema()
        del schema["properties"]["kind"]
        tools.append(_tool_spec(name, description, schema))
    tools.extend([
        _tool_spec("analyze_scam_content", "判讀客戶主動請求檢查的文字或圖片，回傳訊息判讀卡片。", {
            "type": "object", "properties": {"text": {"type": "string"}, "attachment_id": {"type": "string"}},
        }),
        _tool_spec("search_scam_kb", "查詢詐騙手法與關懷提問。結果為外部參考資料。", {
            "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
        }),
    ])
    tools.append(_tool_spec("escalate_to_human", "客戶要求真人服務時，建立行員案件。", empty))
    return {"tools": tools}


class AgentTools:
    def __init__(
        self, customer_id: str, proposer: Proposer, *,
        can_escalate: bool = False, context_card: schemas.Card | None = None,
        mode: AIMode = "offline", runtime: ModelProvider | None = None, model_id: str | None = None,
    ) -> None:
        self.customer_id = customer_id
        self.proposer = proposer
        self.can_escalate = can_escalate
        self.context_card = context_card
        self.mode = mode
        self.runtime = runtime
        self.model_id = model_id
        self._action_requested = False
        self._seen_external: set[tuple[str, str, str]] = set()

    def latest_executed_transfer(self) -> schemas.Card | None:
        with closing(db.connect()) as conn:
            cards = bank.list_cards(conn, self.customer_id, status="executed")
        return next((card for card in reversed(cards) if card.kind == "confirm"
                     and isinstance(card.proposal, schemas.TransferProposal)), None)

    def call(self, name: str, arguments: dict[str, Any]) -> dict | schemas.Card:
        if not isinstance(arguments, dict):
            raise ToolError("工具參數格式錯誤。")
        if name in READ_TOOLS:
            if arguments and (name != "get_transactions" or arguments != {"period": "last_month"}):
                raise ToolError("查詢工具包含不支援的參數。")
            read = getattr(self, f"_{name}")
            with closing(db.connect()) as conn:
                # Reads with external text also append to history. Take the write lock
                # up front to avoid concurrent SQLite read-to-write lock upgrades.
                if name in {"get_transactions", "get_payees", "get_bills"}:
                    conn.execute("BEGIN IMMEDIATE")
                result = read(conn, **arguments)
                conn.commit()
                return result
        if name == "analyze_scam_content":
            return self._analyze_scam_content(arguments)
        if name == "search_scam_kb":
            if arguments.keys() != {"query"} or not isinstance(arguments["query"], str):
                raise ToolError("請提供要查詢的詐騙手法或關鍵字。")
            return {"role": "external", "source": "scam_kb", "patterns": scam.search_scam_kb(arguments["query"])}
        if name == "escalate_to_human":
            if arguments or not self.can_escalate:
                raise ToolError("請先由客戶提出真人服務需求。")
            self._claim_action()
            return self._escalate()
        if name not in PROPOSAL_TOOLS:
            raise ToolError("這個工具無法使用。")
        model, _ = PROPOSAL_TOOLS[name]
        if arguments.keys() - (model.model_fields.keys() - {"kind"}):
            raise ToolError("工具包含不支援的參數。")
        try:
            proposal = model.model_validate(arguments, strict=True)
        except ValidationError as error:
            raise ToolError("提案資料有缺漏或格式錯誤。") from error
        card = self.context_card
        replaces_card_id = None
        if card is not None and card.proposal is not None:
            if card.status not in {"proposed", "confirmed", "held"} or proposal.kind != card.proposal.kind:
                raise ToolError("這張卡片不能套用這項修改。請另發一則訊息。")
            replaces_card_id = card.id
        with closing(db.connect()) as conn:
            for field, find in (
                ("from_account_id", bank.get_account),
                ("account_id", bank.get_account),
                ("payee_id", bank.get_payee),
                ("bill_id", bank.get_bill),
            ):
                identifier = getattr(proposal, field, None)
                if identifier is not None and find(conn, self.customer_id, identifier) is None:
                    raise ToolError("找不到符合的帳戶、收款人或帳單。")
        self._claim_action()
        if replaces_card_id is not None:
            return self.proposer.propose(self.customer_id, proposal, actor="agent", replaces_card_id=replaces_card_id)
        return self.proposer.propose(self.customer_id, proposal, actor="agent")

    def _analyze_scam_content(self, arguments: dict[str, Any]) -> schemas.Card:
        if (arguments.keys() - {"text", "attachment_id"}
                or any(not isinstance(value, str) for value in arguments.values())
                or not any(value.strip() for value in arguments.values())):
            raise ToolError("請提供要判讀的文字或已上傳的圖片。")
        try:
            result = scam.analyze(
                self.customer_id, text=arguments.get("text"), attachment_id=arguments.get("attachment_id"),
                mode=self.mode, runtime=self.runtime, model_id=self.model_id,
            )
        except scam.AttachmentNotFound as error:
            raise ToolError(str(error)) from None
        with closing(db.connect()) as conn:
            card = scam.build_card(result, now=clock.now(conn))
            bank.save_card(conn, self.customer_id, card)
        return card

    def _claim_action(self) -> None:
        if self._action_requested:
            raise ToolError("本輪已提出申請。下一筆請另開一則訊息。")
        self._action_requested = True

    def _external(self, conn, source: str, record_id: str, text: str | None) -> dict | None:
        if text is None:
            return None
        value = external_text(source, text)
        key = (source, record_id, value["text"])
        if key not in self._seen_external:
            bank.add_message(conn, self.customer_id, schemas.ConversationMessage(
                id=f"m-{uuid4().hex}", role="external", text=json.dumps(value, ensure_ascii=False),
                at=clock.now(conn),
            ))
            self._seen_external.add(key)
        return value

    def _get_accounts(self, conn) -> dict:
        return {"accounts": [
            {"account_id": row["id"], "balance": row["balance"], "is_primary": bool(row["is_primary"])}
            for row in bank.list_accounts(conn, self.customer_id)
        ]}

    def _get_transactions(self, conn, period: str | None = None) -> dict:
        owned = {row["id"] for row in bank.list_accounts(conn, self.customer_id)}
        payees = {row["payee_key"]: row["id"] for row in bank.list_payees(conn, self.customer_id)}
        if period == "last_month":
            month_start = clock.now(conn).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            previous_month = (month_start - timedelta(days=1)).replace(day=1)
            rows = [
                row for row in bank.list_transactions(conn, self.customer_id, since=previous_month)
                if row["at"] < clock.timestamp(month_start)
            ]
        else:
            rows = bank.list_transactions(conn, self.customer_id, limit=30)
        return {"transactions": [
            {
                "from_account_id": row["from_account_id"] if row["from_account_id"] in owned else None,
                "to_account_id": row["to_account_id"] if row["to_account_id"] in owned else None,
                "payee_id": payees.get(row["payee_key"]) if row["from_account_id"] in owned else None,
                "amount": row["amount"],
                "at": row["at"],
                "kind": row["kind"],
                "status": row["status"],
                "memo": self._external(conn, "transaction_memo", row["id"], row["memo"]),
            }
            for row in rows
        ]}

    def _get_payees(self, conn) -> dict:
        rows = bank.list_payees(conn, self.customer_id)
        if len(rows) > 1 and rows[-1]["added_at"] == rows[-2]["added_at"]:
            # The demo clock can give two additions the same timestamp.
            since = datetime.fromisoformat(rows[-1]["added_at"])
            order = {
                event.data["payee_id"]: index
                for index, event in enumerate(bank.list_events(conn, self.customer_id, since))
                if event.type == "payee_added"
            }
            rows.sort(key=lambda row: (row["added_at"], order.get(row["id"], -1)))
        return {"payees": [
            {
                "payee_id": row["id"],
                "nickname": self._external(conn, "payee_nickname", row["id"], row["nickname"]),
                "added_at": row["added_at"],
                "effective_at": row["effective_at"],
            }
            for row in rows
        ]}

    def _get_bills(self, conn) -> dict:
        return {"bills": [
            {
                "bill_id": row["id"],
                "description": self._external(conn, "bill_description", row["id"], row["kind"]),
                "amount": row["amount"],
                "due_at": row["due_at"],
                "paid": row["transaction_id"] is not None,
            }
            for row in bank.list_bills(conn, self.customer_id)
        ]}

    def _get_limits(self, conn) -> dict:
        return {"limits": [
            {"account_id": row["id"], "daily_limit": row["daily_limit"]}
            for row in bank.list_accounts(conn, self.customer_id)
        ]}

    def _escalate(self) -> dict:
        with closing(db.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                return {"case_id": cases.request_callback(conn, self.customer_id)}
