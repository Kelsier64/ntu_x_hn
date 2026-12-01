// Client for the backend through the Next.js /api rewrite (docs/CONTRACTS.md sections 2-4).
import type { Answer, Card, ConversationMessage } from "./contracts";

export type Role = "customer" | "teller" | "contact" | "demo";

const DEFAULT_CUSTOMER = "demo-elder";

export function tokenFor(role: Role, id?: string): string {
  if (role === "customer") return `cust-${id ?? currentCustomer()}`;
  if (role === "contact") return `contact-${id ?? currentCustomer()}`;
  if (role === "teller") return `teller-${id ?? "1"}`;
  return "demo";
}

export function currentCustomer(): string {
  try {
    return localStorage.getItem("demo.customer") ?? DEFAULT_CUSTOMER;
  } catch {
    return DEFAULT_CUSTOMER;
  }
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public body: unknown,
  ) {
    super(`API ${status}`);
  }
}

export async function api<T>(path: string, init: RequestInit & { token?: string } = {}): Promise<T> {
  const { token = tokenFor("customer"), headers, ...rest } = init;
  const res = await fetch(`/api${path}`, {
    ...rest,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}`, ...headers },
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) throw new ApiError(res.status, body);
  return body as T;
}

export interface StreamEvent {
  type: string;
  data: Record<string, unknown>;
}

/** Reads a server-sent event stream from a fetch response (works with Authorization headers, unlike EventSource). */
export async function readEvents(res: Response, onEvent: (e: StreamEvent) => void): Promise<void> {
  if (!res.body) return;
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let cut: number;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      let type = "message";
      const data: string[] = [];
      for (const line of chunk.split(/\r?\n/)) {
        if (line.startsWith("event:")) type = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
      }
      if (data.length) {
        try {
          onEvent({ type, data: JSON.parse(data.join("\n")) });
        } catch {
          /* ignore malformed frames */
        }
      }
    }
  }
}

export async function sendChat(text: string, cardId: string | null, onEvent: (e: StreamEvent) => void): Promise<void> {
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${tokenFor("customer")}` },
    body: JSON.stringify(cardId ? { text, card_id: cardId } : { text }),
  });
  if (!res.ok) {
    onEvent({ type: "error", data: { code: `http_${res.status}`, message: await res.text() } });
    return;
  }
  await readEvents(res, onEvent);
}

/** Long-lived subscription for card updates, cases and notifications. Returns an abort function. */
export function subscribe(channel: "customer" | "teller" | "contact", token: string, onEvent: (e: StreamEvent) => void) {
  const ctrl = new AbortController();
  (async () => {
    while (!ctrl.signal.aborted) {
      try {
        const res = await fetch(`/api/events?channel=${channel}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: ctrl.signal,
        });
        if (res.ok) await readEvents(res, onEvent);
      } catch {
        /* reconnect below */
      }
      await new Promise((r) => setTimeout(r, 2000));
    }
  })();
  return () => ctrl.abort();
}

export interface ConfirmResult {
  status: "needs_verification" | "executed" | "held" | "rejected";
  card: Card;
  next_card?: Card | null;
  transaction_id?: string | null;
}

export const confirmCard = (card: Card) =>
  api<ConfirmResult>(`/actions/${card.id}/confirm`, {
    method: "POST",
    body: JSON.stringify({ proposal_version: card.proposal_version, idempotency_key: crypto.randomUUID() }),
  });

export const cancelCard = (card: Card) => api<{ card: Card }>(`/actions/${card.id}/cancel`, { method: "POST" });

export const verifyCard = (card: Card, code: string) =>
  api<ConfirmResult>(`/verify/${card.id}`, { method: "POST", body: JSON.stringify({ code }) });

export const answerCard = (card: Card, answers: Answer[]) =>
  api<{ card: Card; next_cards: Card[] }>(`/cards/${card.id}/answer`, { method: "POST", body: JSON.stringify({ answers }) });

export interface Summary {
  customer: { id: string; name: string } & Record<string, unknown>;
  accounts: { id: string; balance: number; daily_limit?: number; label?: string }[];
  recent_transactions: unknown[];
}

export const getSummary = () => api<Summary>("/me/summary");
export const getHistory = () => api<{ messages: ConversationMessage[]; cards: Card[] }>("/chat/history");
