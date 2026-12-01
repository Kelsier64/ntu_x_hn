"use client";

import { useEffect, useState } from "react";

import { AppHeader, Bubble, Composer, PhoneFrame } from "@/components/app/PhoneShell";
import { CardView, money } from "@/components/cards/CardView";
import { sampleCards, sampleCase, sampleConversation } from "@/lib/mock";

/* Visual direction review (PLAN V1): the customer app, every card kind, and a teller case header for contrast. */

const BASIS = {
  bank_verified: { label: "銀行已驗證", tone: "bg-brand-50 text-brand-700" },
  customer_statement: { label: "客戶陳述", tone: "bg-paper text-muted" },
  ai_inference: { label: "AI 推論", tone: "bg-hold-50 text-hold-700" },
};

export default function DesignPage() {
  const [elder, setElder] = useState(false);
  useEffect(() => {
    document.documentElement.classList.toggle("elder", elder);
    return () => document.documentElement.classList.remove("elder");
  }, [elder]);

  const byId = Object.fromEntries(sampleCards.map((c) => [c.id, c]));

  return (
    <main className="mx-auto max-w-[1280px] px-4 py-8 md:px-8">
      <div className="flex flex-wrap items-end gap-4">
        <div>
          <p className="text-[0.8rem] font-medium tracking-wide text-brand-600">示範銀行・視覺方向</p>
          <h1 className="text-[1.6rem] font-semibold">客戶端卡片與版面</h1>
        </div>
        <label className="ml-auto inline-flex items-center gap-2 rounded-full border border-line bg-surface px-3 py-1.5 text-[0.85rem]">
          <input type="checkbox" checked={elder} onChange={(e) => setElder(e.target.checked)} />
          長輩模式（字體 1.4 倍）
        </label>
      </div>

      <div className="mt-8 grid gap-10 lg:grid-cols-[400px_1fr]">
        <section>
          <h2 className="mb-3 text-[0.85rem] font-medium text-muted">/app：詐騙場景，被暫緩的那一刻</h2>
          <PhoneFrame>
            <AppHeader name="陳○華" balance={money(1286450)} />
            <div className="flex-1 space-y-3 overflow-y-auto px-3 py-4">
              {sampleConversation.map((m) =>
                "card" in m ? (
                  <CardView key={m.card} card={byId[m.card]} />
                ) : (
                  <Bubble key={m.id} role={m.role}>
                    {m.text}
                  </Bubble>
                ),
              )}
            </div>
            <Composer />
          </PhoneFrame>
        </section>

        <section>
          <h2 className="mb-3 text-[0.85rem] font-medium text-muted">全部卡片（統一樣式：標題 → 內容 → 選項 → 直接輸入）</h2>
          <div className="columns-1 gap-4 md:columns-2 [&>*]:mb-4 [&>*]:break-inside-avoid">
            {sampleCards.map((c) => (
              <CardView key={c.id} card={c} />
            ))}
          </div>
        </section>
      </div>

      <section className="mt-12">
        <h2 className="mb-3 text-[0.85rem] font-medium text-muted">/teller：行員端案件頁（紅色只出現在這裡）</h2>
        <div className="overflow-hidden rounded-2xl border border-line bg-surface">
          <div className="flex flex-wrap items-center gap-3 border-b border-line bg-alert-50 px-5 py-3">
            <span className="rounded-md bg-alert-600 px-2 py-0.5 text-[0.75rem] font-semibold text-white">緊急</span>
            <p className="font-semibold text-alert-600">{sampleCase.headline}</p>
            <span className="ml-auto text-[0.8rem] text-muted">分數 {sampleCase.score}（輔助）</span>
          </div>
          <div className="grid gap-6 p-5 md:grid-cols-[1fr_1.2fr]">
            <div>
              <p className="text-[0.8rem] text-muted">交易</p>
              <p className="amount text-[1.4rem] font-semibold">{money(500000)}</p>
              <p className="text-[0.9rem]">{sampleCase.customer_name} → 812-****-3301（核驗戶名：張○偉，個人）</p>
              <p className="mt-4 text-[0.8rem] text-muted">時間軸</p>
              <ol className="mt-1 space-y-1.5 border-l border-line pl-3 text-[0.85rem]">
                {sampleCase.timeline.map((e) => (
                  <li key={e.text}>{e.text}</li>
                ))}
              </ol>
            </div>
            <div>
              <p className="text-[0.8rem] text-muted">依據</p>
              <ul className="mt-1 space-y-1.5">
                {sampleCase.reasons.map((r) => (
                  <li key={r.code} className="flex items-start gap-2 text-[0.9rem]">
                    <span className={`shrink-0 rounded-md px-1.5 py-0.5 text-[0.7rem] ${BASIS[r.basis].tone}`}>{BASIS[r.basis].label}</span>
                    <span>
                      {r.text}
                      {r.quote ? <span className="text-muted">「{r.quote}」</span> : null}
                    </span>
                  </li>
                ))}
              </ul>
              <p className="mt-4 text-[0.8rem] text-muted">建議再問</p>
              <ul className="mt-1 list-disc pl-5 text-[0.9rem]">
                {sampleCase.suggested_questions.map((q) => (
                  <li key={q}>{q}</li>
                ))}
              </ul>
            </div>
          </div>
        </div>
      </section>
    </main>
  );
}
