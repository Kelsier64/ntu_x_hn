"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

import type { Answer, Card, CardKind, CardOption, Question } from "@/lib/contracts";
import { simNow } from "@/lib/clock";
import { isActionable } from "@/lib/contracts";
import {
  IconCheck,
  IconForm,
  IconHeadset,
  IconInfo,
  IconKey,
  IconLifebuoy,
  IconPause,
  IconQuestion,
  IconSearch,
  IconSend,
  IconShield,
  IconTransfer,
} from "@/components/icons";

/*
  One frame for every card (DESIGN 7.1): title -> content -> option buttons -> "or type" field.
  Display data for each kind lives in card.data (see docs/CONTRACTS.md, card display data).
*/

export interface CardHandlers {
  onOption?: (card: Card, option: CardOption) => void;
  onAnswers?: (card: Card, answers: Answer[]) => void | Promise<void>;
  onFreeText?: (card: Card, text: string) => void;
  onVerify?: (card: Card, code: string) => void;
}

type Tone = "brand" | "hold" | "neutral";

const KIND: Record<CardKind, { label: string; icon: (p: { size?: number }) => ReactNode; tone: Tone }> = {
  info: { label: "帳戶資訊", icon: IconInfo, tone: "neutral" },
  confirm: { label: "請您確認", icon: IconTransfer, tone: "brand" },
  form: { label: "填寫資料", icon: IconForm, tone: "neutral" },
  verify: { label: "身分驗證", icon: IconKey, tone: "brand" },
  cooldown: { label: "交易暫緩中", icon: IconPause, tone: "hold" },
  questionnaire: { label: "安全確認", icon: IconQuestion, tone: "hold" },
  scam_analysis: { label: "詐騙判讀", icon: IconSearch, tone: "neutral" },
  fraud_report: { label: "止付協助", icon: IconLifebuoy, tone: "neutral" },
};

const STATUS_NOTE: Partial<Record<Card["status"], string>> = {
  confirmed: "已確認",
  executed: "已完成",
  cancelled: "已取消",
  expired: "已過期",
  superseded: "已更新為新的卡片",
  answered: "已送出",
};

type Row = { label: string; value: string; emphasis?: boolean; note?: string };

export function money(n: number): string {
  return `NT$ ${n.toLocaleString("zh-TW")}`;
}

function rowsOf(card: Card): Row[] {
  return Array.isArray(card.data.rows) ? (card.data.rows as Row[]) : [];
}

export function CardView({ card, readOnly = false, ...handlers }: { card: Card; readOnly?: boolean } & CardHandlers) {
  const meta = KIND[card.kind];
  const live = isActionable(card);
  const Icon = meta.icon;
  const done = STATUS_NOTE[card.status];

  const frame =
    meta.tone === "hold"
      ? "border-hold-400/60 bg-surface shadow-[0_1px_0_rgba(138,90,11,0.06),0_8px_24px_-12px_rgba(138,90,11,0.25)]"
      : "border-line bg-surface shadow-[0_1px_0_rgba(29,27,24,0.04),0_8px_24px_-14px_rgba(29,27,24,0.18)]";
  const band =
    meta.tone === "hold"
      ? "bg-hold-50 text-hold-700"
      : meta.tone === "brand"
        ? "bg-brand-50 text-brand-700"
        : "bg-paper text-muted";

  return (
    <article
      className={`card-in overflow-hidden rounded-[var(--radius-card)] border ${frame} ${live ? "" : "opacity-60 saturate-50"}`}
      aria-disabled={!live || readOnly}
    >
      <header className={`flex items-center gap-2 px-4 py-2 text-[0.8rem] font-medium tracking-wide ${band}`}>
        <Icon size={16} />
        <span>{meta.label}</span>
        {card.required && live ? (
          <span className="ml-auto shrink-0 rounded-full bg-hold-100 px-2 py-0.5 text-[0.7rem] text-hold-700" title="回答後這筆交易才能繼續；其他操作不受影響">必答</span>
        ) : null}
        {done ? (
          <span className="ml-auto inline-flex items-center gap-1 text-[0.75rem] text-muted">
            <IconCheck size={14} />
            {done}
          </span>
        ) : null}
      </header>

      <div className="px-4 pb-4 pt-3">
        <h3 className="text-[1.05rem] font-semibold leading-snug">{card.title}</h3>
        {card.body ? <p className="mt-1 text-[0.92rem] leading-relaxed text-muted">{card.body}</p> : null}

        <KindBody card={card} live={live && !readOnly} {...handlers} />

        {!readOnly && card.kind !== "questionnaire" && card.kind !== "verify" && card.options.length > 0 ? (
          <Options card={card} live={live} onOption={handlers.onOption} />
        ) : null}

        {card.allow_free_text && card.kind !== "verify" && live && !readOnly ? (
          <FreeText card={card} onFreeText={handlers.onFreeText} />
        ) : null}
      </div>
    </article>
  );
}

