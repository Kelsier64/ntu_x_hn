"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { AppHeader, Bubble, Composer } from "@/components/app/PhoneShell";
import { CardView, money } from "@/components/cards/CardView";
import {
  ApiError,
  answerCard,
  cancelCard,
  confirmCard,
  demoApi,
  currentCustomer,
  getHistory,
  getSummary,
  sendChat,
  subscribe,
  tokenFor,
  verifyCard,
  type ConfirmResult,
  type StreamEvent,
  type Summary,
} from "@/lib/api";
import { syncClock } from "@/lib/clock";
import { isActionable, type Answer, type Card, type CardOption, type ConversationMessage } from "@/lib/contracts";

/* Customer app (DESIGN 12.1 /app). The frontend makes no risk decisions; it only shows backend cards (12.2). */

type Item = { kind: "msg"; msg: ConversationMessage } | { kind: "card"; id: string };
const itemId = (item: Item) => item.kind === "msg" ? item.msg.id : item.id;
const cooldownKey = (id: string) => `app.cooldown.acknowledged.${id}`;

function storedAcknowledgement(card: Card): boolean {
  try {
    return card.kind === "cooldown" && localStorage.getItem(cooldownKey(card.id)) === "1";
  } catch {
    return false;
  }
}

function historyItems(messages: ConversationMessage[], cards: Card[]): Item[] {
  const chronological: (Item & { at: string })[] = [
    // Tool results are kept for the model and audit trail (CONTRACTS 6).
    ...messages.filter((m) => m.role === "customer" || m.role === "agent")
      .map((m) => ({ kind: "msg" as const, msg: m, at: m.at })),
    ...cards.map((c) => ({ kind: "card" as const, id: c.id, at: c.created_at })),
  ].sort((a, b) => a.at.localeCompare(b.at));
  const ordered: Item[] = [];
  let replyIndex: number | undefined;
  for (const { at: _at, ...item } of chronological) {
    // History associates a reply with the preceding customer turn by timestamp.
    if (item.kind === "msg" && item.msg.role === "agent" && replyIndex !== undefined) {
      ordered.splice(replyIndex++, 0, item);
    } else {
      ordered.push(item);
      if (item.kind === "msg" && item.msg.role === "customer") replyIndex = ordered.length;
    }
  }
  return ordered;
}

function needsResponse(card: Card): boolean {
  return isActionable(card) && (card.required || ["cooldown", "questionnaire", "form", "verify"].includes(card.kind) ||
    (card.kind === "confirm" && card.options.length > 0));
}

