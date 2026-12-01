"""Fixed-order questions and their verifiable claims or scoring features."""

from dataclasses import dataclass
from datetime import datetime
import re
from unicodedata import normalize

from app.schemas import Answer, GuardContext, GuardDecision, HoldRelease, PayeeFacts, Question, QuestionOption, ReasonItem

from .settings import SCORES


@dataclass(frozen=True)
class Option:
    id: str
    label: str
    holder_types: tuple[str, ...] = ()
    feature: str | None = None
    claims_customer_name: bool = False


@dataclass(frozen=True)
class BankQuestion:
    id: str
    text: str
    options: tuple[Option, ...]

    def to_question(self) -> Question:
        return Question(
            id=self.id,
            text=self.text,
            options=[QuestionOption(id=option.id, label=option.label) for option in self.options],
        )


def _cue_question(question_id: str, text: str, yes_label: str, feature: str) -> BankQuestion:
    return BankQuestion(question_id, text, (
        Option("no", "沒有"),
        Option("yes", yes_label, feature=feature),
        Option("unsure", "不確定"),
    ))


PURPOSE = BankQuestion("purpose", "這筆錢的用途是什麼？", (
    Option("pay_company", "支付公司或機構的款項（例如裝潢費）", ("company", "institution")),
    Option("own_account", "轉到我本人名下的帳戶", ("self",), claims_customer_name=True),
    Option("family", "轉給親友"),
    Option("private_purchase", "向個人購買物品或付費"),
    Option("rent", "付房租"),
    Option("investment", "投資"),
))
RELATIONSHIP = BankQuestion("relationship", "您是怎麼認識收款人的？", (
    Option("family", "親友"),
    Option("online", "透過網路或社群認識"),
    Option("phone", "透過電話或簡訊聯絡"),
    Option("business", "公司或店家", ("company", "institution")),
    Option("in_person", "其他當面認識的人"),
    Option("myself", "收款帳戶是我本人名下的", claims_customer_name=True),
))
GUIDANCE = BankQuestion("guidance", "現在有人在協助您操作這筆轉帳嗎？", (
    Option("no", "沒有"),
    Option("family_in_person", "家人或朋友在旁邊幫忙", feature="family_assist"),
    Option("family_remote", "見過面的家人或朋友透過電話教我", feature="family_assist"),
    Option("remote_instruction", "沒見過面的人正在透過電話或訊息教我操作", feature="remote_instruction"),
))
SECRECY = _cue_question(
    "secrecy", "有人要求您不要把這筆轉帳告訴家人或銀行行員嗎？",
    "有人要求我保密", "secrecy",
)

TYPE_QUESTIONS = {
    "investment": (
        _cue_question("investment_profit", "對方有承諾這筆投資一定會賺錢嗎？",
                      "對方保證獲利", "guaranteed_profit"),
        _cue_question("investment_group", "您有在 LINE 群組看到對方貼的獲利截圖嗎？",
                      "我看過群組裡的獲利截圖", "line_profit_screenshots"),
        _cue_question("investment_withdrawal", "對方說，領回投資款之前必須先付什麼嗎？",
                      "對方要求先繳保證金或稅金", "pay_to_withdraw"),
    ),
    "fake_police": (
        _cue_question("police_contact", "有自稱警察、檢察官或法院的人為這筆款項聯絡您嗎？",
                      "有自稱警察、檢察官或法院的人聯絡我", "claims_law_enforcement"),
        _cue_question("police_supervision", "對方說您的帳戶涉案，需要轉錢讓他們監管嗎？",
                      "對方要我轉錢接受監管", "supervised_account"),
    ),
    "romance": (
        BankQuestion("romance_meeting", "您曾經和對方當面見過嗎？", (
            Option("met", "見過面"),
            Option("never_met", "從沒見過面", feature="never_met"),
            Option("unsure", "不確定"),
        )),
        _cue_question("romance_emergency", "對方說遇到急難，需要您借錢給他嗎？",
                      "對方說有急事要向我借錢", "emergency_money"),
    ),
    "installment": (
        _cue_question("installment_call", "有人來電說購物設定錯誤，要您解除分期或處理重複扣款嗎？",
                      "有人因為分期或重複扣款打給我", "cancel_installments"),
    ),
}
ALL_QUESTIONS = {question.id: question for question in (
    PURPOSE, RELATIONSHIP, GUIDANCE, SECRECY,
    *(question for group in TYPE_QUESTIONS.values() for question in group),
)}