function KindBody({ card, live, ...h }: { card: Card; live: boolean } & CardHandlers) {
  switch (card.kind) {
    case "confirm":
      return <ConfirmBody card={card} />;
    case "info":
      return <Rows rows={rowsOf(card)} />;
    case "cooldown":
      return <CooldownBody card={card} />;
    case "questionnaire":
      return <Questionnaire card={card} live={live} onAnswers={h.onAnswers} onOption={h.onOption} />;
    case "verify":
      return <VerifyBody card={card} live={live} onVerify={h.onVerify} onOption={h.onOption} />;
    case "scam_analysis":
      return <ScamBody card={card} />;
    case "form":
      return <FormBody card={card} live={live} onAnswers={h.onAnswers} />;
    case "fraud_report":
      return <ListBody items={(card.data.items as string[]) ?? []} />;
  }
}

function Rows({ rows }: { rows: Row[] }) {
  if (rows.length === 0) return null;
  return (
    <dl className="mt-3 divide-y divide-line rounded-xl border border-line bg-paper/50">
      {rows.map((r) => (
        <div key={r.label} className="flex items-baseline justify-between gap-4 px-3 py-2.5">
          <dt className="shrink-0 text-[0.85rem] text-muted">{r.label}</dt>
          <dd className={`text-right ${r.emphasis ? "amount text-[1.25rem] font-semibold" : "text-[0.95rem]"}`}>
            {r.value}
            {r.note ? <div className="text-[0.75rem] font-normal text-faint">{r.note}</div> : null}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function ConfirmBody({ card }: { card: Card }) {
  const stepUp = card.guard?.decision === "step_up";
  return (
    <>
      <Rows rows={rowsOf(card)} />
      {stepUp ? (
        <p className="mt-3 flex items-start gap-2 rounded-xl bg-brand-50 px-3 py-2 text-[0.85rem] text-brand-700">
          <IconShield size={18} className="mt-0.5 shrink-0" />
          為了保護您的帳戶，這筆交易確認後需要再做一次身分驗證。
        </p>
      ) : null}
    </>
  );
}

function useCountdown(until?: string) {
  const [now, setNow] = useState(() => simNow());
  useEffect(() => {
    if (!until) return;
    const t = setInterval(() => setNow(simNow()), 1000);
    return () => clearInterval(t);
  }, [until]);
  if (!until) return null;
  const left = Math.max(0, Math.round((new Date(until).getTime() - now) / 1000));
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
}

function CooldownBody({ card }: { card: Card }) {
  const left = useCountdown(card.data.until as string | undefined);
  const steps = (card.data.steps as string[]) ?? [];
  // CONTRACTS 5: the customer sees only scoring reasons. Layer flags (L2:open_hold, L2:explicit_cue) are for tellers.
  const reasons = card.guard?.reasons.filter((r) => r.points > 0) ?? [];
  return (
    <div className="mt-3 space-y-3">
      <Rows rows={rowsOf(card)} />
      {reasons.length > 0 ? (
        <div className="rounded-xl bg-hold-50 px-3 py-2.5">
          <p className="text-[0.8rem] font-medium text-hold-700">我們注意到</p>
          <ul className="mt-1 space-y-1 text-[0.9rem] leading-relaxed">
            {reasons.map((r) => (
              <li key={r.code} className="flex gap-2">
                <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-hold-400" />
                {r.text}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {steps.length > 0 ? (
        <ol className="space-y-1.5 text-[0.9rem]">
          {steps.map((s, i) => (
            <li key={s} className="flex gap-2.5">
              <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-paper text-[0.7rem] font-semibold text-muted">
                {i + 1}
              </span>
              {s}
            </li>
          ))}
        </ol>
      ) : null}
      {left ? (
        <p className="text-[0.8rem] text-muted">
          冷靜期剩餘 <span className="amount font-semibold text-ink">{left}</span>，時間到後會重新檢查一次，不會自動轉出。
        </p>
      ) : null}
    </div>
  );
}

function Questionnaire({
  card,
  live,
  onAnswers,
  onOption,
}: { card: Card; live: boolean } & Pick<CardHandlers, "onAnswers" | "onOption">) {
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [other, setOther] = useState<Record<string, string>>({});
  const [step, setStep] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const inFlight = useRef(false);
  const questionPrompt = useRef<HTMLParagraphElement>(null);
  const focusPrompt = useRef(false);
  const question = card.questions[step];
  const last = step >= card.questions.length - 1;
  const answered = (q: Question) =>
    Boolean(picked[q.id] && (picked[q.id] !== "other" || other[q.id]?.trim()));
  const ready = last ? card.questions.every(answered) : question && answered(question);
  useEffect(() => {
    if (focusPrompt.current) {
      focusPrompt.current = false;
      questionPrompt.current?.focus();
    }
  }, [step]);

  const goTo = (next: number) => {
    focusPrompt.current = true;
    setStep(next);
  };
  const advance = async () => {
    if (!ready || inFlight.current) return;
    if (!last) {
      goTo(step + 1);
      return;
    }
    inFlight.current = true;
    setSubmitting(true);
    try {
      const answers = card.questions.map((q) =>
        picked[q.id] === "other"
          ? { question_id: q.id, other_text: other[q.id] }
          : { question_id: q.id, option_id: picked[q.id] },
      );
      await onAnswers?.(card, answers);
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  };
  const side = card.options.filter((o) => o.action !== "answer");

  return (
    <div className="mt-3">
      {live && question ? (
        <p className="mb-2 text-[0.8rem] font-medium text-hold-700" aria-live="polite">
          第 {step + 1} 題，共 {card.questions.length} 題
        </p>
      ) : null}
      <ol className="space-y-4">
        {card.questions.map((q, qi) => live && qi !== step ? null : (
          <li key={q.id}>
            <p
              className="text-[0.95rem] font-medium leading-snug"
              ref={live ? questionPrompt : undefined}
              tabIndex={live ? -1 : undefined}
            >
              {!live ? <span className="mr-1.5 text-hold-700">{qi + 1}.</span> : null}
              {q.text}
            </p>
            <div className="mt-2 grid gap-1.5" role="radiogroup" aria-label={q.text}>
              {[...q.options, ...(q.allow_other ? [{ id: "other", label: "其他" }] : [])].map((o) => {
                const on = picked[q.id] === o.id;
                return (
                  <button
                    key={o.id}
                    type="button"
                    role="radio"
                    aria-checked={on}
                    disabled={!live || submitting}
                    onClick={() => setPicked((p) => ({ ...p, [q.id]: o.id }))}
                    className={`flex min-h-11 items-center gap-2.5 rounded-xl border px-3 py-2 text-left text-[0.92rem] transition-colors ${
                      on ? "border-brand-500 bg-brand-50 text-brand-900" : "border-line bg-surface hover:border-brand-100"
                    }`}
                  >
                    <span
                      className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full border ${on ? "border-brand-500" : "border-faint"}`}
                    >
                      {on ? <span className="h-2 w-2 rounded-full bg-brand-500" /> : null}
                    </span>
                    {o.label}
                  </button>
                );
              })}
              {picked[q.id] === "other" ? (
                <input
                  className="min-h-11 rounded-xl border border-line bg-surface px-3 text-[0.92rem] outline-none focus:border-brand-500"
                  placeholder="請簡單說明"
                  disabled={!live || submitting}
                  value={other[q.id] ?? ""}
                  onChange={(e) => setOther((s) => ({ ...s, [q.id]: e.target.value }))}
                />
              ) : null}
            </div>
          </li>
        ))}
      </ol>
      <div className="mt-4 grid gap-2">
        <div className={`grid gap-2 ${live && step > 0 ? "grid-cols-[auto_1fr]" : ""}`}>
          {live && step > 0 ? (
            <Button kind="quiet" disabled={submitting} onClick={() => goTo(step - 1)}>
              上一題
            </Button>
          ) : null}
          <Button kind="primary" disabled={!live || !ready || submitting} onClick={advance}>
            {!live || last ? "送出回答" : "下一題"}
          </Button>
        </div>
        <div className="grid grid-cols-2 gap-2">
          {side.map((o) => (
            <Button key={o.id} kind={o.action === "escalate" ? "secondary" : "quiet"} disabled={!live || submitting} onClick={() => onOption?.(card, o)}>
              {o.action === "escalate" ? <IconHeadset size={16} /> : null}
              {o.label}
            </Button>
          ))}
        </div>
      </div>
    </div>
  );
}

function VerifyBody({
  card,
  live,
  onVerify,
  onOption,
}: { card: Card; live: boolean } & Pick<CardHandlers, "onVerify" | "onOption">) {
  const [code, setCode] = useState("");
  return (
    <div className="mt-3">
      {card.data.hint ? <p className="text-[0.85rem] text-muted">{String(card.data.hint)}</p> : null}
      <div className="mt-2 flex gap-2">
        <input
          inputMode="numeric"
          autoComplete="one-time-code"
          maxLength={6}
          disabled={!live}
          value={code}
          onChange={(e) => setCode(e.target.value.replace(/\D/g, ""))}
          placeholder="6 位數驗證碼"
          className="amount min-h-12 w-full rounded-xl border border-line bg-paper/50 px-3 text-center text-[1.3rem] tracking-[0.4em] outline-none focus:border-brand-500"
        />
      </div>
      <p className="mt-1.5 text-[0.75rem] text-faint">驗證碼直接送到銀行驗證，不會經過 AI 助理。</p>
      <div className="mt-3 grid grid-cols-[1fr_auto] gap-2">
        <Button kind="primary" disabled={!live || code.length !== 6} onClick={() => onVerify?.(card, code)}>
          送出驗證碼
        </Button>
        {card.options
          .filter((o) => o.action === "cancel")
          .map((o) => (
            <Button key={o.id} kind="quiet" disabled={!live} onClick={() => onOption?.(card, o)}>
              {o.label}
            </Button>
          ))}
      </div>
    </div>
  );
}

function ScamBody({ card }: { card: Card }) {
  const level = card.data.level;
  const signs = (card.data.signs as string[]) ?? [];
  const tone =
    level === "high" ? "bg-hold-50 text-hold-700" : level === "medium" ? "bg-hold-50/60 text-hold-700"
      : level === "low" ? "bg-ok-50 text-ok-600" : "bg-paper text-ink";
  const label = level === "high" ? "很可能是詐騙" : level === "medium" ? "有可疑之處"
    : level === "low" ? "沒有看到明顯詐騙特徵" : "目前沒辦法判讀這則內容";
  return (
    <div className="mt-3 space-y-3">
      <div className={`rounded-xl px-3 py-2.5 ${tone}`}>
        <p className="text-[1rem] font-semibold">{label}</p>
        {card.data.type_label ? <p className="text-[0.85rem]">手法：{String(card.data.type_label)}</p> : null}
      </div>
      {signs.length ? <ListBody items={signs} /> : null}
      {card.data.advice ? <p className="text-[0.9rem] leading-relaxed">{String(card.data.advice)}</p> : null}
    </div>
  );
}

function ListBody({ items }: { items: string[] }) {
  if (!items.length) return null;
  return (
    <ul className="mt-3 space-y-1.5 text-[0.9rem]">
      {items.map((s) => (
        <li key={s} className="flex gap-2">
          <IconCheck size={16} className="mt-0.5 shrink-0 text-brand-500" />
          {s}
        </li>
      ))}
    </ul>
  );
}

function FormBody({ card, live, onAnswers }: { card: Card; live: boolean } & Pick<CardHandlers, "onAnswers">) {
  type Field = { id: string; label: string; placeholder?: string; value?: string };
  const fields = (card.data.fields as Field[]) ?? [];
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.map((f) => [f.id, f.value ?? ""])),
  );
  return (
    <div className="mt-3 grid gap-2.5">
      {fields.map((f) => (
        <label key={f.id} className="grid gap-1 text-[0.85rem] text-muted">
          {f.label}
          <input
            disabled={!live}
            value={values[f.id] ?? ""}
            placeholder={f.placeholder}
            onChange={(e) => setValues((v) => ({ ...v, [f.id]: e.target.value }))}
            className="min-h-11 rounded-xl border border-line bg-surface px-3 text-[0.95rem] text-ink outline-none focus:border-brand-500"
          />
        </label>
      ))}
      {fields.length ? (
        <Button
          kind="primary"
          disabled={!live}
          onClick={() => onAnswers?.(card, fields.map((f) => ({ question_id: f.id, other_text: values[f.id] })))}
        >
          送出
        </Button>
      ) : null}
    </div>
  );
}

function Options({ card, live, onOption }: { card: Card; live: boolean; onOption?: CardHandlers["onOption"] }) {
  const options = card.kind === "form" ? card.options.filter((o) => o.action !== "answer") : card.options;
  if (!options.length) return null;
  const primary = options.find((o) => o.action === "confirm");
  const rest = options.filter((o) => o !== primary);
  return (
    <div className="mt-4 grid gap-2">
      {primary ? (
        <Button kind="primary" disabled={!live} onClick={() => onOption?.(card, primary)}>
          {primary.label}
        </Button>
      ) : null}
      {rest.length ? (
        <div className={`grid gap-2 ${rest.length > 1 ? "grid-cols-2" : ""}`}>
          {rest.map((o) => (
            <Button
              key={o.id}
              kind={o.action === "escalate" ? "secondary" : primary ? "quiet" : "secondary"}
              disabled={!live}
              onClick={() => onOption?.(card, o)}
            >
              {o.action === "escalate" ? <IconHeadset size={16} /> : null}
              {o.label}
            </Button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function FreeText({ card, onFreeText }: { card: Card; onFreeText?: CardHandlers["onFreeText"] }) {
  const [text, setText] = useState("");
  return (
    <form
      className="mt-3 flex items-center gap-2 border-t border-line pt-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (text.trim()) {
          onFreeText?.(card, text.trim());
          setText("");
        }
      }}
    >
      <input
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder={(card.data.free_text_hint as string) ?? "或直接輸入，例如「改成 3 萬」"}
        className="min-h-10 flex-1 bg-transparent text-[0.9rem] outline-none placeholder:text-faint"
      />
      <button type="submit" aria-label="送出" className="rounded-full p-2 text-brand-600 hover:bg-brand-50 disabled:text-faint" disabled={!text.trim()}>
        <IconSend size={18} />
      </button>
    </form>
  );
}

export function Button({
  kind,
  children,
  ...rest
}: { kind: "primary" | "secondary" | "quiet" } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const styles = {
    primary: "bg-brand-600 text-white hover:bg-brand-700 disabled:bg-line disabled:text-faint",
    secondary: "border border-brand-100 bg-brand-50 text-brand-700 hover:border-brand-500 disabled:opacity-60",
    quiet: "border border-line bg-surface text-muted hover:text-ink disabled:opacity-60",
  }[kind];
  return (
    <button
      type="button"
      {...rest}
      className={`inline-flex min-h-11 items-center justify-center gap-1.5 rounded-xl px-4 text-[0.95rem] font-medium transition-colors disabled:cursor-not-allowed ${styles}`}
    >
      {children}
    </button>
  );
}
