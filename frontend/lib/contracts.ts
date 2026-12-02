// Mirrors backend/app/schemas.py (owned by the lead). Keep field names identical.

export type Decision = "allow" | "step_up" | "cooldown" | "reject" | "blocked";
export type Basis = "bank_verified" | "customer_statement" | "ai_inference";
export type ReleasePolicy = "reevaluate" | "teller_only";
export type SemanticStatus = "sufficient" | "no_context" | "failed" | "not_run";
export type ScamType = "investment" | "fake_police" | "romance" | "installment" | "other" | "none";

export interface ReasonItem {
  code: string;
  points: number;
  text: string;
  basis: Basis;
  quote?: string | null;
}

export interface GuardDecision {
  decision: Decision;
  layer: 1 | 2 | 3;
  score: number;
  reasons: ReasonItem[];
  release_policy?: ReleasePolicy | null;
  background_question?: boolean;
  follow_up_question?: string | null;
  semantic_status?: SemanticStatus;
  semantic_level?: "low" | "medium" | "high" | "unavailable" | null;
  rules_version: string;
  model_version?: string | null;
}

export type Proposal =
  | { kind: "transfer"; from_account_id: string; payee_id: string; amount: number; memo?: string | null; purpose?: string | null }
  | { kind: "add_payee"; bank_code: string; account_no: string; nickname: string }
  | { kind: "change_limit"; account_id: string; new_daily_limit: number }
  | { kind: "pay_bill"; bill_id: string; from_account_id: string }
  | { kind: "trusted_contact"; name: string; phone: string; share_details: boolean }
  | { kind: "predeclare"; payee_id: string; amount: number; note?: string | null };

export interface QuestionOption {
  id: string;
  label: string;
}

export interface Question {
  id: string;
  text: string;
  options: QuestionOption[];
  allow_other: boolean;
}

export interface Answer {
  question_id: string;
  option_id?: string | null;
  other_text?: string | null;
}

export type CardKind =
  | "info"
  | "confirm"
  | "form"
  | "verify"
  | "cooldown"
  | "questionnaire"
  | "scam_analysis"
  | "fraud_report";

export type CardStatus =
  | "proposed"
  | "confirmed"
  | "executed"
  | "held"
  | "cancelled"
  | "expired"
  | "superseded"
  | "answered";

export interface CardOption {
  id: string;
  label: string;
  action: "confirm" | "cancel" | "answer" | "message" | "escalate";
}

export interface Card {
  id: string;
  kind: CardKind;
  title: string;
  body: string;
  status: CardStatus;
  created_at: string;
  expires_at?: string | null;
  proposal?: Proposal | null;
  proposal_version?: string | null;
  options: CardOption[];
  allow_free_text: boolean;
  required: boolean;
  guard?: GuardDecision | null;
  questions: Question[];
  hold_id?: string | null;
  data: Record<string, unknown>;
}

export interface TimelineItem {
  at: string;
  kind: string;
  text: string;
}

export interface ConversationMessage {
  id: string;
  role: "customer" | "agent" | "external";
  text: string;
  at: string;
}

export interface CasePayee {
  nickname: string;
  account_masked: string;
  verified_name?: string | null;
  holder_type?: "self" | "individual" | "company" | "institution" | null;
  added_at: string;
}

export interface Case {
  id: string;
  customer_id: string;
  customer_name: string;
  hold_ids: string[];
  payee?: CasePayee | null;
  release_policy?: ReleasePolicy | null;
  earliest_reeval_at?: string | null;
  priority: "normal" | "high" | "urgent";
  status: "open" | "released" | "kept" | "reported";
  headline: string;
  proposal?: Proposal | null;
  proposal_version: string | null;
  score: number;
  scam_type?: ScamType | null;
  reasons: ReasonItem[];
  timeline: TimelineItem[];
  suggested_questions: string[];
  conversation: ConversationMessage[];
  feedback?: "correct" | "false_positive" | null;
  created_at: string;
  updated_at: string;
}

export interface ContactNotification {
  id: string;
  customer_display_name: string;
  customer_phone: string;
  message: string;
  details?: Record<string, unknown> | null;
  case_id: string;
  created_at: string;
}

/** Cards whose buttons still work. Everything else renders greyed out (DESIGN 12.2). */
export function isActionable(card: Card): boolean {
  return card.status === "proposed" || card.status === "held";
}
