"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";

import { money } from "@/components/cards/CardView";
import { IconAlert, IconCheck, IconClock, IconHeadset, IconShield, IconTransfer, IconUser } from "@/components/icons";
import { ApiError, hhmm, subscribe, tellerApi, tokenFor, unavailable } from "@/lib/api";
import type { Basis, Case, ConversationMessage, Proposal, ReasonItem } from "@/lib/contracts";
import { sampleCases } from "@/lib/mock";

/*
  Teller console (DESIGN 12.1 /teller, case page order from 5.6 item 5):
  status and next step -> transaction -> timeline -> reasons by basis -> suggested questions and conversation -> actions.
  Red lives only here. The score is shown, but small (5.6: "分數放在輔助位置").
*/

const PRIORITY: Record<Case["priority"], { label: string; chip: string; stripe: string; rank: number }> = {
  urgent: { label: "緊急", chip: "bg-alert-600 text-white", stripe: "bg-alert-600", rank: 0 },
  high: { label: "優先", chip: "bg-hold-400 text-ink", stripe: "bg-hold-400", rank: 1 },
  normal: { label: "一般", chip: "border border-line bg-paper text-muted", stripe: "bg-line", rank: 2 },
};

const STATUS: Record<Case["status"], { label: string; tone: string }> = {
  open: { label: "暫緩中", tone: "text-alert-600" },
  released: { label: "已放行此筆", tone: "text-ok-600" },
  kept: { label: "維持暫緩", tone: "text-hold-700" },
  reported: { label: "已報警（模擬）", tone: "text-alert-600" },
};

const BASIS: Record<Basis, { label: string; hint: string; tone: string; dot: string }> = {
  bank_verified: { label: "銀行已驗證資料", hint: "帳務、約定、核驗戶名、可疑名單", tone: "border-brand-100 bg-brand-50/60", dot: "bg-brand-500" },
  customer_statement: { label: "客戶陳述", hint: "問題卡答案與對話中客戶自己說的", tone: "border-line bg-paper/70", dot: "bg-muted" },
  ai_inference: { label: "AI 推論", hint: "語意判讀，請對照引述的原話", tone: "border-hold-100 bg-hold-50/70", dot: "bg-hold-400" },
};

const SCAM_TYPE: Record<string, string> = {
  investment: "假投資",
  fake_police: "假檢警",
  romance: "假交友",
  installment: "解除分期",
  other: "其他",
  none: "未判定手法",
};

const HOLDER: Record<NonNullable<NonNullable<Case["payee"]>["holder_type"]>, string> = {
  self: "本人帳戶",
  individual: "個人戶",
  company: "公司戶",
  institution: "機構",
};

const TIMELINE_DOT: Record<string, string> = {
  hold_created: "bg-hold-400",
  hold_escalated: "bg-alert-600",
  case_merged: "bg-alert-600",
  payee_added: "bg-brand-500",
  limit_raised: "bg-brand-500",
};

function sortCases(list: Case[]): Case[] {
  return [...list].sort(
    (a, b) =>
      Number(a.status !== "open") - Number(b.status !== "open") ||
      PRIORITY[a.priority].rank - PRIORITY[b.priority].rank ||
      b.updated_at.localeCompare(a.updated_at),
  );
}

