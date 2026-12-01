"""Teller and trusted-contact dispositions on held proposals."""

from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException

from app import schemas as s
from app.core import bank, clock

from .service import record

RELEASE_TTL = timedelta(hours=24)
EXPLICIT_REASONS = {"R04", "R07:high", "R11", "R12"}


def get_case(conn, case_id, *, customer_id=None):
    case = bank.get_case(conn, case_id, customer_id=customer_id)
    if case is None:
        raise HTTPException(404, "找不到這個案件")
    return case


def active_holds(conn, case):
    return [
        hold for hold in bank.list_open_holds(conn, case.customer_id)
        if hold.case_id == case.id
    ]


def release(conn, case_id, teller_id, request):
    reason = request.reason.strip()
    if not reason:
        raise HTTPException(422, "請填寫放行理由")
    case = get_case(conn, case_id)
    if case.status != "open":
        raise HTTPException(409, "這個案件已處置")
    holds = {hold.id: hold for hold in active_holds(conn, case)}
    candidates = [
        card for card in bank.list_cards(conn, case.customer_id, status="held")
        if card.kind == "cooldown" and card.hold_id in holds and card.proposal == case.proposal
    ]
    target = max(candidates, key=lambda card: card.created_at, default=None)
    if target is None:
        raise HTTPException(409, "目前沒有可放行的交易")
    hold = holds[target.hold_id]
    versions_seen = conn.execute(
        """SELECT COUNT(DISTINCT json_extract(data, '$.proposal_version')) FROM audit_log
           WHERE customer_id = ? AND action IN ('case_created', 'case_updated')
             AND json_extract(data, '$.case_id') = ?""",
        (case.customer_id, case.id),
    ).fetchone()[0]
    # ReleaseRequest does not identify the version displayed to the teller.
    # A delayed request for a case whose proposal changed cannot safely select it.
    if versions_seen > 1 or (versions_seen == 0 and hold.proposal_version != target.proposal_version):
        raise HTTPException(409, {"code": "case_proposal_changed"})
    now = clock.now(conn)
    completed = conn.execute("SELECT release_at FROM card_completed_releases WHERE hold_id = ?", (hold.id,)).fetchone()
    if (hold.release and now < hold.release.expires_at
            and (completed is None or completed["release_at"] != clock.timestamp(hold.release.released_at))):
        raise HTTPException(409, "這筆暫緩已有有效的放行授權")

    verified = list(dict.fromkeys(request.verified_reasons))
    known = {item.code for item in case.reasons if item.code.startswith("R")}
    if set(verified) - known - {code.split(":")[0] for code in known}:
        raise HTTPException(422, "請選擇案件所列的疑慮")
    required = {
        code for code in {item.code for item in target.guard.reasons} | set(hold.reasons)
        if code in EXPLICIT_REASONS or code.split(":")[0] in EXPLICIT_REASONS
    }
    if any(code not in verified and code.split(":")[0] not in verified for code in required):
        raise HTTPException(422, "請先核實造成暫緩的詐騙線索")

    hold.release = s.HoldRelease(
        released_at=now, by=f"teller-{teller_id}", reason=reason, verified_reasons=verified,
        proposal_version=target.proposal_version, expires_at=now + RELEASE_TTL,
    )
    bank.save_hold(conn, hold)
    bank.add_event(conn, s.Event(
        id=uuid4().hex, customer_id=case.customer_id, type="hold_released", at=now,
        data={"hold_id": hold.id, "proposal_version": target.proposal_version},
    ))
    case.status = "released"
    case.headline = "行員已核實並授權放行這一筆轉帳"
    record(conn, case, "teller", "teller_release", now, f"行員授權放行這一筆轉帳：{reason}",
           teller_id=teller_id, hold_id=hold.id, release=hold.release.model_dump(mode="json"))
    return case, hold, target


def grant_case(conn, hold):
    """Find the case that issued this authorization, even after another retry."""
    row = conn.execute(
        """SELECT json_extract(data, '$.case_id') AS case_id FROM audit_log
           WHERE customer_id = ? AND action = 'teller_release'
             AND json_extract(data, '$.hold_id') = ?
             AND json_extract(data, '$.release.released_at') = ?
           ORDER BY id DESC LIMIT 1""",
        (hold.customer_id, hold.id, hold.release.model_dump(mode="json")["released_at"]),
    ).fetchone()
    return bank.get_case(conn, row["case_id"], customer_id=hold.customer_id) if row else None


def _maintain(conn, holds, now, *, escalated):
    for hold in holds:
        hold.release_policy = "teller_only"
        if escalated:
            hold.status = "escalated"
        if hold.release and hold.release.expires_at > now:
            hold.release.expires_at = now
        bank.save_hold(conn, hold)


def disposition(conn, case_id, teller_id, action, note):
    case = get_case(conn, case_id)
    if case.status != "open":
        raise HTTPException(409, "這個案件已處置")
    now = clock.now(conn)
    holds = active_holds(conn, case)
    report = action == "report"
    _maintain(conn, holds, now, escalated=report)
    case.status = "reported" if report else "kept"
    case.headline = "案件已模擬通報，交易仍暫緩" if report else "行員已決定維持暫緩"
    return record(conn, case, "teller", f"teller_{action}", now,
                  f"{case.headline}：{note}" if note else case.headline, teller_id=teller_id, note=note)


def feedback(conn, case_id, teller_id, value):
    case = get_case(conn, case_id)
    case.feedback = value
    label = "判斷正確" if value == "correct" else "誤報"
    return record(conn, case, "teller", "teller_feedback", clock.now(conn), f"行員回饋：{label}",
                  teller_id=teller_id, feedback=value)


def flag(conn, customer_id, notification_id):
    notice = conn.execute(
        "SELECT case_id, flagged_at FROM contact_notifications WHERE id = ? AND customer_id = ?",
        (notification_id, customer_id),
    ).fetchone()
    if notice is None:
        raise HTTPException(404, "找不到這則通知")
    if notice["flagged_at"] is not None:
        return
    case = get_case(conn, notice["case_id"], customer_id=customer_id)
    holds = active_holds(conn, case)
    if not holds:
        # A retry can open a new case while a previous proposal is authorized.
        # A concern reported against the original notice must still reach it.
        for hold_id in case.hold_ids:
            hold = bank.get_hold(conn, hold_id, customer_id=customer_id)
            grant = grant_case(conn, hold) if hold and hold.status != "released" and hold.release else None
            if grant and grant.id == case.id:
                case = get_case(conn, hold.case_id, customer_id=customer_id)
                holds = active_holds(conn, case)
                break
    if not holds:
        raise HTTPException(409, "目前沒有需要升級的暫緩")
    now = clock.now(conn)
    _maintain(conn, holds, now, escalated=True)
    case.priority = "urgent"
    case.release_policy = "teller_only"
    if case.status != "reported":
        case.status = "open"
        case.headline = "信任聯絡人通報可能是詐騙，請優先核實"
    conn.execute("UPDATE contact_notifications SET flagged_at = ? WHERE id = ?", (clock.timestamp(now), notification_id))
    record(conn, case, "contact", "contact_flag", now, "信任聯絡人通報這可能是詐騙", notification_id=notification_id)