export default function CustomerApp() {
  const [items, setItems] = useState<Item[]>([]);
  const [cards, setCards] = useState<Record<string, Card>>({});
  const [acknowledged, setAcknowledged] = useState<Set<string>>(new Set());
  const [summary, setSummary] = useState<Summary | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const nextCustomerMessageId = useRef(0);
  const cardsChangedDuringSync = useRef<Set<string> | null>(null);

  const putCard = useCallback((card: Card) => {
    cardsChangedDuringSync.current?.add(card.id);
    if (storedAcknowledgement(card)) {
      setAcknowledged((ids) => ids.has(card.id) ? ids : new Set(ids).add(card.id));
    }
    setCards((c) => {
      const current = c[card.id];
      // Chat, action responses and the live outbox can deliver the same card in either order.
      if (current && current.status !== card.status) {
        if (["executed", "cancelled", "expired", "superseded"].includes(current.status)) return c;
        if (card.status === "proposed" && ["confirmed", "answered"].includes(current.status)) return c;
      }
      return { ...c, [card.id]: card };
    });
    setItems((list) => (list.some((i) => i.kind === "card" && i.id === card.id) ? list : [...list, { kind: "card", id: card.id }]));
  }, []);

  const refreshSummary = useCallback(() => {
    getSummary().then(setSummary).catch(() => undefined);
  }, []);

  const syncCards = useCallback(async (signal: AbortSignal) => {
    const changed = new Set<string>();
    cardsChangedDuringSync.current = changed;
    try {
      const h = await getHistory();
      if (signal.aborted || cardsChangedDuringSync.current !== changed) return;
      h.cards.filter((card) => !changed.has(card.id)).forEach(putCard);
      refreshSummary();
    } catch {
      /* Keep the cards already shown. */
    } finally {
      if (cardsChangedDuringSync.current === changed) cardsChangedDuringSync.current = null;
    }
  }, [putCard, refreshSummary]);

  const onEvent = useCallback(
    (e: StreamEvent, customerMessageId?: string) => {
      if (e.type === "message.delta") {
        const { message_id, text } = e.data as { message_id: string; text: string };
        setItems((list) => {
          const at = list.findIndex((i) => i.kind === "msg" && i.msg.id === message_id);
          const next = [...list];
          if (at < 0) {
            // Cards can arrive before text on either the chat stream or the outbox.
            const customerAt = customerMessageId ? list.findIndex((i) => itemId(i) === customerMessageId) : -1;
            next.splice(customerAt < 0 ? next.length : customerAt + 1, 0, {
              kind: "msg", msg: { id: message_id, role: "agent", text, at: new Date().toISOString() },
            });
            return next;
          }
          const cur = next[at] as Extract<Item, { kind: "msg" }>;
          next[at] = { kind: "msg", msg: { ...cur.msg, text: cur.msg.text + text } };
          return next;
        });
      } else if (e.type === "card" || e.type === "card.updated") {
        const card = e.data as unknown as Card;
        // A card just created by the server carries the simulated "now" in created_at.
        if (e.type === "card") syncClock(card.created_at);
        putCard(card);
        if (card.status === "executed") refreshSummary();
      } else if (e.type === "error") {
        const code = String(e.data.code ?? "");
        setNotice(code === "aws_credentials" ? "AI 服務的憑證過期了，請更新後再試。" : "連線有點問題，請稍後再試。");
      }
    },
    [putCard, refreshSummary],
  );

  useEffect(() => {
    const lifetime = new AbortController();
    refreshSummary();
    const history = getHistory();
    // Simulated clock: /demo/state when it exists; otherwise the newest card's creation time (close enough right
    // after it was made, which is when a countdown matters on stage).
    demoApi
      .state()
      .then((s) => syncClock(s.now))
      .catch(() =>
        history.then((h) => {
          const newest = h.cards.map((c) => c.created_at).sort().at(-1);
          if (newest) syncClock(newest);
        }),
      )
      .catch(() => undefined);
    history
      .then((h) => {
        if (lifetime.signal.aborted) return;
        const loaded = historyItems(h.messages, h.cards);
        const ids = new Set(loaded.map(itemId));
        const saved = h.cards.filter(storedAcknowledgement);
        if (saved.length) setAcknowledged((current) => new Set([...current, ...saved.map((card) => card.id)]));
        setCards((current) => ({ ...Object.fromEntries(h.cards.map((c) => [c.id, c])), ...current }));
        setItems((current) => [...loaded, ...current.filter((item) => !ids.has(itemId(item)))]);
      })
      .catch(() => undefined);
    const stop = subscribe("customer", tokenFor("customer", currentCustomer()), onEvent, () => {
      void syncCards(lifetime.signal);
    });
    return () => {
      lifetime.abort();
      stop();
    };
  }, [onEvent, refreshSummary, syncCards]);

  const pending = items.flatMap((item) => {
    if (item.kind !== "card") return [];
    const card = cards[item.id];
    return card && needsResponse(card) && !acknowledged.has(card.id) ? [card] : [];
  });
  const first = pending[0];
  const activeCardId = (first?.kind === "questionnaire"
    ? pending.find((card) => card.kind === "cooldown" && card.hold_id === first.hold_id &&
        card.proposal_version === first.proposal_version) ?? first
    : first)?.id;

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [items, cards, activeCardId]);

  const say = async (text: string, cardId: string | null = null, attachmentId?: string) => {
    setNotice(null);
    const messageText = text || "已附上截圖";
    const customerMessageId = `local-${++nextCustomerMessageId.current}`;
    setItems((list) => [...list, { kind: "msg", msg: { id: customerMessageId, role: "customer", text: messageText, at: new Date().toISOString() } }]);
    setBusy(true);
    try {
      await sendChat(text, cardId, (event) => onEvent(event, customerMessageId), attachmentId);
    } catch {
      setNotice("連線有點問題，請稍後再試。");
    } finally {
      setBusy(false);
    }
  };

  const handle = async (card: Card, fn: () => Promise<void>, failure = "操作沒有完成，請再試一次。") => {
    setNotice(null);
    try {
      await fn();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const body = err.body as ({ detail?: { code?: string; cards?: Card[] } | string } & Partial<ConfirmResult>) | null;
        // Layer 1 block: the 409 body is a ConfirmResult with status "rejected" and an info card explaining why.
        if (body?.status === "rejected" && body.card) {
          if (card.kind === "verify") putCard({ ...card, status: "cancelled" });
          putCard(body.card);
          if (body.next_card) putCard(body.next_card);
          setNotice("這筆交易沒有辦法執行，原因寫在下方的卡片裡。");
          return;
        }
        const detail = typeof body?.detail === "object" ? body.detail : undefined;
        if (card.kind === "verify" && detail?.code === "hold_open") putCard({ ...card, status: "cancelled" });
        detail?.cards?.forEach(putCard);
        setNotice(
          detail?.code === "hold_open"
            ? "這筆交易目前暫緩中，請先完成下方的確認。"
            : detail?.code === "version_mismatch"
              ? "這張卡片的內容已經更新，請看最新的那一張。"
              : "這張卡片已經處理過了。",
        );
      } else {
        setNotice(failure);
      }
    }
  };

  const onOption = (card: Card, option: CardOption) =>
    handle(card, async () => {
      if (card.kind === "cooldown") {
        setAcknowledged((ids) => new Set(ids).add(card.id));
        if (option.id === "acknowledge") {
          try {
            localStorage.setItem(cooldownKey(card.id), "1");
          } catch {
            /* Keep the acknowledgement in memory when storage is unavailable. */
          }
          return;
        }
      }
      if (option.action === "confirm") {
        const r = await confirmCard(card);
        putCard(r.card);
        if (r.next_card) putCard(r.next_card);
        if (r.status === "executed") refreshSummary();
      } else if (option.action === "cancel") {
        const r = await cancelCard(card);
        putCard(r.card);
        if (card.kind === "verify" && !card.hold_id) {
          const parent = Object.values(cards).find((candidate) => candidate.kind === "confirm" &&
            candidate.status === "confirmed" && candidate.proposal_version === card.proposal_version);
          if (parent) putCard({ ...parent, status: "cancelled" });
        }
      } else {
        await say(option.label, card.id);
      }
    });

  const onAnswers = (card: Card, answers: Answer[]) =>
    handle(card, async () => {
      const r = await answerCard(card, answers);
      putCard(r.card);
      r.next_cards.forEach(putCard);
    });

  const onVerify = (card: Card, code: string) =>
    handle(card, async () => {
      const r = await verifyCard(card, code);
      putCard(r.card);
      if (r.next_card) putCard(r.next_card);
      if (r.status === "executed") {
        // Standalone OTP cards have no hold ID, so C6 does not stream their status changes.
        putCard({ ...card, status: "executed" });
        refreshSummary();
      }
    }, "驗證碼不正確或已過期，請再試一次。");

  const [elder, setElder] = useState(false);
  useEffect(() => {
    try {
      setElder(localStorage.getItem("app.elder") === "1");
    } catch {
      /* private window */
    }
  }, []);
  useEffect(() => {
    document.documentElement.classList.toggle("elder", elder);
    try {
      localStorage.setItem("app.elder", elder ? "1" : "0");
    } catch {
      /* private window */
    }
    return () => document.documentElement.classList.remove("elder");
  }, [elder]);

  const account = summary?.accounts.find((a) => a.is_primary) ?? summary?.accounts[0];
  const accountLabel = account?.account_no ? `活期 ****${account.account_no.slice(-4)}` : "活期帳戶";

  // The live verify card, if any: its code arrives as a simulated SMS banner (demo only, see SimulatedSms).
  const liveVerifyId = activeCardId && cards[activeCardId]?.kind === "verify" ? activeCardId : null;

  return (
    <div className="min-h-dvh md:flex md:items-center md:justify-center md:py-6">
      <div className="relative mx-auto flex h-dvh w-full max-w-[430px] flex-col overflow-hidden bg-paper md:h-[860px] md:rounded-[2.2rem] md:border-[6px] md:border-ink md:shadow-[0_30px_60px_-30px_rgba(10,47,45,0.5)]">
        {DEMO_SMS && liveVerifyId ? <SimulatedSms key={liveVerifyId} cardId={liveVerifyId} /> : null}
        <AppHeader name={summary?.customer.name ?? "您好"} balance={account ? money(account.balance) : "—"} account={accountLabel} elder={elder} onElder={setElder} />
        <div ref={scroller} className="flex-1 space-y-3 overflow-y-auto px-3 py-4">
          {items.length === 0 ? (
            <Bubble role="agent">您好，我是示範銀行的 AI 助理。查餘額、轉帳、繳費都可以直接跟我說；會動到錢的操作，都會先請您確認。</Bubble>
          ) : null}
          {items.map((i) => {
            if (i.kind === "msg") return <Bubble key={i.msg.id} role={i.msg.role}>{i.msg.text}</Bubble>;
            const card = cards[i.id];
            if (!card) return null;
            const acknowledgedCooldown = isActionable(card) && acknowledged.has(card.id);
            if (needsResponse(card) && !acknowledgedCooldown && activeCardId !== card.id) return null;
            return (
              <CardView
                key={i.id}
                card={acknowledgedCooldown ? { ...card, options: card.options.filter((o) => o.id !== "acknowledge") } : card}
                readOnly={acknowledgedCooldown && Boolean(activeCardId)}
                onOption={onOption}
                onAnswers={onAnswers}
                onVerify={onVerify}
                onFreeText={(c, text) => say(text, c.id)}
              />
            );
          })}
          {busy ? <p className="pl-9 text-[0.8rem] text-faint">處理中…</p> : null}
        </div>
        {notice ? <p className="border-t border-hold-100 bg-hold-50 px-4 py-2 text-[0.85rem] text-hold-700">{notice}</p> : null}
        <Composer onSend={(text, attachmentId) => say(text, null, attachmentId)} />
      </div>
    </div>
  );
}