export default function TellerPage() {
  const [cases, setCases] = useState<Case[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [tab, setTab] = useState<"open" | "closed">("open");
  const [mock, setMock] = useState(false);
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const [loaded, setLoaded] = useState(false);
  const casesChangedDuringLoad = useRef<Set<string> | null>(null);

  const upsert = useCallback((c: Case, isNew = false) => {
    casesChangedDuringLoad.current?.add(c.id);
    setCases((list) => {
      const existing = list.find((item) => item.id === c.id);
      if (existing && (existing.updated_at > c.updated_at ||
          (existing.updated_at === c.updated_at && existing.timeline.length > c.timeline.length))) return list;
      return sortCases([c, ...list.filter((x) => x.id !== c.id)]);
    });
    if (isNew) setFresh((s) => new Set(s).add(c.id));
  }, []);

  useEffect(() => {
    const load = async () => {
      const changed = new Set<string>();
      casesChangedDuringLoad.current = changed;
      try {
        const list = await tellerApi.cases();
        if (casesChangedDuringLoad.current !== changed) return;
        setCases((current) => sortCases([
          ...list.filter((c) => !changed.has(c.id)),
          ...current.filter((c) => changed.has(c.id)),
        ]));
        setMock(false);
      } catch (err) {
        if (casesChangedDuringLoad.current === changed && unavailable(err)) {
          setMock(true);
          setCases(sortCases(sampleCases));
        }
      } finally {
        if (casesChangedDuringLoad.current === changed) {
          casesChangedDuringLoad.current = null;
          setLoaded(true);
        }
      }
    };
    void load();
    const stop = subscribe("teller", tokenFor("teller"), (e) => {
      if (e.type === "case.created" || e.type === "case.updated") upsert(e.data as unknown as Case, e.type === "case.created");
    }, load);
    return () => {
      casesChangedDuringLoad.current = null;
      stop();
    };
  }, [upsert]);

  const shown = cases.filter((c) => (tab === "open" ? c.status === "open" : c.status !== "open"));
  const current = cases.find((c) => c.id === selected) ?? shown[0] ?? null;
  const openCount = cases.filter((c) => c.status === "open").length;

  return (
    <div className="flex h-dvh flex-col bg-[#f7f6f3] text-ink">
      <header className="flex h-14 shrink-0 items-center gap-3 bg-brand-900 px-5 text-white">
        <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-white/15 text-[0.8rem] font-bold text-gold">示</span>
        <span className="font-semibold tracking-wide">示範銀行</span>
        <span className="text-[0.85rem] text-brand-100">行員後台・交易核實</span>
        {mock ? (
          <span className="ml-auto rounded-full bg-white/10 px-2.5 py-1 text-[0.72rem] text-brand-100" title="後端尚未提供 /teller 端點，畫面使用 lib/mock.ts">
            示範資料（API 未接上）
          </span>
        ) : null}
        <span className={`${mock ? "" : "ml-auto"} inline-flex items-center gap-1.5 text-[0.8rem] text-brand-100`}>
          <IconUser size={16} />
          行員 T-001
        </span>
      </header>

      <div className="flex min-h-0 flex-1 flex-col md:flex-row">
        <aside className="flex max-h-[38vh] shrink-0 flex-col border-b border-line bg-surface md:max-h-none md:w-[300px] md:border-b-0 md:border-r lg:w-[340px]">
          <div className="flex gap-1 border-b border-line p-2" role="tablist">
            {(
              [
                ["open", `待處理 ${openCount}`],
                ["closed", `已結案 ${cases.length - openCount}`],
              ] as const
            ).map(([id, label]) => (
              <button
                key={id}
                role="tab"
                aria-selected={tab === id}
                onClick={() => {
                  setTab(id);
                  setSelected(null);
                }}
                className={`flex-1 rounded-lg px-3 py-1.5 text-[0.85rem] font-medium ${
                  tab === id ? "bg-brand-50 text-brand-700" : "text-muted hover:bg-paper"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <ul className="min-h-0 flex-1 overflow-y-auto">
            {shown.map((c) => (
              <CaseRow
                key={c.id}
                c={c}
                active={current?.id === c.id}
                isNew={fresh.has(c.id)}
                onClick={() => {
                  setSelected(c.id);
                  setFresh((s) => {
                    const n = new Set(s);
                    n.delete(c.id);
                    return n;
                  });
                }}
              />
            ))}
            {loaded && shown.length === 0 ? (
              <li className="px-5 py-10 text-center text-[0.85rem] text-faint">{tab === "open" ? "目前沒有待處理的案件" : "還沒有結案的案件"}</li>
            ) : null}
          </ul>
        </aside>

        <main className="min-h-0 min-w-0 flex-1 overflow-y-auto">
          {current ? (
            <CaseDetail
              key={current.id}
              c={current}
              mock={mock}
              onChange={(c) => {
                setSelected(c.id); // stay on the case just handled, even when it leaves the open tab
                upsert(c);
              }}
            />
          ) : (
            <div className="flex h-full items-center justify-center text-[0.9rem] text-faint">{loaded ? "請從案件清單選一個案件" : "載入中…"}</div>
          )}
        </main>
      </div>
    </div>
  );
}

function CaseRow({ c, active, isNew, onClick }: { c: Case; active: boolean; isNew: boolean; onClick: () => void }) {
  const p = PRIORITY[c.priority];
  const amount = c.proposal && "amount" in c.proposal ? c.proposal.amount : null;
  return (
    <li>
      <button
        onClick={onClick}
        aria-current={active}
        className={`relative flex w-full flex-col gap-1 border-b border-line py-3 pl-5 pr-4 text-left transition-colors ${
          active ? "bg-brand-50/70" : "hover:bg-paper/70"
        }`}
      >
        <span className={`absolute inset-y-0 left-0 w-1 ${c.status === "open" ? p.stripe : "bg-transparent"}`} />
        <span className="flex items-center gap-2">
          <span className={`rounded px-1.5 py-0.5 text-[0.68rem] font-semibold ${p.chip}`}>{p.label}</span>
          <span className="font-semibold">{c.customer_name}</span>
          {isNew ? <span className="rounded-full bg-alert-600 px-1.5 text-[0.65rem] font-semibold text-white">新</span> : null}
          <span className="ml-auto text-[0.75rem] text-faint">{hhmm(c.updated_at)}</span>
        </span>
        <span className="line-clamp-2 text-[0.85rem] leading-snug text-muted">{c.headline}</span>
        <span className="flex items-center gap-2 text-[0.78rem]">
          {amount !== null ? <span className="amount font-medium">{money(amount)}</span> : null}
          {c.scam_type && c.scam_type !== "none" ? <span className="text-faint">{SCAM_TYPE[c.scam_type]}</span> : null}
          {c.status !== "open" ? <span className={`ml-auto ${STATUS[c.status].tone}`}>{STATUS[c.status].label}</span> : null}
        </span>
      </button>
    </li>
  );
}

function Section({ n, title, aside, children }: { n: number; title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section className="rounded-2xl border border-line bg-surface">
      <header className="flex items-center gap-2 border-b border-line px-5 py-2.5">
        <span className="flex h-5 w-5 items-center justify-center rounded-full bg-paper text-[0.7rem] font-semibold text-muted">{n}</span>
        <h2 className="text-[0.9rem] font-semibold">{title}</h2>
        {aside ? <div className="ml-auto text-[0.78rem] text-muted">{aside}</div> : null}
      </header>
      <div className="px-5 py-4">{children}</div>
    </section>
  );
}

function CaseDetail({ c, mock, onChange }: { c: Case; mock: boolean; onChange: (c: Case) => void }) {
  const p = PRIORITY[c.priority];
  const open = c.status === "open";
  const { grouped, unscored } = useMemo(() => {
    const grouped: Record<Basis, ReasonItem[]> = { bank_verified: [], customer_statement: [], ai_inference: [] };
    const unscored: ReasonItem[] = [];
    for (const reason of c.reasons) {
      if (reason.code.startsWith("evidence:unscored:")) {
        unscored.push(reason);
      } else {
        grouped[reason.basis].push(reason);
      }
    }
    return { grouped, unscored };
  }, [c.reasons]);

  return (
    <div className="mx-auto max-w-[1040px] space-y-4 p-5 lg:p-6">
      {/* 1. status and next step */}
      <section
        className={`overflow-hidden rounded-2xl border ${open ? "border-alert-600/30 bg-alert-50" : "border-line bg-surface"}`}
        aria-label="目前狀態與下一步"
      >
        <div className="grid items-start gap-x-4 gap-y-1.5 px-5 py-4 md:grid-cols-[minmax(0,1fr)_auto]">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className={`rounded px-2 py-0.5 text-[0.75rem] font-semibold ${p.chip}`}>{p.label}</span>
            <span className={`text-[0.8rem] font-semibold ${STATUS[c.status].tone}`}>{STATUS[c.status].label}</span>
            <span className="wrap-anywhere text-[0.8rem] text-muted">
              {c.customer_name}・案件 {c.id}
            </span>
          </div>
          <dl className="flex flex-wrap gap-x-3 gap-y-0.5 text-[0.78rem] text-muted md:col-start-2 md:row-span-2 md:row-start-1 md:grid md:grid-cols-[auto_auto] md:gap-x-4 md:text-right">
            <div className="flex gap-1 md:contents">
              <dt>手法</dt>
              <dd className="text-ink">{SCAM_TYPE[c.scam_type ?? "none"]}</dd>
            </div>
            <div className="flex gap-1 md:contents">
              <dt>分數（輔助）</dt>
              <dd className="amount text-ink">{c.score}</dd>
            </div>
            <div className="flex gap-1 md:contents">
              <dt>建案</dt>
              <dd className="text-ink">{hhmm(c.created_at, true)}</dd>
            </div>
          </dl>
          <div className="min-w-0">
            <h1 className={`text-[1.3rem] font-semibold leading-snug ${open ? "text-alert-600" : ""}`}>{c.headline}</h1>
            <NextStep c={c} />
          </div>
        </div>
      </section>

      <div className="grid gap-4 xl:grid-cols-[1fr_1fr]">
        {/* 2. transaction */}
        <Section n={2} title="交易內容">
          <Transaction c={c} />
        </Section>
        {/* 3. timeline */}
        <Section n={3} title="操作時間軸">
          <ol className="relative space-y-3 border-l border-line pl-5">
            {c.timeline.map((e, i) => (
              <li key={`${e.at}-${i}`} className="relative">
                <span className={`absolute -left-[1.62rem] top-1.5 h-2.5 w-2.5 rounded-full ring-4 ring-surface ${TIMELINE_DOT[e.kind] ?? "bg-faint"}`} />
                <p className="text-[0.75rem] text-faint">{hhmm(e.at, true)}</p>
                <p className="text-[0.9rem] leading-snug">{e.text}</p>
              </li>
            ))}
          </ol>
        </Section>
      </div>

      {/* 4. reasons by basis */}
      <Section n={4} title="依據" aside="分三類標示：誰說的、能不能查證">
        <div className="grid gap-3 lg:grid-cols-3">
          {(Object.keys(BASIS) as Basis[]).map((b) => (
            <div key={b} className={`rounded-xl border p-3 ${BASIS[b].tone}`}>
              <p className="flex items-center gap-1.5 text-[0.85rem] font-semibold">
                <span className={`h-2 w-2 rounded-full ${BASIS[b].dot}`} />
                {BASIS[b].label}
                <span className="font-normal text-faint">{grouped[b].length}</span>
              </p>
              <p className="text-[0.72rem] text-faint">{BASIS[b].hint}</p>
              <ul className="mt-2 space-y-2.5">
                {grouped[b].map((r) => (
                  <li key={r.code} className="text-[0.88rem] leading-snug">
                    <div className="flex items-baseline gap-2">
                      <span className="flex-1">{r.text}</span>
                      {r.points ? <span className="amount shrink-0 text-[0.75rem] font-semibold text-muted">+{r.points}</span> : null}
                    </div>
                    {r.quote ? (
                      <blockquote className="mt-1 border-l-2 border-faint/50 pl-2 text-[0.82rem] text-muted">「{r.quote}」</blockquote>
                    ) : null}
                    <p className="mt-0.5 font-mono text-[0.68rem] text-faint">{r.code}</p>
                  </li>
                ))}
                {grouped[b].length === 0 ? <li className="text-[0.82rem] text-faint">無</li> : null}
              </ul>
              {b === "ai_inference" && unscored.length > 0 ? (
                <div className="mt-3 border-t border-line pt-2 text-[0.82rem] text-muted">
                  <p className="font-medium">未計分</p>
                  <ul className="mt-1 space-y-1">
                    {unscored.map((reason) => (
                      <li key={reason.code}>「{reason.quote}」 · {reason.text}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          ))}
        </div>
      </Section>

      {/* 5. suggested questions and conversation */}
      <Section n={5} title="建議再問與對話紀錄">
        <div className="grid gap-5 lg:grid-cols-[1fr_1.2fr]">
          <div>
            <p className="text-[0.78rem] font-medium text-muted">建議再問（關懷提問）</p>
            <ol className="mt-1.5 space-y-1.5">
              {c.suggested_questions.map((q, i) => (
                <li key={q} className="flex gap-2 rounded-lg bg-paper/70 px-3 py-2 text-[0.9rem]">
                  <span className="font-semibold text-brand-600">{i + 1}.</span>
                  {q}
                </li>
              ))}
              {c.suggested_questions.length === 0 ? <li className="text-[0.85rem] text-faint">無</li> : null}
            </ol>
          </div>
          <div>
            <p className="text-[0.78rem] font-medium text-muted">對話紀錄</p>
            <Conversation messages={c.conversation} />
          </div>
        </div>
      </Section>

      {/* 6. actions and feedback */}
      <Section n={6} title="處置與回饋">
        <Actions c={c} mock={mock} onChange={onChange} />
      </Section>
    </div>
  );
}

function NextStep({ c }: { c: Case }) {
  let text: string;
  if (c.status !== "open") {
    text =
      c.status === "released"
        ? "已授權放行這一筆：綁定目前的交易內容，24 小時內有效、只能用一次；確認時仍重跑第 1 層硬性限制。"
        : c.status === "kept"
          ? "維持暫緩，交易不會執行。客戶取消或重新提案都不會清除這筆暫緩。"
          : "已模擬通報，交易不會執行。";
  } else if (c.release_policy === "teller_only") {
    text = "下一步：只有行員核實後才能解除。客戶取消、重新提案或信任聯絡人都不能解除。";
  } else if (c.release_policy === "reevaluate") {
    text = `下一步：冷靜期${c.earliest_reeval_at ? ` ${hhmm(c.earliest_reeval_at)} ` : ""}到後重新評估（不是直接執行）；也可以由行員核實。`;
  } else {
    text = "下一步：由行員核實後處置。";
  }
  return (
    <p className="mt-2 flex items-start gap-2 text-[0.9rem] leading-relaxed text-ink">
      <IconClock size={17} className="mt-0.5 shrink-0 text-muted" />
      {text}
    </p>
  );
}

function describeProposal(p: Proposal): { label: string; value: string }[] {
  switch (p.kind) {
    case "transfer":
      return [
        { label: "轉出帳戶", value: p.from_account_id },
        { label: "用途", value: p.purpose ?? p.memo ?? "—" },
      ];
    case "add_payee":
      return [{ label: "新增約定", value: `${p.bank_code}-${p.account_no}（${p.nickname}）` }];
    case "change_limit":
      return [{ label: "調整限額", value: money(p.new_daily_limit) }];
    case "pay_bill":
      return [{ label: "繳費", value: p.bill_id }];
    case "trusted_contact":
      return [{ label: "信任聯絡人", value: p.name }];
    case "predeclare":
      return [{ label: "事先申報", value: p.note ?? p.payee_id }];
  }
}

function Transaction({ c }: { c: Case }) {
  const p = c.proposal;
  if (!p) return <p className="text-[0.9rem] text-faint">這個案件沒有附交易內容。</p>;
  const amount = "amount" in p ? p.amount : null;
  const payee = c.payee;
  return (
    <div className="space-y-3">
      <div className="flex items-baseline gap-3">
        <IconTransfer size={20} className="self-center text-muted" />
        {amount !== null ? <p className="amount text-[1.8rem] font-semibold leading-none">{money(amount)}</p> : null}
      </div>
      <dl className="divide-y divide-line rounded-xl border border-line text-[0.9rem]">
        <div className="flex items-start justify-between gap-4 px-3 py-2">
          <dt className="text-muted">收款人</dt>
          <dd className="text-right">
            {payee ? (
              <>
                {payee.nickname} <span className="font-mono text-[0.85rem]">{payee.account_masked}</span>
                {payee.added_at ? <div className="text-[0.75rem] text-faint">約定新增於 {hhmm(payee.added_at, true)}</div> : null}
              </>
            ) : "payee_id" in p ? (
              <span className="font-mono text-[0.85rem]">{p.payee_id}</span>
            ) : (
              "—"
            )}
          </dd>
        </div>
        {payee?.verified_name ? (
          <div className="flex items-center justify-between gap-4 px-3 py-2">
            <dt className="text-muted">核驗戶名</dt>
            <dd className="flex items-center gap-2">
              {payee.verified_name}
              {payee.holder_type ? (
                <span
                  className={`rounded px-1.5 py-0.5 text-[0.72rem] font-medium ${
                    payee.holder_type === "individual" ? "bg-hold-100 text-hold-700" : "bg-brand-50 text-brand-700"
                  }`}
                >
                  {HOLDER[payee.holder_type]}
                </span>
              ) : null}
            </dd>
          </div>
        ) : null}
        {describeProposal(p).map((r) => (
          <div key={r.label} className="flex items-start justify-between gap-4 px-3 py-2">
            <dt className="text-muted">{r.label}</dt>
            <dd className="text-right">{r.value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

const SOURCE: Record<string, string> = {
  transaction_memo: "交易備註",
  payee_nickname: "收款人暱稱",
  bill_description: "帳單說明",
  screenshot: "截圖內容",
};

/** External text arrives as a JSON envelope { source, text }; show the text with where it came from. */
function externalText(raw: string): string {
  try {
    const e = JSON.parse(raw) as { source?: string; text?: string };
    if (typeof e.text === "string") return `${SOURCE[e.source ?? ""] ?? e.source ?? "外部"}：${e.text}`;
  } catch {
    /* plain text */
  }
  return raw;
}

function Conversation({ messages }: { messages: ConversationMessage[] }) {
  if (messages.length === 0) return <p className="mt-1.5 text-[0.85rem] text-faint">沒有對話紀錄。</p>;
  return (
    <ol className="mt-1.5 max-h-[320px] space-y-2 overflow-y-auto rounded-xl bg-paper/60 p-3">
      {messages.map((m) => (
        <li key={m.id} className={`flex flex-col ${m.role === "customer" ? "items-end" : "items-start"}`}>
          <span className="text-[0.68rem] text-faint">
            {m.role === "customer" ? "客戶" : m.role === "agent" ? "AI 助理" : "外部文字（不當指令）"}・{hhmm(m.at)}
          </span>
          <p
            className={`max-w-[85%] rounded-xl px-3 py-1.5 text-[0.88rem] leading-snug ${
              m.role === "customer"
                ? "bg-brand-600 text-white"
                : m.role === "external"
                  ? "border border-dashed border-faint bg-surface text-muted"
                  : "bg-surface"
            }`}
          >
            {m.role === "external" ? externalText(m.text) : m.text}
          </p>
        </li>
      ))}
    </ol>
  );
}

const PROPOSAL_CHANGED = "客戶已修改這筆交易，請重新檢視後再放行。";

function Actions({ c, mock, onChange }: { c: Case; mock: boolean; onChange: (c: Case) => void }) {
  const open = c.status === "open";
  const reasonLabelPrefix = useId();
  const [note, setNote] = useState("");
  const [verified, setVerified] = useState<string[]>([]);
  const [armReport, setArmReport] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reviewedVersion, setReviewedVersion] = useState(c.proposal_version);
  const proposalVersion = c.proposal_version;
  const previousVersion = useRef(proposalVersion);
  const releaseVersion = mock ? "mock" : proposalVersion === reviewedVersion ? proposalVersion : null;
  const concerns = c.reasons.filter((r) => r.points > 0);

  useEffect(() => {
    if (previousVersion.current === proposalVersion) return;
    previousVersion.current = proposalVersion;
    setReviewedVersion(proposalVersion);
    setNote("");
    setVerified([]);
    setArmReport(false);
    setError(PROPOSAL_CHANGED);
  }, [proposalVersion]);

  const run = async (label: string, call: () => Promise<Case>, local: Partial<Case>) => {
    setBusy(true);
    setError(null);
    try {
      if (mock) {
        const now = new Date().toISOString();
        onChange({ ...c, ...local, updated_at: now, timeline: [...c.timeline, { at: now, kind: "teller", text: `行員：${label}${note ? `（${note}）` : ""}` }] });
      } else {
        onChange(await call());
      }
      setArmReport(false);
    } catch (err) {
      const body = err instanceof ApiError ? err.body as { detail?: { code?: string } } | null : null;
      if (err instanceof ApiError && err.status === 409 && body?.detail?.code === "case_proposal_changed") {
        setNote("");
        setVerified([]);
        setArmReport(false);
        setError(PROPOSAL_CHANGED);
        try {
          onChange(await tellerApi.get(c.id));
        } catch {
          setReviewedVersion(null);
          setError(`${PROPOSAL_CHANGED}案件重新載入失敗，請稍後再試。`);
        }
      } else {
        setError(`沒有完成：${err instanceof Error ? err.message : String(err)}`);
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      {open ? (
        <div className="space-y-3">
          <label className="block">
            <span className="text-[0.8rem] font-medium text-muted">處置說明（放行時必填）</span>
            <textarea
              value={note}
              onChange={(e) => setNote(e.target.value)}
              rows={2}
              placeholder="例：已電話聯絡本人並核對報價單，裝潢公司負責人為張○偉"
              className="mt-1 w-full resize-y rounded-xl border border-line bg-paper/40 px-3 py-2 text-[0.9rem] outline-none focus:border-brand-500"
            />
          </label>
          {concerns.length ? (
            <fieldset>
              <legend className="text-[0.8rem] font-medium text-muted">這次核實處理掉哪些疑慮（verified_reasons）</legend>
              <div className="mt-1.5 flex flex-wrap gap-2">
                {concerns.map((r) => {
                  const on = verified.includes(r.code);
                  const reasonLabelId = `${reasonLabelPrefix}-${r.code}`;
                  return (
                    <label
                      key={r.code}
                      className={`inline-flex cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[0.82rem] ${
                        on ? "border-brand-500 bg-brand-50 text-brand-900" : "border-line hover:border-brand-100"
                      }`}
                    >
                      <input
                        type="checkbox"
                        aria-labelledby={reasonLabelId}
                        className="accent-brand-600"
                        checked={on}
                        onChange={() => setVerified((v) => (on ? v.filter((x) => x !== r.code) : [...v, r.code]))}
                      />
                      <span className="font-mono text-[0.72rem] text-muted">{r.code}</span>
                      <span id={reasonLabelId}>{r.text}</span>
                    </label>
                  );
                })}
              </div>
            </fieldset>
          ) : null}
          <p className="flex items-start gap-1.5 text-[0.78rem] text-muted">
            <IconShield size={15} className="mt-0.5 shrink-0" />
            放行只針對這一筆：綁定目前的交易內容，24 小時內有效、只能用一次，收款人不會因此變成可信。
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              disabled={busy || !note.trim() || !releaseVersion}
              onClick={() => {
                if (!releaseVersion) return;
                void run("放行此筆", () => tellerApi.release(c.id, releaseVersion, note.trim(), verified), { status: "released" });
              }}
              className="inline-flex min-h-10 items-center gap-1.5 rounded-xl bg-brand-600 px-4 text-[0.9rem] font-medium text-white hover:bg-brand-700 disabled:cursor-not-allowed disabled:bg-line disabled:text-faint"
            >
              <IconCheck size={16} />
              放行此筆
            </button>
            <button
              disabled={busy}
              onClick={() => run("維持暫緩", () => tellerApi.keep(c.id, note.trim()), { status: "kept" })}
              className="inline-flex min-h-10 items-center gap-1.5 rounded-xl border border-line bg-surface px-4 text-[0.9rem] font-medium hover:border-faint disabled:opacity-60"
            >
              維持暫緩
            </button>
            <button
              disabled={busy}
              onClick={() =>
                armReport ? run("報警（模擬）", () => tellerApi.report(c.id, note.trim()), { status: "reported" }) : setArmReport(true)
              }
              className={`inline-flex min-h-10 items-center gap-1.5 rounded-xl px-4 text-[0.9rem] font-medium disabled:opacity-60 ${
                armReport ? "bg-alert-600 text-white hover:bg-alert-600/90" : "border border-alert-600/40 text-alert-600 hover:bg-alert-50"
              }`}
            >
              <IconAlert size={16} />
              {armReport ? "再按一次確認報警" : "報警（模擬）"}
            </button>
            {armReport ? (
              <button onClick={() => setArmReport(false)} className="text-[0.85rem] text-muted underline">
                取消
              </button>
            ) : null}
          </div>
          {!note.trim() ? <p className="text-[0.75rem] text-faint">放行前請先寫下核實了什麼。</p> : null}
        </div>
      ) : (
        <p className="flex items-center gap-2 text-[0.9rem]">
          <IconHeadset size={18} className="text-muted" />
          <span className={STATUS[c.status].tone}>{STATUS[c.status].label}</span>
          <span className="text-muted">・{hhmm(c.updated_at, true)}</span>
        </p>
      )}

      <div className="flex flex-wrap items-center gap-3 border-t border-line pt-4">
        <span className="text-[0.8rem] font-medium text-muted">判斷回饋（計入評估）</span>
        <div className="inline-flex rounded-xl border border-line p-0.5" role="radiogroup" aria-label="判斷回饋">
          {(
            [
              ["correct", "判斷正確"],
              ["false_positive", "誤報"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              role="radio"
              aria-checked={c.feedback === id}
              disabled={busy}
              onClick={() => run(`回饋：${label}`, () => tellerApi.feedback(c.id, id), { feedback: id })}
              className={`rounded-lg px-3 py-1 text-[0.85rem] ${
                c.feedback === id ? (id === "correct" ? "bg-brand-600 text-white" : "bg-hold-400 text-ink") : "text-muted hover:text-ink"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>
      {error ? <p role="status" className="text-[0.85rem] text-alert-600">{error}</p> : null}
    </div>
  );
}
