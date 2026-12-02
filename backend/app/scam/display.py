"""Build an informational customer card from checked features."""

from datetime import datetime, timedelta
from uuid import uuid4

from app.schemas import Card, CardOption

from .analysis import ScamResult

REPORT_LABEL = "回報詐騙"
ACKNOWLEDGE_LABEL = "我知道了"

_TYPES = {
    "investment": "投資邀約", "fake_police": "冒稱檢警", "romance": "網路交友借款",
    "installment": "解除分期", "other": "其他訊息手法", "none": "",
}
_SIGNS = {
    "pay_to_withdraw": "對方要求先付保證金或稅金，才可以提領款項。",
    "supervised_account": "對方要求把款項轉到所謂的監管帳戶。",
    "remote_instruction": "未曾見面的人正在遠端指導金錢操作。",
    "secrecy": "對方要求您先別告訴家人或行員。",
    "guaranteed_profit": "對方承諾投資一定會獲利。",
    "line_profit_screenshots": "對方拿獲利截圖作為投資邀約的依據。",
    "claims_law_enforcement": "對方在訊息中自稱是檢警人員。",
    "never_met": "您與提出金錢要求的人尚未見過面。",
    "emergency_money": "對方以急事為由提出借款要求。",
    "cancel_installments": "對方以解除分期或更正扣款為由要求操作。",
}
_ADVICE = {
    "low": "若仍有疑問，您可以從原服務的官方管道核對這則訊息。",
    "medium": "您可以先暫停操作，從官方管道確認對方的身分與要求。",
    "high": "請先暫停付款。若您已經轉帳，可以回報詐騙，請行員協助。",
    "unavailable": "目前無法判讀。",
}


def build_card(result: ScamResult, *, now: datetime) -> Card:
    advice = _ADVICE[result.level] + result.suggested_question
    return Card(
        id=uuid4().hex, kind="scam_analysis", title="訊息判讀", status="proposed",
        body="請查看判讀結果和可以採取的下一步。", created_at=now, expires_at=now + timedelta(minutes=15),
        options=[
            CardOption(id="report", label=REPORT_LABEL, action="escalate"),
            CardOption(id="acknowledge", label=ACKNOWLEDGE_LABEL, action="message"),
        ],
        data={
            "level": result.level, "type_label": _TYPES[result.scam_type] if result.active_features else "",
            "signs": [_SIGNS[feature] for feature in result.active_features], "advice": advice,
        },
    )