/*
  Simulated SMS (V2 feedback: customers on /app alone could not find the code). The real bank sends the OTP by SMS,
  outside the app and outside the agent. Here the demo console's GET /demo/otp/{card_id} stands in for the phone's
  message app: the code is shown in a banner over the phone frame, never added to the chat, logs or agent input.
  Turn it off with NEXT_PUBLIC_DEMO_SMS=off (for example when presenting /demo with the console pill instead).
*/
const DEMO_SMS = process.env.NEXT_PUBLIC_DEMO_SMS !== "off";

function SimulatedSms({ cardId }: { cardId: string }) {
  const [code, setCode] = useState<string | null>(null);
  const [open, setOpen] = useState(true);
  useEffect(() => {
    let alive = true;
    // The code exists as soon as the verify card does; retry briefly in case the card arrived first.
    const load = (left: number) =>
      demoApi
        .otp(cardId)
        .then((r) => alive && setCode(r.code))
        .catch(() => {
          if (alive && left > 0) window.setTimeout(() => load(left - 1), 1000);
        });
    load(3);
    return () => {
      alive = false;
    };
  }, [cardId]);
  if (!code || !open) return null;
  return (
    <div
      role="status"
      className="card-in absolute inset-x-2 top-2 z-20 rounded-2xl border border-line bg-surface/95 px-3.5 py-2.5 shadow-[0_12px_30px_-12px_rgba(10,47,45,0.45)] backdrop-blur"
    >
      <div className="flex items-center gap-2 text-[0.72rem] text-muted">
        <span className="flex h-5 w-5 items-center justify-center rounded-md bg-ok-600 text-[0.65rem] font-bold text-white">訊</span>
        <span className="font-medium text-ink">簡訊</span>
        <span className="rounded bg-hold-100 px-1.5 text-[0.65rem] text-hold-700">模擬</span>
        <span>現在</span>
        <button type="button" aria-label="關閉模擬簡訊" onClick={() => setOpen(false)} className="ml-auto px-1 text-faint hover:text-ink">
          ✕
        </button>
      </div>
      <p className="mt-1 text-[0.9rem] leading-snug">
        【示範銀行】您的驗證碼為 <span className="amount text-[1.1rem] font-semibold tracking-[0.15em]">{code}</span>，5 分鐘內有效。請勿告訴任何人，包括自稱銀行行員者。
      </p>
      <p className="mt-0.5 text-[0.68rem] text-faint">demo 模擬簡訊，非真實傳送</p>
    </div>
  );
}
