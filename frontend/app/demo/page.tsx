"use client";

import { useCallback, useEffect, useState, type ReactNode } from "react";

import { IconClock, IconExternal, IconKey, IconRefresh } from "@/components/icons";
import {
  currentCustomer,
  demoApi,
  getHistory,
  hhmm,
  setCurrentCustomer,
  unavailable,
  type DemoState,
} from "@/lib/api";
import { simNow, syncClock } from "@/lib/clock";
import { isActionable } from "@/lib/contracts";
import { sampleDemoState } from "@/lib/mock";

/*
  Demo console (DESIGN 12.1 /demo): customer app on the left, teller console on the right, presenter controls on top.
  The two panes are the real /app and /teller pages in iframes, so what the audience sees is what a user would see.
  The trusted-contact page opens in its own phone-sized window (12.1: second browser window on the same laptop).
*/

const SCENARIOS = [
  { id: "baseline", label: "基本" },
  { id: "scam", label: "詐騙" },
  { id: "car", label: "買車" },
] as const;

const CLOCK = [
  { minutes: 1, label: "+1 分" },
  { minutes: 30, label: "+30 分" },
  { minutes: 1440, label: "+1 天" },
];

export default function DemoPage() {
  const [state, setState] = useState<DemoState | null>(null);
  const [mock, setMock] = useState(false);
  const [customer, setCustomer] = useState<string>("");
  const [cooldown, setCooldown] = useState("60");
  const [otp, setOtp] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);

  const say = (t: string) => {
    setToast(t);
    window.setTimeout(() => setToast((cur) => (cur === t ? null : cur)), 4000);
  };

  const loadState = useCallback(async () => {
    try {
      const s = await demoApi.state();
      setState(s);
      setMock(false);
      setCooldown(String(s.cooldown_seconds));
      return s;
    } catch (err) {
      if (unavailable(err)) {
        setMock(true);
        setState(sampleDemoState);
      }
      return null;
    }
  }, []);

  useEffect(() => {
    setCustomer(currentCustomer());
    loadState();
  }, [loadState]);

  // The simulated clock keeps running between presenter actions; show it ticking.
  const [clockText, setClockText] = useState<string | null>(null);
  useEffect(() => {
    if (!state) return;
    syncClock(state.now);
    const show = () => setClockText(hhmm(new Date(simNow()).toISOString(), true));
    show();
    const t = window.setInterval(show, 5000);
    return () => window.clearInterval(t);
  }, [state]);

  // Presenter aid: the OTP of the customer's live verify card, if any (polls the same data the customer pane shows).
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const h = await getHistory();
        const live = [...h.cards].reverse().find((c) => c.kind === "verify" && isActionable(c));
        const code = live ? (await demoApi.otp(live.id)).code : null;
        if (alive) setOtp(code);
      } catch {
        if (alive) setOtp(null);
      }
    };
    tick();
    const t = window.setInterval(tick, 3000);
    return () => {
      alive = false;
      window.clearInterval(t);
    };
  }, [customer, reload]);

  const act = async (label: string, fn: () => Promise<unknown>, after?: () => void) => {
    if (mock) {
      say(`後端還沒有 /demo 端點，無法${label}（目前是示範資料）`);
      return;
    }
    setBusy(true);
    try {
      await fn();
      after?.();
      say(`已${label}`);
    } catch (err) {
      say(`${label}失敗：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const switchCustomer = (id: string) => {
    setCurrentCustomer(id);
    setCustomer(id);
    setReload((n) => n + 1);
  };

  const reset = (scenario: (typeof SCENARIOS)[number]["id"]) =>
    act(`重設為「${SCENARIOS.find((s) => s.id === scenario)?.label}」`, async () => {
      const r = await demoApi.reset(scenario);
      const pick = r.customers.find((c) => c.scenario === scenario) ?? r.customers.find((c) => c.id === customer) ?? r.customers[0];
      if (pick) {
        setCurrentCustomer(pick.id);
        setCustomer(pick.id);
      }
      await loadState();
      setReload((n) => n + 1);
    });

  const advance = (minutes: number, label: string) =>
    act(`時間加速 ${label}`, async () => {
      const r = await demoApi.clock(minutes);
      setState((s) => (s ? { ...s, now: r.now } : s));
    });

  const applyCooldown = () => {
    const n = Number(cooldown);
    if (!Number.isFinite(n) || n < 0) return say("冷靜期秒數要是 0 以上的數字");
    return act(`把冷靜期設為 ${n} 秒`, () => demoApi.config(n), () => setState((s) => (s ? { ...s, cooldown_seconds: n } : s)));
  };

  const openContact = () =>
    window.open("/contact", "demo-contact", "popup=yes,width=420,height=860,left=40,top=40");

  const customers = state?.customers ?? [];

  return (
    <div className="flex h-dvh flex-col bg-ink">
      <header className="shrink-0 border-b border-black/30 bg-brand-900 px-4 py-2.5 text-white">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <div className="flex items-center gap-2">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-white/15 text-[0.8rem] font-bold text-gold">示</span>
            <span className="font-semibold tracking-wide">demo 控制台</span>
            {mock ? <span className="rounded-full bg-white/10 px-2 py-0.5 text-[0.68rem] text-brand-100">示範資料</span> : null}
            <a
              href="/governance"
              target="_blank"
              rel="noreferrer"
              title="評估與治理（新分頁）"
              className="inline-flex items-center gap-0.5 rounded-md px-1.5 py-0.5 text-[0.75rem] text-brand-100 underline-offset-2 hover:bg-white/10 hover:text-white hover:underline"
            >
              評估
              <IconExternal size={12} />
            </a>
          </div>

          <Group label="客戶">
            <select
              value={customer}
              onChange={(e) => switchCustomer(e.target.value)}
              className="h-8 rounded-lg border border-white/15 bg-white/10 px-2 text-[0.85rem] text-white outline-none [&>option]:text-ink"
            >
              {customers.some((c) => c.id === customer) ? null : <option value={customer}>{customer || "—"}</option>}
              {customers.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </Group>

          <Group label="重設">
            {SCENARIOS.map((s) => (
              <Pill key={s.id} disabled={busy} onClick={() => reset(s.id)}>
                {s.id === "baseline" ? <IconRefresh size={14} /> : null}
                {s.label}
              </Pill>
            ))}
          </Group>

          <Group label={<span className="inline-flex items-center gap-1"><IconClock size={14} />模擬時間</span>}>
            <span className="amount min-w-[5.5rem] text-[0.9rem] font-semibold">{clockText ?? "—"}</span>
            {CLOCK.map((c) => (
              <Pill key={c.minutes} disabled={busy} onClick={() => advance(c.minutes, c.label)}>
                {c.label}
              </Pill>
            ))}
          </Group>

          <Group label="冷靜期">
            <input
              value={cooldown}
              onChange={(e) => setCooldown(e.target.value.replace(/[^\d]/g, ""))}
              onKeyDown={(e) => e.key === "Enter" && applyCooldown()}
              inputMode="numeric"
              aria-label="冷靜期秒數"
              className="amount h-8 w-14 rounded-lg border border-white/15 bg-white/10 px-2 text-right text-[0.85rem] outline-none"
            />
            <span className="text-[0.8rem] text-brand-100">秒</span>
            <Pill disabled={busy} onClick={applyCooldown}>
              套用
            </Pill>
          </Group>

          <Group label={<span className="inline-flex items-center gap-1"><IconKey size={14} />模擬簡訊驗證碼</span>}>
            <span
              className={`amount rounded-lg px-3 py-0.5 text-[1.35rem] font-bold tracking-[0.2em] ${otp ? "bg-gold text-ink ring-2 ring-gold/40" : "bg-white/10 text-[1rem] text-brand-100"}`}
              title="客戶目前那張驗證卡的模擬 OTP（GET /demo/otp/{card_id}）"
            >
              {otp ?? "——"}
            </span>
          </Group>

          <Pill onClick={openContact} className="ml-auto">
            <IconExternal size={14} />
            開啟聯絡人頁
          </Pill>
        </div>
      </header>

      {toast ? (
        <div role="status" className="pointer-events-none fixed left-1/2 top-16 z-10 -translate-x-1/2 rounded-full bg-ink/90 px-4 py-2 text-[0.85rem] text-white shadow-lg">
          {toast}
        </div>
      ) : null}

      <div className="grid min-h-0 flex-1 grid-cols-[minmax(360px,420px)_1fr] gap-px bg-black/40">
        <Pane title="客戶 /app" note={customers.find((c) => c.id === customer)?.name ?? customer}>
          <iframe key={`app-${reload}`} src="/app" title="客戶端" className="h-full w-full border-0 bg-paper" />
        </Pane>
        <Pane title="行員 /teller" note="紅色只出現在行員端">
          <iframe key={`teller-${reload}`} src="/teller" title="行員端" className="h-full w-full border-0 bg-paper" />
        </Pane>
      </div>
    </div>
  );
}

function Group({ label, children }: { label: ReactNode; children: ReactNode }) {
  return (
    <div className="flex items-center gap-1.5">
      <span className="text-[0.72rem] text-brand-100/80">{label}</span>
      {children}
    </div>
  );
}

function Pill({ children, className = "", ...rest }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      {...rest}
      className={`inline-flex h-8 items-center gap-1 rounded-lg border border-white/15 bg-white/10 px-2.5 text-[0.82rem] text-white hover:bg-white/20 disabled:opacity-50 ${className}`}
    >
      {children}
    </button>
  );
}

function Pane({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <section className="flex min-h-0 flex-col bg-paper">
      <p className="flex shrink-0 items-center gap-2 bg-[#14201f] px-3 py-1 text-[0.72rem] text-brand-100">
        <span className="font-semibold text-white">{title}</span>
        {note ? <span className="truncate">{note}</span> : null}
      </p>
      <div className="min-h-0 flex-1">{children}</div>
    </section>
  );
}
