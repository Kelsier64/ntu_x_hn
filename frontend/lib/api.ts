// Client for the backend through the Next.js /api rewrite (docs/CONTRACTS.md sections 2-4).
import type { Answer, Card, Case, ContactNotification, ConversationMessage } from "./contracts";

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
    headers: {
      ...(rest.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      Authorization: `Bearer ${token}`,
      ...headers,
    },
  });
  const text = await res.text();
  let body: unknown = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch (err) {
      if (res.ok) throw err;
      body = text;
    }
  }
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

export function uploadImage(file: File) {
  const body = new FormData();
  body.append("file", file);
  return api<{ attachment_id: string }>("/uploads", { method: "POST", body });
}

export async function sendChat(
  text: string, cardId: string | null, onEvent: (e: StreamEvent) => void, attachmentId?: string,
): Promise<void> {
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${tokenFor("customer")}` },
    body: JSON.stringify({ text, card_id: cardId ?? undefined, attachment_id: attachmentId }),
  });
  if (!res.ok) {
    onEvent({ type: "error", data: { code: `http_${res.status}`, message: await res.text() } });
    return;
  }
  await readEvents(res, onEvent);
}

/** Long-lived subscription for card updates, cases and notifications. Returns an abort function. */
export function subscribe(
  channel: "customer" | "teller" | "contact",
  token: string,
  onEvent: (e: StreamEvent) => void,
  onConnect?: () => void,
) {
  const ctrl = new AbortController();
  (async () => {
    let wait = 2000;
    while (!ctrl.signal.aborted) {
      try {
        const res = await fetch(`/api/events?channel=${channel}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: ctrl.signal,
        });
        if (res.ok) {
          if (ctrl.signal.aborted) break;
          wait = 2000;
          onConnect?.();
          await readEvents(res, (event) => {
            if (!ctrl.signal.aborted) onEvent(event);
          });
        } else {
          wait = Math.min(wait * 2, 60_000);
        }
      } catch {
        wait = Math.min(wait * 2, 60_000);
      }
      if (ctrl.signal.aborted) break;
      await new Promise((r) => setTimeout(r, wait));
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

export const answerCard = (card: Pick<Card, "id">, answers: Answer[]) =>
  api<{ card: Card; next_cards: Card[] }>(`/cards/${card.id}/answer`, { method: "POST", body: JSON.stringify({ answers }) });

export interface Summary {
  customer: { id: string; name: string } & Record<string, unknown>;
  accounts: { id: string; balance: number; daily_limit?: number; label?: string; account_no?: string; is_primary?: number | boolean }[];
  recent_transactions: unknown[];
}

export const getSummary = () => api<Summary>("/me/summary");
export const getHistory = () => api<{ messages: ConversationMessage[]; cards: Card[] }>("/chat/history");

/* ------------------------------------------------------------------ teller, contact, demo (CONTRACTS section 3) */

export interface DemoCustomer {
  id: string;
  name: string;
  scenario?: string;
}
export interface DemoState {
  now: string;
  cooldown_seconds: number;
  customers: DemoCustomer[];
}

/** True when the endpoint is missing or the backend is down, so a screen may fall back to mock data. */
export function unavailable(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.status >= 500);
}

const teller = { token: tokenFor("teller") };
const post = (body?: unknown) => ({ method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const tellerApi = {
  cases: (status?: Case["status"]) => api<Case[]>(`/teller/cases${status ? `?status=${status}` : ""}`, teller),
  get: (id: string) => api<Case>(`/teller/cases/${id}`, teller),
  release: (id: string, proposal_version: string, reason: string, verified_reasons: string[]) =>
    api<Case>(`/teller/cases/${id}/release`, { ...teller, ...post({ proposal_version, reason, verified_reasons }) }),
  keep: (id: string, note: string) => api<Case>(`/teller/cases/${id}/keep`, { ...teller, ...post({ note }) }),
  report: (id: string, note: string) => api<Case>(`/teller/cases/${id}/report`, { ...teller, ...post({ note }) }),
  feedback: (id: string, feedback: "correct" | "false_positive") =>
    api<Case>(`/teller/cases/${id}/feedback`, { ...teller, ...post({ feedback }) }),
};

export const contactApi = {
  notifications: (customerId?: string) =>
    api<ContactNotification[]>("/contact/notifications", { token: tokenFor("contact", customerId) }),
  flag: (id: string, customerId?: string) =>
    api<{ ok: boolean }>(`/contact/notifications/${id}/flag`, { token: tokenFor("contact", customerId), ...post() }),
};

const demo = { token: tokenFor("demo") };

export const demoApi = {
  state: () => api<DemoState>("/demo/state", demo),
  reset: (scenario: "baseline" | "scam" | "car") =>
    api<{ ok: boolean; customers: DemoCustomer[] }>("/demo/reset", { ...demo, ...post({ scenario }) }),
  clock: (advance_minutes: number) => api<{ now: string }>("/demo/clock", { ...demo, ...post({ advance_minutes }) }),
  config: (cooldown_seconds: number) =>
    api<{ ok: boolean }>("/demo/config", { ...demo, method: "PUT", body: JSON.stringify({ cooldown_seconds }) }),
  /** The simulated OTP of a verify card, for the presenter (demo token only). */
  otp: (cardId: string) => api<{ code: string; expires_at: string }>(`/demo/otp/${cardId}`, demo),
};

export function setCurrentCustomer(id: string) {
  try {
    localStorage.setItem("demo.customer", id);
  } catch {
    /* private window: the default customer is used */
  }
}

/** Taipei wall-clock time for timestamps from the simulated clock. */
export function hhmm(iso: string, withDate = false): string {
  const d = new Date(iso);
  return d.toLocaleString("zh-TW", {
    timeZone: "Asia/Taipei",
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    ...(withDate ? { month: "numeric", day: "numeric" } : {}),
  });
}
