"use client";

import { useEffect, useState } from "react";

import { IconCheck, IconHeadset, IconPause, IconPhone, IconShield } from "@/components/icons";
import { contactApi, currentCustomer, hhmm, subscribe, tokenFor, unavailable } from "@/lib/api";
import type { ContactNotification } from "@/lib/contracts";
import { sampleNotifications } from "@/lib/mock";

/*
  Trusted-contact page (DESIGN 12.1 /contact, 5.5). Minimal information by default: who, that a transaction is on hold,
  and how to reach them. A contact cannot release a hold; "這可能是詐騙" only escalates the case.
  Customer-side palette: amber, never red.
*/

type Reply = "calling" | "will_contact" | "flagged";

export default function ContactPage() {
  const [items, setItems] = useState<ContactNotification[]>([]);
  const [mock, setMock] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [replies, setReplies] = useState<Record<string, Reply[]>>({});
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const customer = currentCustomer();
    let loading: Set<string> | null = null;
    const load = async () => {
      const changed = new Set<string>();
      loading = changed;
      try {
        const list = await contactApi.notifications(customer);
        if (loading !== changed) return;
        setItems((current) => [
          ...current.filter((n) => changed.has(n.id)),
          ...list.filter((n) => !changed.has(n.id)),
        ].sort((a, b) => b.created_at.localeCompare(a.created_at)));
        setMock(false);
      } catch (err) {
        if (loading === changed && unavailable(err)) {
          setMock(true);
          setItems(sampleNotifications);
        }
      } finally {
        if (loading === changed) {
          loading = null;
          setLoaded(true);
        }
      }
    };
    void load();
    const stop = subscribe("contact", tokenFor("contact", customer), (e) => {
      if (e.type !== "contact.notification") return;
      const n = e.data as unknown as ContactNotification;
      loading?.add(n.id);
      setItems((list) => [n, ...list.filter((x) => x.id !== n.id)]);
    }, load);
    return () => {
      loading = null;
      stop();
    };
  }, []);

  const mark = (id: string, r: Reply) => setReplies((s) => ({ ...s, [id]: [...(s[id] ?? []).filter((x) => x !== r), r] }));

  const flag = async (n: ContactNotification) => {
    setError(null);
    try {
      if (!mock) await contactApi.flag(n.id);
      mark(n.id, "flagged");
    } catch {
      setError("沒有送出，請再按一次，或直接撥 165。");
    }
  };

  const [latest, ...older] = items;

  return (
    <div className="min-h-dvh md:flex md:items-center md:justify-center md:py-6">
      <div className="mx-auto flex min-h-dvh w-full max-w-[430px] flex-col bg-paper md:min-h-0 md:h-[860px] md:overflow-hidden md:rounded-[2.2rem] md:border-[6px] md:border-ink md:shadow-[0_30px_60px_-30px_rgba(10,47,45,0.5)]">
        <header className="bg-brand-700 px-5 pb-4 pt-5 text-white">
          <div className="flex items-center gap-2">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-white/15 text-[0.8rem] font-bold text-gold">示</span>
            <span className="text-[0.95rem] font-semibold tracking-wide">示範銀行</span>
            {mock ? <span className="ml-auto rounded-full bg-white/10 px-2 py-0.5 text-[0.68rem] text-brand-100">示範資料</span> : null}
          </div>
          <p className="mt-3 text-[1.15rem] font-semibold">信任聯絡人通知</p>
          <p className="text-[0.8rem] text-brand-100">
            {latest ? `您是 ${latest.customer_display_name} 設定的信任聯絡人` : "您被設定為信任聯絡人"}
          </p>
        </header>

        <main className="flex-1 space-y-4 overflow-y-auto px-4 py-5">
          {latest ? (
            <Notice n={latest} replies={replies[latest.id] ?? []} onReply={mark} onFlag={flag} />
          ) : (
            <p className="py-16 text-center text-[0.9rem] text-faint">{loaded ? "目前沒有需要協助的事。" : "載入中…"}</p>
          )}
          {error ? <p className="rounded-xl bg-hold-50 px-3 py-2 text-[0.85rem] text-hold-700">{error}</p> : null}

          <section className="rounded-[var(--radius-card)] border border-line bg-surface px-4 py-4">
            <h2 className="flex items-center gap-2 text-[0.95rem] font-semibold">
              <IconShield size={18} className="text-brand-600" />
              您可以怎麼幫忙
            </h2>
            <ol className="mt-2.5 space-y-2 text-[0.9rem] leading-relaxed">
              {[
                "用您平常的方式聯絡本人：打平常的號碼或當面問，不要用陌生人提供的號碼。",
                "溫和地問：最近有沒有人要求轉帳、繳保證金，或說帳戶要「監管」？",
                "銀行和警察都不會要求把錢轉到「安全帳戶」。",
              ].map((t, i) => (
                <li key={t} className="flex gap-2.5">
                  <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-paper text-[0.7rem] font-semibold text-muted">{i + 1}</span>
                  {t}
                </li>
              ))}
            </ol>
            <p className="mt-3 rounded-xl bg-paper px-3 py-2 text-[0.82rem] leading-relaxed text-muted">
              您沒辦法解除暫緩，也不需要替本人做決定。交易要由本人與銀行行員核實後才會處理。
            </p>
            <a
              href="tel:165"
              className="mt-3 inline-flex min-h-11 w-full items-center justify-center gap-2 rounded-xl border border-line text-[0.92rem] font-medium text-ink hover:border-brand-100"
            >
              <IconHeadset size={17} />
              撥打 165 反詐騙專線
            </a>
          </section>

          {older.length ? (
            <section>
              <h2 className="px-1 text-[0.8rem] font-medium text-muted">先前的通知</h2>
              <ul className="mt-1.5 divide-y divide-line rounded-xl border border-line bg-surface">
                {older.map((n) => (
                  <li key={n.id} className="px-3 py-2.5 text-[0.85rem]">
                    <span className="text-faint">{hhmm(n.created_at, true)}</span>　{n.message}
                  </li>
                ))}
              </ul>
            </section>
          ) : null}
        </main>
      </div>
    </div>
  );
}

