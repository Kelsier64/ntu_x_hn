"use client";

import type { ReactNode } from "react";

import { IconImage, IconMic, IconSend, IconShield } from "@/components/icons";

/* Customer app chrome (DESIGN 12.1 /app): brand bar, balance strip, conversation, composer with shortcuts. */

export const SHORTCUTS = ["查餘額", "轉帳", "繳費", "這是詐騙嗎？", "我好像被騙了"];

export function PhoneFrame({ children }: { children: ReactNode }) {
  return (
    <div className="mx-auto w-full max-w-[400px] overflow-hidden rounded-[2.2rem] border-[6px] border-ink bg-paper shadow-[0_30px_60px_-30px_rgba(10,47,45,0.5)]">
      <div className="flex h-[780px] flex-col">{children}</div>
    </div>
  );
}

export function AppHeader({
  name,
  balance,
  account = "活期 ****8812",
  elder,
  onElder,
}: {
  name: string;
  balance: string;
  account?: string;
  elder?: boolean;
  onElder?: (on: boolean) => void;
}) {
  return (
    <header className="bg-brand-700 px-5 pb-4 pt-5 text-white">
      <div className="flex items-center gap-2">
        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-white/15 text-[0.8rem] font-bold text-gold">示</span>
        <span className="whitespace-nowrap text-[0.95rem] font-semibold tracking-wide">示範銀行</span>
        <span className="ml-auto inline-flex items-center gap-1 whitespace-nowrap rounded-full bg-white/10 px-2 py-0.5 text-[0.7rem] text-brand-100">
          <IconShield size={13} />
          防詐守門中
        </span>
        {onElder ? (
          <button
            type="button"
            aria-pressed={!!elder}
            onClick={() => onElder(!elder)}
            className={`shrink-0 whitespace-nowrap rounded-full px-2 py-0.5 text-[0.7rem] ${elder ? "bg-gold text-ink" : "bg-white/10 text-brand-100 hover:bg-white/20"}`}
          >
            大字
          </button>
        ) : null}
      </div>
      <p className="mt-4 text-[0.8rem] text-brand-100">{name}，午安</p>
      <p className="amount mt-0.5 text-[1.6rem] font-semibold">{balance}</p>
      <p className="text-[0.72rem] text-brand-100/80">{account} 可用餘額</p>
    </header>
  );
}

export function Bubble({ role, children }: { role: "customer" | "agent" | "external"; children: ReactNode }) {
  if (role === "customer") {
    return (
      <div className="flex justify-end">
        <p className="max-w-[80%] whitespace-pre-line rounded-2xl rounded-br-md bg-brand-600 px-3.5 py-2 text-[0.95rem] leading-relaxed text-white">{children}</p>
      </div>
    );
  }
  return (
    <div className="flex gap-2">
      <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand-50 text-[0.7rem] font-semibold text-brand-700">
        AI
      </span>
      <p className="max-w-[82%] whitespace-pre-line rounded-2xl rounded-tl-md bg-surface px-3.5 py-2 text-[0.95rem] leading-relaxed shadow-[0_1px_0_rgba(29,27,24,0.05)]">
        {children}
      </p>
    </div>
  );
}

export function Composer({ onSend, onShortcut }: { onSend?: (text: string) => void; onShortcut?: (s: string) => void }) {
  return (
    <div className="border-t border-line bg-surface px-3 pb-4 pt-2">
      <div className="-mx-1 flex gap-1.5 overflow-x-auto px-1 pb-2 [scrollbar-width:none]">
        {SHORTCUTS.map((s) => (
          <button
            key={s}
            type="button"
            onClick={() => onShortcut?.(s)}
            className={`shrink-0 rounded-full border px-3 py-1 text-[0.8rem] ${
              s === "我好像被騙了" ? "border-hold-400/60 bg-hold-50 text-hold-700" : "border-line bg-paper text-muted hover:text-ink"
            }`}
          >
            {s}
          </button>
        ))}
      </div>
      <form
        className="flex items-center gap-1 rounded-2xl border border-line bg-paper px-2"
        onSubmit={(e) => {
          e.preventDefault();
          const input = e.currentTarget.elements.namedItem("msg") as HTMLInputElement;
          if (input.value.trim()) {
            onSend?.(input.value.trim());
            input.value = "";
          }
        }}
      >
        <button type="button" aria-label="上傳截圖" className="p-2 text-muted hover:text-brand-600">
          <IconImage size={20} />
        </button>
        <input name="msg" placeholder="想做什麼？直接跟我說" className="min-h-11 flex-1 bg-transparent text-[0.95rem] outline-none placeholder:text-faint" />
        <button type="button" aria-label="語音輸入" className="p-2 text-muted hover:text-brand-600">
          <IconMic size={20} />
        </button>
        <button type="submit" aria-label="送出" className="rounded-xl bg-brand-600 p-2 text-white hover:bg-brand-700">
          <IconSend size={18} />
        </button>
      </form>
    </div>
  );
}
