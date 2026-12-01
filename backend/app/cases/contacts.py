"""Persist consent-scoped notifications for a customer's trusted contact."""

from uuid import uuid4

from app import schemas as s
from app.core import bank, seed


def notify(conn, case, hold, ctx, actor):
    customer = bank.get_customer(conn, case.customer_id)
    if not customer["trusted_contact"]:
        return
    contact = s.TrustedContactProposal.model_validate_json(customer["trusted_contact"])
    details = None
    if contact.share_details and isinstance(case.proposal, s.TransferProposal):
        proposal = case.proposal
        related_ids = {message.id for message in ctx.conversation}
        details = {
            "amount": proposal.amount,
            "payee": case.payee.verified_name if case.payee else None,
            "purpose": proposal.purpose or proposal.memo,
            "conversation": "\n".join(
                f"{'外部資料' if message.role == 'external' else '客戶' if message.role == 'customer' else '銀行'}：{message.text}"
                for message in case.conversation
                if message.id in related_ids or message.at >= hold.created_at
            ),
        }
    notification = s.ContactNotification(
        id=uuid4().hex, customer_display_name=case.customer_name,
        customer_phone=seed.CUSTOMER_PHONES.get(case.customer_id, ""),
        message=f"{case.customer_name}有一筆交易暫緩中，請協助聯絡本人。",
        details=details, case_id=case.id, created_at=ctx.now,
    )
    inserted = conn.execute(
        """INSERT INTO contact_notifications (id, customer_id, case_id, data)
           VALUES (?, ?, ?, ?) ON CONFLICT(case_id) DO NOTHING""",
        (notification.id, case.customer_id, case.id, notification.model_dump_json()),
    ).rowcount
    if inserted:
        bank.append_audit(conn, case.customer_id, actor, "contact_notified", ctx.now,
                          data={"case_id": case.id, "notification_id": notification.id, "share_details": contact.share_details})


def list_notifications(conn, customer_id):
    return [
        s.ContactNotification.model_validate_json(row["data"])
        for row in conn.execute(
            "SELECT data FROM contact_notifications WHERE customer_id = ? ORDER BY rowid DESC", (customer_id,),
        )
    ]