def select_questions(decision: GuardDecision, ctx: GuardContext) -> list[Question]:
    scam_type = ctx.semantic.scam_type if ctx.semantic and decision.semantic_status != "failed" else None
    questions = (PURPOSE, RELATIONSHIP, *TYPE_QUESTIONS.get(scam_type, (GUIDANCE, SECRECY)))
    return [question.to_question() for question in questions]


def _name_key(name: str) -> str:
    return " ".join(normalize("NFKC", name).split()).casefold()


def _claim_issue(option: Option, payee: PayeeFacts, customer_name: str) -> tuple[str, str] | None:
    holder_type_mismatch = option.holder_types and payee.holder_type not in option.holder_types
    if payee.holder_type in {"individual", "self"} and option.id in {"pay_company", "business"}:
        return "R11:relation_unverified", "銀行核驗的收款帳戶是個人帳戶，這筆款項與公司的收款關係需要行員核實。"
    if option.claims_customer_name:
        verified_name = _name_key(payee.verified_name)
        expected_name = _name_key(customer_name)
        if holder_type_mismatch or (verified_name and expected_name and verified_name != expected_name):
            return "R11:contradicts_fact", "銀行核驗的收款帳戶資料與您選擇的本人帳戶不符。"
    return None


def _answer_option(question: BankQuestion, answer: Answer) -> Option | None:
    if answer.option_id is not None:
        return next((option for option in question.options if option.id == answer.option_id), None)
    if question.id not in {"purpose", "relationship"} or not answer.other_text:
        return None
    claim = normalize("NFKC", answer.other_text).strip(" 。！!")
    if re.fullmatch(r"(?:是|轉到|轉給)?(?:我本人|我自己|本人|自己|我)(?:的|名下的?)?(?:另一個)?帳[戶號]", claim):
        return RELATIONSHIP.options[-1]
    if re.fullmatch(r"(?:是|付給?|支付|轉給)?(?:裝潢|裝修)?(?:公司|店家)(?:的款|的費用|款項|裝潢費)?", claim):
        return PURPOSE.options[0]
    return None


def score_answers(
    answers: list[Answer], payee: PayeeFacts, customer_name: str, *, now: datetime, release: HoldRelease | None,
) -> tuple[list[ReasonItem], dict[str, ReasonItem]]:
    contradictions: list[ReasonItem] = []
    features: dict[str, ReasonItem] = {}
    latest: dict[str, Answer] = {}
    for answer in answers:
        at = answer.answered_at
        if at is not None and (at > now or (release is not None and at <= release.released_at)):
            continue
        previous = latest.get(answer.question_id)
        if previous is not None and previous.answered_at is not None and (at is None or at < previous.answered_at):
            continue
        latest[answer.question_id] = answer

    for answer in latest.values():
        question = ALL_QUESTIONS.get(answer.question_id)
        if question is None:
            continue
        option = _answer_option(question, answer)
        if option is None:
            continue
        # Legacy answers lack a timestamp. Only the teller's verified reason
        # codes can account for one of those answers.
        covered = release.verified_reasons if release is not None and answer.answered_at is None else ()
        issue = _claim_issue(option, payee, customer_name)
        if (issue and "R11" not in covered and issue[0] not in covered
                and not any(reason.code == issue[0] for reason in contradictions)):
            code, text = issue
            contradictions.append(ReasonItem(
                code=code, points=SCORES["R11"], basis="bank_verified", quote=answer.other_text or option.label, text=text,
            ))
        feature_points = SCORES["R12"].get(option.feature, 0)
        if feature_points and "R12" not in covered:
            features[option.feature] = ReasonItem(
                code="R12", points=feature_points,
                basis="customer_statement", quote=option.label,
                text=f"您在問題卡選擇了「{option.label}」，這是需要核實的詐騙線索。",
            )
    return contradictions, features