function Notice({
  n,
  replies,
  onReply,
  onFlag,
}: {
  n: ContactNotification;
  replies: Reply[];
  onReply: (id: string, r: Reply) => void;
  onFlag: (n: ContactNotification) => void;
}) {
  const flagged = replies.includes("flagged");
  const willContact = replies.includes("will_contact");
  const details = n.details ? Object.entries(n.details) : [];

  return (
    <article className="card-in overflow-hidden rounded-[var(--radius-card)] border border-hold-400/60 bg-surface shadow-[0_1px_0_rgba(138,90,11,0.06),0_8px_24px_-12px_rgba(138,90,11,0.25)]">
      <header className="flex items-center gap-2 bg-hold-50 px-4 py-2 text-[0.8rem] font-medium tracking-wide text-hold-700">
        <IconPause size={16} />
        交易暫緩中
        <span className="ml-auto text-[0.75rem] font-normal">{hhmm(n.created_at, true)}</span>
      </header>
      <div className="px-4 pb-4 pt-3">
        <h1 className="text-[1.15rem] font-semibold leading-snug">{n.message}</h1>
        <p className="mt-1.5 text-[0.88rem] leading-relaxed text-muted">
          這筆交易目前不會轉出。本人可能正在被詐騙集團聯絡，也可能只是一筆需要確認的正常付款。
        </p>

        {details.length ? (
          <dl className="mt-3 divide-y divide-line rounded-xl border border-line bg-paper/50 text-[0.9rem]">
            {details.map(([k, v]) => (
              <div key={k} className="flex justify-between gap-4 px-3 py-2">
                <dt className="text-muted">{k}</dt>
                <dd className="text-right">{String(v)}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <p className="mt-3 text-[0.78rem] text-faint">為了保護本人，金額、收款人與對話內容不會顯示在這裡。</p>
        )}

        <div className="mt-4 grid gap-2">
          {n.customer_phone ? (
            <a
              href={`tel:${n.customer_phone.replace(/[^\d+]/g, "")}`}
              onClick={() => onReply(n.id, "calling")}
              className="inline-flex min-h-12 items-center justify-center gap-2 rounded-xl bg-brand-600 px-4 text-[1rem] font-medium text-white hover:bg-brand-700"
            >
              <IconPhone size={18} />
              打給本人
              <span className="amount text-[0.85rem] font-normal text-brand-100">{n.customer_phone}</span>
            </a>
          ) : null}
          <button
            type="button"
            onClick={() => onReply(n.id, "will_contact")}
            disabled={willContact}
            className="inline-flex min-h-12 items-center justify-center gap-2 rounded-xl border border-brand-100 bg-brand-50 px-4 text-[1rem] font-medium text-brand-700 hover:border-brand-500 disabled:opacity-70"
          >
            {willContact ? <IconCheck size={18} /> : null}
            {willContact ? "好的，請盡快聯絡本人" : "我會聯絡本人"}
          </button>
          <button
            type="button"
            onClick={() => onFlag(n)}
            disabled={flagged}
            className="inline-flex min-h-12 items-center justify-center gap-2 rounded-xl border border-hold-400 bg-hold-50 px-4 text-[1rem] font-medium text-hold-700 hover:bg-hold-100 disabled:opacity-80"
          >
            {flagged ? <IconCheck size={18} /> : null}
            {flagged ? "已通知銀行優先處理" : "這可能是詐騙"}
          </button>
        </div>

        {flagged ? (
          <p className="mt-3 rounded-xl bg-hold-50 px-3 py-2 text-[0.85rem] leading-relaxed text-hold-700">
            謝謝您。銀行行員會優先核實這個案件；交易仍然暫緩，不會因為這個按鈕而轉出或取消。
          </p>
        ) : willContact ? (
          <p className="mt-3 rounded-xl bg-brand-50 px-3 py-2 text-[0.85rem] leading-relaxed text-brand-700">
            聯絡上之後，可以請本人在 App 裡按「找真人行員」，或直接打給銀行。
          </p>
        ) : null}
      </div>
    </article>
  );
}
