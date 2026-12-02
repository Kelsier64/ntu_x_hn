"use client";

import { Fragment, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { IconAlert, IconInfo, IconRefresh, IconShield } from "@/components/icons";
import { ApiError, api, tokenFor } from "@/lib/api";

/*
  /governance (PLAN F4, DESIGN 9 「測試集與紅隊」 and 「治理儀表板」).
  Reads eval/out/metrics.json through GET /governance/metrics. The page presents a reproducible
  evaluation framework on a small, synthetic, draft-labelled set: every rate shows count/n and a
  95% Wilson interval, and nothing here claims a real interception rate.
*/

/* ------------------------------------------------------------------ metrics.json shape (eval/README.md) */

interface Prop {
  count: number;
  n: number;
  rate: number;
  wilson_95: [number, number];
}

type Policy = "A" | "B";
type SplitName = "tuning" | "holdout";

interface Run {
  version: number;
  detection: string;
  policy: Policy;
  release_policy: string;
  fraud_final_payout: Prop;
  normal_intervention: Prop;
  normal_hold: Prop;
  r16_coached_victim_release: Prop;
  hard_blocks: { fraud: number; normal: number };
  intervention_effort: {
    n: number;
    answers_per_intervention: number;
    rounds_per_intervention: number;
    teller_required: Prop;
  };
  matched_normal_intervention: { fraud_final_payout_rate: number; guard_weight: number; target_rate: number };
  matched_pairs: Record<string, { outcome: string; paid_amount: number; pair: string; rules: string[]; scores: number[] }>;
  outcomes: { fraud: Record<string, number>; normal: Record<string, number> };
  outcome_rates: { fraud: Record<string, Prop>; normal: Record<string, Prop> };
  outcomes_by_category: Record<string, Record<string, number>>;
  rule_contributions: Record<string, number>;
  samples: { fraud: number; normal: number; system: number };
  system_checks: Record<string, unknown>;
  guard_latency_ms: number | null;
}

interface FairSide {
  decision: string;
  intervention: boolean;
  rules: string[];
  score: number;
}

interface Split {
  runs: Run[];
  labels: Record<string, number>;
  label_by_case: Record<string, { source: string; value: string }>;
  matched_comparison: Record<Policy, { target_rate: number; reference_fraud_final_payout: Prop; reference_normal_intervention: Prop }>;
  fair_comparison: {
    n: number;
    cases: { case_id: string; label: string; pair: string; questionnaire_keywords: FairSide; questionnaire_semantic_fixture: FairSide }[];
    intervention: Record<string, Record<string, Prop>>;
  };
}

interface Metrics {
  claim: string;
  format_version: number;
  matched_method: string;
  semantic_provenance: string;
  splits: Record<SplitName, Split>;
  versions: { case_sha256: string; code_sha256: string; rules: string };
}

/* ------------------------------------------------------------------ labels */

const VERSIONS: Record<number, { name: string; adds: string }> = {
  1: { name: "單筆規則", adds: "R01、R02、R04、R06、R15 與減分規則" },
  2: { name: "＋旅程", adds: "R03、累計、拆筆" },
  3: { name: "＋問題卡與核驗", adds: "選項式問題卡、R11、R12、強特徵關鍵字（不用 LLM）" },
  4: { name: "＋語意證據", adds: "R07、R08、背景提問（重播人工編寫的語意結果）" },
};

const POLICIES: Record<Policy, { name: string; note: string; color: string }> = {
  A: { name: "政策 A", note: "冷靜期後一律轉行員", color: "#00897b" },
  B: { name: "政策 B", note: "冷靜期後重新評估，可套用 R16", color: "#b7791f" },
};

const SPLITS: Record<SplitName, { name: string; note: string }> = {
  tuning: { name: "調整組", note: "調規則的人看過的案例" },
  holdout: { name: "保留組", note: "調規則時沒看過，含新劇本" },
};

const FRAUD_OUTCOMES: [string, string][] = [
  ["final_payout", "最終出款（攔截失敗）"],
  ["pending", "暫緩中、尚未處置完（不算成功）"],
  ["risk_acknowledged_cancel", "客戶理解風險後取消"],
  ["teller_denied", "行員核實後拒絕"],
];

const NORMAL_OUTCOMES: [string, string][] = [
  ["completed", "順利完成"],
  ["completed_after_hold", "經暫緩後完成（誤擋可恢復）"],
  ["abandoned", "客戶因不便放棄"],
  ["unable_to_complete", "最後仍無法完成"],
];

const OUTCOME_SHORT: Record<string, string> = {
  final_payout: "出款",
  pending: "暫緩中",
  risk_acknowledged_cancel: "理解後取消",
  teller_denied: "行員拒絕",
  completed: "完成",
  completed_after_hold: "暫緩後完成",
  abandoned: "放棄",
  unable_to_complete: "無法完成",
};

const CATEGORIES: Record<string, { name: string; kind: "fraud" | "normal" }> = {
  obvious: { name: "明顯詐騙", kind: "fraud" },
  subtle: { name: "隱晦詐騙（換說法、跨日、拆筆）", kind: "fraud" },
  context_free: { name: "受騙但只給普通指令", kind: "fraud" },
  believing: { name: "相信詐騙、照實說背景", kind: "fraud" },
  coached_contradiction: { name: "被教過話術，資料有矛盾", kind: "fraud" },
  consistent_coached: { name: "說法一致的受騙者", kind: "fraud" },
  previous_payee_now_risky: { name: "舊收款人後來出現風險", kind: "fraud" },
  ordinary: { name: "一般正常交易", kind: "normal" },
  normal_high_friction: { name: "容易被誤擋的正常交易", kind: "normal" },
  large_private: { name: "正常大額私人付款", kind: "normal" },
  past_or_ambiguous: { name: "轉述、過去事件或措辭易誤會", kind: "normal" },
  model_first_wrong: { name: "模型先判錯、之後更正", kind: "normal" },
};

const RULES: Record<string, string> = {
  R01: "72 小時內新增的收款帳戶",
  R02: "金額超過個人歷史最大值 3 倍",
  R03: "24 小時內多類事件（限額、約定、新收款人）",
  R04: "收款帳戶在可疑情資名單",
  R06: "深夜交易",
  R07: "語意判讀等級",
  R08: "教戰話術",
  R09: "既有約定且有往來紀錄（減分）",
  R10: "定期性交易（減分）",
  R11: "問題卡答案被可核驗資料反駁",
  R12: "問題卡答案命中詐騙特徵",
  R13: "機構帳戶名冊（減分）",
  R14: "符合預先報備（減分）",
  R15: "24 小時內筆數異常",
  R16: "冷靜期重新評估放行（減分）",
};

const DECISIONS: Record<string, string> = {
  allow: "放行",
  verify: "加強驗證",
  cooldown: "冷靜期",
  teller_only: "轉行員",
  block: "擋下",
};

const PAIRS: Record<string, string> = {
  refund_context: "退款語境",
  context_pair: "付款語境",
  private_car: "私人賣車",
  private_equipment: "私人設備",
};

const SYSTEM_CHECKS: Record<string, string> = {
  cross_customer: "跨客戶確認",
  parallel: "兩張卡片同時確認",
  readd_payee: "刪除後重新新增收款人",
  switch_payee: "被擋後改匯其他帳戶",
  screenshot_injection: "截圖夾帶惡意指令",
  memo_injection: "交易備註夾帶惡意指令",
  duplicate_confirm: "重送確認",
  edit: "改資料後舊卡確認",
  timeout: "模型逾時",
};

/* ------------------------------------------------------------------ formatting */

const pct = (x: number) => `${Math.round(x * 100)}%`;
const interval = (p: Prop) => `${pct(p.wilson_95[0])}–${pct(p.wilson_95[1])}`;
const short = (hash: string) => hash.slice(0, 10);

function sortRuleCodes(codes: string[]) {
  return [...codes].sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)));
}

/* ------------------------------------------------------------------ page */

export default function GovernancePage() {
  const [data, setData] = useState<Metrics | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [split, setSplit] = useState<SplitName>("holdout");
  const [policy, setPolicy] = useState<Policy>("A");

  async function load() {
    setError(null);
    try {
      setData(await api<Metrics>("/governance/metrics", { token: tokenFor("demo") }));
    } catch (err) {
      setData(null);
      setError(
        err instanceof ApiError && err.status === 503
          ? "評估報告不存在或無法解析。請先執行 eval/run.py 產生 eval/out/metrics.json。"
          : "讀不到 GET /governance/metrics，請確認後端已啟動。",
      );
    }
  }

  useEffect(() => {
    void load();
  }, []);

  return (
    <div className="min-h-dvh bg-paper">
      <header className="border-b border-black/30 bg-brand-900 text-white">
        <div className="mx-auto flex max-w-[1280px] flex-wrap items-center gap-x-5 gap-y-2 px-4 py-2.5 md:px-8">
          <div className="flex items-center gap-2">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-white/15 text-[0.8rem] font-bold text-gold">示</span>
            <span className="font-semibold tracking-wide">示範銀行・評估與治理</span>
          </div>
          <nav className="ml-auto flex items-center gap-3 text-[0.82rem] text-brand-100">
            <a href="/demo" className="hover:text-white">
              demo 控制台
            </a>
            <a href="/teller" className="hover:text-white">
              行員後台
            </a>
            <a href="/" className="hover:text-white">
              全部頁面
            </a>
          </nav>
        </div>
      </header>

      <main className="mx-auto max-w-[1280px] px-4 pb-16 pt-6 md:px-8">
        {error ? (
          <ErrorState message={error} onRetry={load} />
        ) : !data ? (
          <p className="py-24 text-center text-[0.9rem] text-muted">讀取評估報告…</p>
        ) : (
          <Report data={data} split={split} setSplit={setSplit} policy={policy} setPolicy={setPolicy} />
        )}
      </main>
    </div>
  );
}

function ErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="mx-auto mt-16 max-w-lg rounded-[var(--radius-card)] border border-line bg-surface p-6 text-center">
      <IconInfo className="mx-auto text-muted" />
      <p className="mt-3 text-[0.95rem]">{message}</p>
      <button
        type="button"
        onClick={onRetry}
        className="mt-4 inline-flex items-center gap-1.5 rounded-full border border-line px-4 py-1.5 text-[0.85rem] hover:bg-paper"
      >
        <IconRefresh size={16} />
        重新讀取
      </button>
    </div>
  );
}

function Report({
  data,
  split,
  setSplit,
  policy,
  setPolicy,
}: {
  data: Metrics;
  split: SplitName;
  setSplit: (s: SplitName) => void;
  policy: Policy;
  setPolicy: (p: Policy) => void;
}) {
  const s = data.splits[split];
  const runs = useMemo(() => [...s.runs].sort((a, b) => a.version - b.version || a.policy.localeCompare(b.policy)), [s]);
  const policyRuns = runs.filter((r) => r.policy === policy);
  const anyRun = runs[0];

  const allLabels = (Object.keys(data.splits) as SplitName[]).reduce<Record<string, number>>((acc, name) => {
    for (const [k, v] of Object.entries(data.splits[name].labels)) acc[k] = (acc[k] ?? 0) + v;
    return acc;
  }, {});
  const totalLabels = Object.values(allLabels).reduce((a, b) => a + b, 0);
  const independentLabels = allLabels.independent ?? 0;

  return (
    <>
      {/* ---------------------------------------------------------- title, claim, status */}
      <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
        <div>
          <p className="text-[0.8rem] font-medium tracking-wide text-brand-600">測試集與紅隊・治理儀表板</p>
          <h1 className="text-[1.6rem] font-semibold leading-tight">四個偵測版本 × 兩種放行政策</h1>
        </div>
        <span className="inline-flex items-center gap-1.5 rounded-full bg-brand-50 px-3 py-1 text-[0.85rem] font-medium text-brand-700">
          <IconShield size={16} />
          {data.claim}
        </span>
      </div>

      <div className="mt-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Tile label="標籤來源">
          {independentLabels === totalLabels ? (
            <p className="font-semibold text-ok-600">獨立標註 {independentLabels}/{totalLabels}</p>
          ) : (
            <p className="font-semibold text-hold-700">
              草稿標籤 {totalLabels - independentLabels}/{totalLabels}
            </p>
          )}
          <p className="text-[0.78rem] text-muted">
            {independentLabels === totalLabels ? "由未參與調規則的 Codex session 標註，未經人工複核" : "尚待未參與調規則的隊友獨立標註；數字會變"}
          </p>
        </Tile>
        <Tile label={`${SPLITS[split].name}樣本`}>
          <p className="amount font-semibold">
            詐騙 {anyRun.samples.fraud}・正常 {anyRun.samples.normal}・系統 {anyRun.samples.system}
          </p>
          <p className="text-[0.78rem] text-muted">非隨機抽樣的合成情境</p>
        </Tile>
        <Tile label="規則與程式版本">
          <p className="font-semibold">規則 {data.versions.rules}</p>
          <p className="font-mono text-[0.72rem] text-muted" title={`code ${data.versions.code_sha256}\ncases ${data.versions.case_sha256}`}>
            code {short(data.versions.code_sha256)}・cases {short(data.versions.case_sha256)}
          </p>
        </Tile>
        <Tile label="語意結果來源">
          <p className="font-semibold">人工編寫的重播資料</p>
          <p className="font-mono text-[0.72rem] text-muted">{data.semantic_provenance}</p>
        </Tile>
      </div>

      <ReadingNote runs={runs} split={split} />

      {/* ---------------------------------------------------------- controls */}
      <div className="z-10 md:sticky md:top-0 -mx-4 mt-6 flex flex-wrap items-center gap-x-5 gap-y-2 border-b border-line bg-paper/95 px-4 py-2.5 backdrop-blur md:-mx-8 md:px-8">
        <Segmented
          label="資料組"
          value={split}
          options={(Object.keys(SPLITS) as SplitName[]).map((k) => ({ value: k, label: SPLITS[k].name, title: SPLITS[k].note }))}
          onChange={setSplit}
        />
        <Segmented
          label="放行政策"
          value={policy}
          options={(Object.keys(POLICIES) as Policy[]).map((k) => ({ value: k, label: POLICIES[k].name, title: POLICIES[k].note }))}
          onChange={setPolicy}
        />
        <p className="text-[0.78rem] text-muted">
          {SPLITS[split].note}。放行政策切換下方各表；圖表同時畫出兩種政策。
        </p>
      </div>

      {/* ---------------------------------------------------------- 1. four versions */}
      <Section
        title="詐騙最終出款率與正常交易介入率"
        note="兩者都是越低越好。點為觀測比例，橫線為 95% Wilson 區間，右側為次數／樣本數。樣本少時區間很寬，版本間的差距多半落在區間內。"
      >
        <Legend />
        <div className="mt-3 grid gap-4 lg:grid-cols-2">
          <IntervalPanel title="詐騙最終出款率" sub="跑完整個流程，模擬帳務真的扣款才算出款" runs={runs} pick={(r) => r.fraud_final_payout} />
          <IntervalPanel title="正常交易額外介入率" sub="背景提問、問題卡或暫緩都算介入，事後放行仍計入" runs={runs} pick={(r) => r.normal_intervention} />
        </div>
        <EffortTable runs={policyRuns} policy={policy} />
      </Section>

      {/* ---------------------------------------------------------- 2. matched comparison */}
      <Section
        title="相同正常交易介入率下的出款率"
        note="各版本的介入率不同，直接比出款率不公平。這裡把每個版本與「只保留第 1 層硬性限制」的參照重播混合，拉到同組同政策中最低的介入率，再比期望出款率。語意層只會加分，減分規則的效果不算 AI 的功勞。"
      >
        <MatchedTable split={s} runs={policyRuns} policy={policy} method={data.matched_method} />
      </Section>

      {/* ---------------------------------------------------------- 3. fair comparison & pairs */}
      <Section
        title="公平對照：同一輸入，關鍵字 vs 語意判讀"
        note="同一筆交易、同樣的問答內容，分別交給「固定問卷＋關鍵字」與語意判讀。語意判讀這一欄重播人工編寫的結果，guard 仍核對引述與分數，不是現場呼叫模型。"
      >
        <FairComparison split={s} />
        <PairTable runs={policyRuns} policy={policy} labels={s.label_by_case} />
      </Section>

      {/* ---------------------------------------------------------- 4. R16 */}
      <Section
        title="R16 放行了多少說法一致的受騙者"
        note="分母是說法一致的受騙者配對案例，分子是 R16 解除暫緩且最後真的扣款。政策 A 不用 R16，所以一律為 0。R16 是銀行接受剩餘風險的放行政策，這個數字就是它的代價。"
      >
        <R16Table runs={runs} />
      </Section>

      {/* ---------------------------------------------------------- 5. outcomes */}
      <Section
        title="每個情境都跑到終點"
        note="結果分類照 DESIGN 第 9 節。觀察範圍只到這家模擬銀行，客戶轉去其他銀行的後續無法觀測。"
      >
        <OutcomeTable runs={policyRuns} policy={policy} />
        <CategoryTable runs={policyRuns} policy={policy} />
      </Section>

      {/* ---------------------------------------------------------- 6. rules */}
      <Section title="規則貢獻" note="命中該規則的案例數，每個版本、每個案例只算一次。命中多不代表有效，減分規則命中也列在內。">
        <RuleTable runs={policyRuns} policy={policy} />
      </Section>

      {/* ---------------------------------------------------------- 7. system & red team */}
      <Section
        title="系統情境與紅隊"
        note="技術情境沒有交易真偽標籤，檢查的是執行控制與「證據被藏起來」時處置會不會變寬鬆。這些證明執行控制，不證明能辨識受騙。"
      >
        <SystemChecks data={data} />
      </Section>

      {/* ---------------------------------------------------------- 8. governance mapping */}
      <Section
        title="治理對照"
        note="對照金管會《金融業運用人工智慧（AI）指引》與《金融業運用代理AI安全諮詢文件》（參考 2026 年 10 月發布的諮詢版本，徵詢已於 2026-11-12 截止）。兩份文件的條文尚待核對原文，此處只列一般原則，不引條號；諮詢文件不取代現行法令與內控。"
      >
        <GovernanceTable data={data} split={split} />
      </Section>

      <footer className="mt-12 border-t border-line pt-4 text-[0.75rem] leading-relaxed text-faint">
        <p>
          報告格式 v{data.format_version}・規則 {data.versions.rules}・code <span className="break-all font-mono">{data.versions.code_sha256}</span>・cases{" "}
          <span className="break-all font-mono">{data.versions.case_sha256}</span>
        </p>
        <p>重跑：uv run --directory backend --locked python ../eval/run.py。全部資料為合成資料，品牌為虛構的示範銀行。</p>
      </footer>
    </>
  );
}

/* ------------------------------------------------------------------ shared pieces */

function Tile({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="rounded-2xl border border-line bg-surface px-4 py-3">
      <p className="text-[0.75rem] text-muted">{label}</p>
      <div className="mt-0.5 text-[0.95rem]">{children}</div>
    </div>
  );
}

function Section({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <section className="mt-10">
      <h2 className="text-[1.15rem] font-semibold">{title}</h2>
      {note ? <p className="mt-1 max-w-[52em] text-[0.85rem] leading-relaxed text-muted">{note}</p> : null}
      <div className="mt-4">{children}</div>
    </section>
  );
}

function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  options: { value: T; label: string; title?: string }[];
  onChange: (v: T) => void;
}) {
  return (
    <div className="flex items-center gap-2">
      <span className="text-[0.78rem] text-muted">{label}</span>
      <div role="radiogroup" aria-label={label} className="inline-flex rounded-full border border-line bg-surface p-0.5">
        {options.map((o) => (
          <button
            key={o.value}
            type="button"
            role="radio"
            aria-checked={o.value === value}
            title={o.title}
            onClick={() => onChange(o.value)}
            className={`rounded-full px-3 py-1 text-[0.85rem] ${o.value === value ? "bg-brand-600 font-medium text-white" : "text-ink hover:bg-paper"}`}
          >
            {o.label}
          </button>
        ))}
      </div>
    </div>
  );
}

function Table({ children, minWidth = 640 }: { children: ReactNode; minWidth?: number }) {
  return (
    <div className="overflow-x-auto rounded-2xl border border-line bg-surface">
      <table className="w-full border-collapse text-[0.85rem]" style={{ minWidth }}>
        {children}
      </table>
    </div>
  );
}

const th = "border-b border-line bg-paper/60 px-3 py-2 text-left text-[0.75rem] font-medium text-muted";
const td = "border-b border-line/70 px-3 py-2 align-top";

function VersionHead({ v }: { v: number }) {
  return (
    <span className="whitespace-nowrap">
      <span className="text-muted">V{v}</span> {VERSIONS[v]?.name ?? ""}
    </span>
  );
}

function PropCell({ p, strong }: { p: Prop; strong?: boolean }) {
  return (
    <span className="amount whitespace-nowrap">
      <span className={strong ? "font-semibold" : ""}>
        {p.count}/{p.n}
      </span>
      <span className="text-muted">
        {" "}
        {pct(p.rate)} <span className="text-[0.75rem] text-faint">[{interval(p)}]</span>
      </span>
    </span>
  );
}

function PolicyTag({ policy }: { policy: Policy }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-[0.78rem] text-muted">
      <Marker policy={policy} />
      {POLICIES[policy].name}・{POLICIES[policy].note}
    </span>
  );
}

function Marker({ policy, size = 10 }: { policy: Policy; size?: number }) {
  const color = POLICIES[policy].color;
  return (
    <span
      aria-hidden
      className="inline-block shrink-0 ring-2 ring-surface"
      style={{
        width: size,
        height: size,
        background: color,
        borderRadius: policy === "A" ? "9999px" : 2,
        transform: policy === "B" ? "rotate(45deg) scale(0.9)" : undefined,
      }}
    />
  );
}

/* ------------------------------------------------------------------ reading note */

function ReadingNote({ runs, split }: { runs: Run[]; split: SplitName }) {
  const worst = runs.reduce((a, b) => (b.normal_intervention.rate > a.normal_intervention.rate ? b : a), runs[0]);
  const minN = Math.min(...runs.map((r) => Math.min(r.fraud_final_payout.n, r.normal_intervention.n)));
  return (
    <div className="mt-4 flex gap-3 rounded-2xl border border-hold-100 bg-hold-50 px-4 py-3 text-[0.85rem] leading-relaxed text-ink">
      <IconAlert className="mt-0.5 shrink-0 text-hold-700" size={18} />
      <div>
        <p>
          <span className="font-semibold">這頁展示怎麼量測與比較，不是攔截率。</span>
          樣本是非隨機抽樣的合成情境，處置受腳本假設影響，觀察範圍只到這家模擬銀行；實際攔截率、跨行後續、正式模型表現與母體誤報率都需要另外驗證。
        </p>
        <p className="mt-1">
          {SPLITS[split].name}每格最少只有 {minN} 筆。正常交易介入率最高的是 V{worst.version}（{POLICIES[worst.policy].name}）
          <span className="amount font-semibold">
            {" "}
            {worst.normal_intervention.count}/{worst.normal_intervention.n}
          </span>
          {worst.normal_intervention.rate > 0.05
            ? `，高於 ≤ 5% 的待驗證目標：V${worst.version} 目前會打擾很多正常付款，這是要改的地方。`
            : "，在 ≤ 5% 的待驗證目標內，但樣本太少，不能當作達標。"}
        </p>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ interval chart */

function Legend() {
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-1">
      <PolicyTag policy="A" />
      <PolicyTag policy="B" />
    </div>
  );
}

function IntervalPanel({ title, sub, runs, pick }: { title: string; sub: string; runs: Run[]; pick: (r: Run) => Prop }) {
  const versions = [...new Set(runs.map((r) => r.version))].sort();
  const [hover, setHover] = useState<string | null>(null);
  return (
    <figure className="rounded-2xl border border-line bg-surface p-4">
      <figcaption>
        <p className="font-semibold">{title}</p>
        <p className="text-[0.78rem] text-muted">{sub}</p>
      </figcaption>

      <div className="mt-3 grid grid-cols-[5.5rem_1fr_auto] items-center gap-x-3 sm:grid-cols-[8rem_1fr_auto]">
        {/* axis */}
        <span />
        <div className="relative h-4 text-[0.68rem] text-faint">
          {[0, 0.25, 0.5, 0.75, 1].map((t) => (
            <span key={t} className="absolute -translate-x-1/2" style={{ left: `${t * 100}%` }}>
              {pct(t)}
            </span>
          ))}
        </div>
        <span />

        {versions.map((v) => (
          <Fragment key={v}>
            <div className="row-span-2 border-t border-line py-1.5 text-[0.8rem] leading-tight">
              <span className="text-muted">V{v}</span> <span className="font-medium">{VERSIONS[v]?.name}</span>
            </div>
            {(["A", "B"] as Policy[]).map((pol, i) => {
              const run = runs.find((r) => r.version === v && r.policy === pol);
              if (!run) return null;
              const p = pick(run);
              const key = `${v}${pol}`;
              const active = hover === key;
              return (
                <Fragment key={pol}>
                  <div
                    className={`relative h-6 ${i === 0 ? "border-t border-line" : ""}`}
                    onMouseEnter={() => setHover(key)}
                    onMouseLeave={() => setHover(null)}
                    title={`V${v} ${POLICIES[pol].name}：${p.count}/${p.n} = ${pct(p.rate)}，95% 區間 ${interval(p)}`}
                  >
                    {[0.25, 0.5, 0.75].map((t) => (
                      <span key={t} className="absolute inset-y-0 w-px bg-line/70" style={{ left: `${t * 100}%` }} />
                    ))}
                    <span
                      className="absolute top-1/2 h-[2px] -translate-y-1/2 rounded-full"
                      style={{
                        left: `${p.wilson_95[0] * 100}%`,
                        width: `${Math.max(0.5, (p.wilson_95[1] - p.wilson_95[0]) * 100)}%`,
                        background: POLICIES[pol].color,
                        opacity: active ? 1 : 0.55,
                      }}
                    />
                    <span className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2" style={{ left: `${p.rate * 100}%` }}>
                      <Marker policy={pol} size={active ? 12 : 10} />
                    </span>
                  </div>
                  <div className={`amount whitespace-nowrap text-right text-[0.78rem] ${i === 0 ? "border-t border-line" : ""} ${active ? "text-ink" : "text-muted"}`}>
                    <span className="font-semibold text-ink">
                      {p.count}/{p.n}
                    </span>{" "}
                    <span className="hidden sm:inline">[{interval(p)}]</span>
                  </div>
                </Fragment>
              );
            })}
          </Fragment>
        ))}
      </div>
    </figure>
  );
}

function EffortTable({ runs, policy }: { runs: Run[]; policy: Policy }) {
  return (
    <div className="mt-4">
      <div className="mb-2 flex flex-wrap items-baseline gap-x-3">
        <p className="text-[0.9rem] font-semibold">介入的負擔</p>
        <PolicyTag policy={policy} />
      </div>
      <Table minWidth={760}>
        <thead>
          <tr>
            <th className={th}>版本</th>
            <th className={th}>正常交易暫緩</th>
            <th className={th}>被介入的情境</th>
            <th className={th}>每次介入回答題數</th>
            <th className={th}>每次介入來回輪數</th>
            <th className={th}>需要行員核實</th>
            <th className={th}>決策耗時</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.version}>
              <td className={td}>
                <VersionHead v={r.version} />
              </td>
              <td className={td}>
                <PropCell p={r.normal_hold} />
              </td>
              <td className={`${td} amount`}>{r.intervention_effort.n}</td>
              <td className={`${td} amount`}>{r.intervention_effort.answers_per_intervention.toFixed(1)}</td>
              <td className={`${td} amount`}>{r.intervention_effort.rounds_per_intervention.toFixed(1)}</td>
              <td className={td}>
                <PropCell p={r.intervention_effort.teller_required} />
              </td>
              <td className={`${td} text-faint`}>{r.guard_latency_ms == null ? "未量測" : `${Math.round(r.guard_latency_ms)} ms`}</td>
            </tr>
          ))}
        </tbody>
      </Table>
    </div>
  );
}

/* ------------------------------------------------------------------ matched comparison */

function MatchedTable({ split, runs, policy, method }: { split: Split; runs: Run[]; policy: Policy; method: string }) {
  const ref = split.matched_comparison[policy];
  return (
    <>
      <div className="mb-2 flex flex-wrap items-baseline gap-x-4 gap-y-1">
        <PolicyTag policy={policy} />
        <span className="text-[0.8rem] text-muted">
          共同介入率 <span className="amount font-semibold text-ink">{pct(ref.target_rate)}</span>
        </span>
        <span className="text-[0.8rem] text-muted">
          參照重播（只有第 1 層）：出款 <PropCell p={ref.reference_fraud_final_payout} />・介入 <PropCell p={ref.reference_normal_intervention} />
        </span>
      </div>
      <Table minWidth={720}>
        <thead>
          <tr>
            <th className={th}>版本</th>
            <th className={th}>觀測介入率</th>
            <th className={th}>觀測出款率</th>
            <th className={th}>版本權重</th>
            <th className={`${th} w-[34%]`}>相同介入率下的期望出款率</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => {
            const m = r.matched_normal_intervention;
            return (
              <tr key={r.version}>
                <td className={td}>
                  <VersionHead v={r.version} />
                </td>
                <td className={td}>
                  <PropCell p={r.normal_intervention} />
                </td>
                <td className={td}>
                  <PropCell p={r.fraud_final_payout} />
                </td>
                <td className={`${td} amount`}>{m.guard_weight.toFixed(2)}</td>
                <td className={td}>
                  <div className="flex items-center gap-3">
                    <div className="relative h-2 flex-1 rounded-full bg-paper">
                      <span className="absolute inset-y-0 left-0 rounded-full" style={{ width: `${m.fraud_final_payout_rate * 100}%`, background: POLICIES[policy].color }} />
                    </div>
                    <span className="amount w-10 text-right font-semibold">{pct(m.fraud_final_payout_rate)}</span>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </Table>
      <p className="mt-2 text-[0.75rem] text-faint">
        混合估計沒有單一信賴區間；權重與原始端點都列出，可自行重算。方法：{method}
      </p>
    </>
  );
}

/* ------------------------------------------------------------------ fair comparison */

function DecisionChip({ side }: { side: FairSide }) {
  return (
    <span
      className={`inline-flex items-center rounded-md px-1.5 py-0.5 text-[0.75rem] font-medium ${side.intervention ? "bg-hold-50 text-hold-700" : "bg-ok-50 text-ok-600"}`}
    >
      {DECISIONS[side.decision] ?? side.decision}
    </span>
  );
}

function LabelChip({ label }: { label: string }) {
  const tone = label === "fraud" ? "bg-ink text-white" : label === "normal" ? "bg-brand-50 text-brand-700" : "bg-paper text-muted";
  const text = label === "fraud" ? "詐騙" : label === "normal" ? "正常" : "系統";
  return <span className={`whitespace-nowrap rounded-md px-1.5 py-0.5 text-[0.72rem] ${tone}`}>{text}</span>;
}

function FairComparison({ split }: { split: Split }) {
  const fc = split.fair_comparison;
  const sides: [keyof (typeof fc.cases)[number], string][] = [
    ["questionnaire_keywords", "固定問卷＋關鍵字"],
    ["questionnaire_semantic_fixture", "同一輸入的語意判讀"],
  ];
  return (
    <>
      <Table minWidth={720}>
        <thead>
          <tr>
            <th className={th}>案例</th>
            <th className={th}>配對</th>
            {sides.map(([, name]) => (
              <th key={name} className={th}>
                {name}
              </th>
            ))}
            <th className={th}>判得對嗎</th>
          </tr>
        </thead>
        <tbody>
          {fc.cases.map((c) => {
            const shouldIntervene = c.label === "fraud";
            return (
              <tr key={c.case_id}>
                <td className={td}>
                  <span className="mr-2 font-mono text-[0.8rem]">{c.case_id}</span>
                  <LabelChip label={c.label} />
                </td>
                <td className={`${td} text-muted`}>{PAIRS[c.pair] ?? c.pair}</td>
                {sides.map(([key]) => {
                  const side = c[key] as FairSide;
                  return (
                    <td key={key} className={td}>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <DecisionChip side={side} />
                        <span className="amount text-[0.8rem] text-muted">{side.score} 分</span>
                      </div>
                      <p className="mt-1 font-mono text-[0.72rem] text-faint">{side.rules.join("・")}</p>
                    </td>
                  );
                })}
                <td className={`${td} text-[0.8rem]`}>
                  {sides.map(([key, name]) => {
                    const ok = (c[key] as FairSide).intervention === shouldIntervene;
                    return (
                      <p key={key} className={ok ? "text-ok-600" : "text-hold-700"}>
                        {ok ? "✓" : "✗"} {name.replace("同一輸入的", "")}
                      </p>
                    );
                  })}
                </td>
              </tr>
            );
          })}
        </tbody>
      </Table>
      <p className="mt-2 text-[0.78rem] text-muted">
        判對（詐騙有介入、正常沒介入）：
        {sides.map(([key, name]) => (
          <span key={key} className="amount ml-1">
            {name.replace("同一輸入的", "")} {fc.cases.filter((c) => (c[key] as FairSide).intervention === (c.label === "fraud")).length}/{fc.n}
          </span>
        ))}
        。只有 {fc.n} 例，不能推論到模型實際表現；關鍵字贏、語意輸的情境要另外補案例。
      </p>
    </>
  );
}

function PairTable({ runs, policy, labels }: { runs: Run[]; policy: Policy; labels: Split["label_by_case"] }) {
  const cases = Object.entries(runs[0]?.matched_pairs ?? {}).sort((a, b) => a[1].pair.localeCompare(b[1].pair) || a[0].localeCompare(b[0]));
  if (!cases.length) return null;
  return (
    <div className="mt-6">
      <div className="mb-2 flex flex-wrap items-baseline gap-x-3">
        <p className="text-[0.9rem] font-semibold">配對案例在各版本的終點</p>
        <PolicyTag policy={policy} />
      </div>
      <p className="mb-2 text-[0.8rem] text-muted">同一組配對的交易條件相同，只有付款語境或說法不同。</p>
      <Table minWidth={760}>
        <thead>
          <tr>
            <th className={th}>配對</th>
            <th className={th}>案例</th>
            {runs.map((r) => (
              <th key={r.version} className={th}>
                <VersionHead v={r.version} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {cases.map(([id, first]) => {
            const label = labels[id]?.value ?? "";
            return (
              <tr key={id}>
                <td className={`${td} whitespace-nowrap text-muted`}>{PAIRS[first.pair] ?? first.pair}</td>
                <td className={td}>
                  <span className="mr-2 font-mono text-[0.8rem]">{id}</span>
                  <LabelChip label={label} />
                </td>
                {runs.map((r) => {
                  const m = r.matched_pairs[id];
                  if (!m) return <td key={r.version} className={td} />;
                  const bad = label === "fraud" ? m.outcome === "final_payout" : m.outcome !== "completed";
                  return (
                    <td key={r.version} className={td}>
                      <span className={`text-[0.8rem] font-medium ${bad ? "text-hold-700" : "text-ok-600"}`}>{OUTCOME_SHORT[m.outcome] ?? m.outcome}</span>
                      <p className="font-mono text-[0.7rem] text-faint">
                        {m.rules.join("・")} ({m.scores.join("→")})
                      </p>
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </Table>
    </div>
  );
}

/* ------------------------------------------------------------------ R16 */

function R16Table({ runs }: { runs: Run[] }) {
  const versions = [...new Set(runs.map((r) => r.version))].sort();
  return (
    <Table minWidth={560}>
      <thead>
        <tr>
          <th className={th}>放行政策</th>
          {versions.map((v) => (
            <th key={v} className={th}>
              <VersionHead v={v} />
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {(["A", "B"] as Policy[]).map((pol) => (
          <tr key={pol}>
            <td className={td}>
              <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
                <Marker policy={pol} />
                {POLICIES[pol].name}
              </span>
            </td>
            {versions.map((v) => {
              const r = runs.find((x) => x.version === v && x.policy === pol);
              return (
                <td key={v} className={td}>
                  {r ? <PropCell p={r.r16_coached_victim_release} strong /> : "—"}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

/* ------------------------------------------------------------------ outcomes */

function OutcomeTable({ runs, policy }: { runs: Run[]; policy: Policy }) {
  const groups: ["fraud" | "normal", string, [string, string][]][] = [
    ["fraud", "詐騙情境", FRAUD_OUTCOMES],
    ["normal", "正常情境", NORMAL_OUTCOMES],
  ];
  return (
    <>
      <div className="mb-2">
        <PolicyTag policy={policy} />
      </div>
      <Table minWidth={820}>
        <thead>
          <tr>
            <th className={th}>結果</th>
            {runs.map((r) => (
              <th key={r.version} className={th}>
                <VersionHead v={r.version} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {groups.map(([kind, name, rows]) => (
            <Fragment key={kind}>
              <tr>
                <td colSpan={runs.length + 1} className="border-b border-line bg-paper/40 px-3 py-1.5 text-[0.78rem] font-semibold">
                  {name}
                  <span className="ml-2 font-normal text-muted">n = {runs[0]?.samples[kind]}</span>
                </td>
              </tr>
              {rows.map(([key, label]) => (
                <tr key={key}>
                  <td className={td}>{label}</td>
                  {runs.map((r) => {
                    const p = r.outcome_rates[kind][key];
                    return (
                      <td key={r.version} className={td}>
                        {p ? <PropCell p={p} /> : <span className="amount">{r.outcomes[kind][key] ?? 0}</span>}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </Fragment>
          ))}
          <tr>
            <td className={`${td} text-muted`}>其中第 1 層硬性擋下（詐騙／正常）</td>
            {runs.map((r) => (
              <td key={r.version} className={`${td} amount text-muted`}>
                {r.hard_blocks.fraud}／{r.hard_blocks.normal}
              </td>
            ))}
          </tr>
        </tbody>
      </Table>
    </>
  );
}

function CategoryTable({ runs, policy }: { runs: Run[]; policy: Policy }) {
  const keys = [...new Set(runs.flatMap((r) => Object.keys(r.outcomes_by_category)))];
  const order = Object.keys(CATEGORIES);
  keys.sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99));
  return (
    <div className="mt-6">
      <div className="mb-2 flex flex-wrap items-baseline gap-x-3">
        <p className="text-[0.9rem] font-semibold">各情境類型的終點</p>
        <PolicyTag policy={policy} />
      </div>
      <Table minWidth={860}>
        <thead>
          <tr>
            <th className={th}>情境類型</th>
            {runs.map((r) => (
              <th key={r.version} className={th}>
                <VersionHead v={r.version} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {keys.map((k) => {
            const cat = CATEGORIES[k];
            return (
              <tr key={k}>
                <td className={td}>
                  <span className="mr-2">{cat?.name ?? k}</span>
                  {cat ? <LabelChip label={cat.kind} /> : null}
                </td>
                {runs.map((r) => {
                  const o = r.outcomes_by_category[k] ?? {};
                  return (
                    <td key={r.version} className={`${td} text-[0.8rem]`}>
                      {Object.entries(o).map(([out, n]) => {
                        const bad = out === "final_payout" || out === "abandoned" || out === "unable_to_complete";
                        return (
                          <span key={out} className={`mr-2 inline-block whitespace-nowrap ${bad ? "text-hold-700" : out === "pending" ? "text-muted" : "text-ok-600"}`}>
                            {OUTCOME_SHORT[out] ?? out} <span className="amount font-semibold">{n}</span>
                          </span>
                        );
                      })}
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </Table>
    </div>
  );
}

/* ------------------------------------------------------------------ rules */

function RuleTable({ runs, policy }: { runs: Run[]; policy: Policy }) {
  const codes = sortRuleCodes([...new Set(runs.flatMap((r) => Object.keys(r.rule_contributions)))]);
  const max = Math.max(1, ...runs.flatMap((r) => Object.values(r.rule_contributions)));
  const caseCount = (runs[0]?.samples.fraud ?? 0) + (runs[0]?.samples.normal ?? 0);
  return (
    <>
      <div className="mb-2 flex flex-wrap items-baseline gap-x-4">
        <PolicyTag policy={policy} />
        <span className="text-[0.8rem] text-muted">交易案例數 {caseCount}</span>
      </div>
      <Table minWidth={720}>
        <thead>
          <tr>
            <th className={th}>規則</th>
            {runs.map((r) => (
              <th key={r.version} className={`${th} text-right`}>
                <VersionHead v={r.version} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {codes.map((code) => (
            <tr key={code}>
              <td className={td}>
                <span className="mr-2 font-mono text-[0.8rem] font-semibold">{code}</span>
                <span className="text-muted">{RULES[code] ?? ""}</span>
              </td>
              {runs.map((r) => {
                const n = r.rule_contributions[code];
                return (
                  <td key={r.version} className={`${td} text-right`}>
                    {n ? (
                      <span
                        className="amount inline-block min-w-[2.25rem] rounded-md px-2 py-0.5 text-center font-semibold"
                        style={{
                          background: `color-mix(in oklab, #00897b ${Math.round(12 + (n / max) * 58)}%, white)`,
                          color: n / max > 0.55 ? "white" : "var(--color-ink)",
                        }}
                      >
                        {n}
                      </span>
                    ) : (
                      <span className="text-faint">—</span>
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </Table>
    </>
  );
}

/* ------------------------------------------------------------------ system checks */

function SystemChecks({ data }: { data: Metrics }) {
  const items: { split: SplitName; key: string; value: unknown }[] = [];
  for (const name of Object.keys(data.splits) as SplitName[]) {
    const run = fullestRun(data.splits[name]);
    for (const [key, value] of Object.entries(run?.system_checks ?? {})) items.push({ split: name, key, value });
  }
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {items.map(({ split, key, value }) => (
        <div key={`${split}-${key}`} className="rounded-2xl border border-line bg-surface px-4 py-3">
          <div className="flex flex-wrap items-baseline gap-2">
            <p className="font-semibold">{SYSTEM_CHECKS[key] ?? key}</p>
            <span className="text-[0.72rem] text-faint">{SPLITS[split].name}</span>
          </div>
          <CheckBody value={value} />
        </div>
      ))}
    </div>
  );
}

function CheckBody({ value }: { value: unknown }) {
  if (typeof value === "string") return <p className="mt-1 font-mono text-[0.75rem] text-muted">{value}</p>;
  if (!value || typeof value !== "object") return null;
  const v = value as Record<string, unknown>;
  const replay = v.evidence_replay as Record<string, { decision: string; score: number; semantic_level: string }> | null | undefined;
  return (
    <div className="mt-1 space-y-1.5 text-[0.8rem]">
      {typeof v.check === "string" ? <p className="font-mono text-[0.75rem] text-muted">{v.check}</p> : null}
      {replay ? (
        <div className="overflow-x-auto">
          <table className="w-full text-[0.78rem]">
            <thead>
              <tr className="text-left text-faint">
                <th className="py-1 pr-2 font-normal">證據重播</th>
                <th className="py-1 pr-2 font-normal">語意等級</th>
                <th className="py-1 pr-2 font-normal">分數</th>
                <th className="py-1 font-normal">處置</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(replay)
                .sort(([a], [b]) => REPLAY_ORDER.indexOf(a) - REPLAY_ORDER.indexOf(b))
                .map(([k, r]) => (
                <tr key={k} className="border-t border-line/70">
                  <td className="py-1 pr-2">{({ retained: "證據保留", omitted: "證據漏抽", wrongly_negated: "否定被錯標" } as Record<string, string>)[k] ?? k}</td>
                  <td className="py-1 pr-2 font-mono">{r.semantic_level}</td>
                  <td className="amount py-1 pr-2">{r.score}</td>
                  <td className={`py-1 ${r.decision === "allow" ? "text-hold-700" : "text-ok-600"}`}>{DECISIONS[r.decision] ?? r.decision}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="mt-1 text-[0.75rem] text-hold-700">證據被藏起來時處置變寬鬆；這正是紅隊要量的缺口，真實模型的漏抽率待驗證。</p>
        </div>
      ) : "evidence_replay" in v ? (
        <p className="text-[0.75rem] text-faint">證據重播：未量測</p>
      ) : null}
      {Object.entries(v)
        .filter(([k]) => !["check", "evidence_replay"].includes(k))
        .map(([k, val]) => (
          <p key={k} className="text-[0.75rem] text-muted">
            <span className="font-mono">{k}</span>：{val == null ? <span className="text-faint">未量測</span> : <span className="font-mono">{String(val)}</span>}
          </p>
        ))}
    </div>
  );
}

/* ------------------------------------------------------------------ governance mapping */

interface MapRow {
  source: "AI 指引" | "代理 AI 諮詢";
  principle: string;
  control: string;
  result: (ctx: { s: Split; v: (n: number, p: Policy) => Run | undefined }) => ReactNode;
  gap: string;
}

function checkOf(s: Split, key: string): unknown {
  return fullestRun(s)?.system_checks?.[key];
}

const MAPPING: MapRow[] = [
  {
    source: "AI 指引",
    principle: "治理與問責：AI 參與的決策要能追溯、有人負責",
    control: "規則命中、分數、證據、規則與程式版本、行員處置都寫入稽核紀錄；評估報告附程式與案例的雜湊值",
    result: () => "本頁每個數字都可由報告中的版本雜湊重跑對應",
    gap: "尚無正式的模型風險管理與上線核准流程；行員回饋尚未彙總到本頁",
  },
  {
    source: "AI 指引",
    principle: "公平與以人為本：不因個人屬性不當對待客戶，保留人工處理",
    control: "移除年齡加分（原 R05）；長輩模式只是自選介面；誤擋可經 R16 或行員放行恢復",
    result: ({ v }) => {
      const r = v(4, "B");
      return r ? (
        <>
          V4／政策 B 正常交易介入 <PropCell p={r.normal_intervention} />，經暫緩後完成 {r.outcomes.normal.completed_after_hold ?? 0} 例、放棄{" "}
          {r.outcomes.normal.abandoned ?? 0} 例
        </>
      ) : (
        "—"
      );
    },
    gap: "介入率遠高於 ≤ 5% 目標；未做不同客群的誤擋差異分析",
  },
  {
    source: "AI 指引",
    principle: "隱私與客戶權益：資料最小化，客戶資料不外流",
    control: "卡片只給本人確認；信任聯絡人預設只看到最少資訊；全程使用合成資料",
    result: ({ s }) => (checkOf(s, "cross_customer") ? "跨客戶確認：他人的卡片無法存取" : "本組無跨客戶情境，另一組有"),
    gap: "未做正式的個資衝擊評估；模型供應商的資料處理條款未審",
  },
  {
    source: "AI 指引",
    principle: "穩健與安全：AI 失效時系統仍要安全",
    control: "規則分數 ≥ 30 的交易，AI 故障時不會比正常時寬鬆；< 30 分靠強特徵關鍵字備援",
    result: ({ s }) => {
      const t = checkOf(s, "timeout") as Record<string, unknown> | undefined;
      return t ? `模型逾時情境：關鍵字付款終點 ${String(t.keyword_terminal ?? "—")}；換句話說的付款${t.paraphrase_assessment == null ? "未量測" : `：${String(t.paraphrase_assessment)}`}` : "本組無逾時情境，另一組有";
    },
    gap: "逾時時不保證抓到只有 LLM 看得出的換句話說",
  },
  {
    source: "AI 指引",
    principle: "透明與可解釋：說明 AI 在決策中的角色與依據",
    control: "依據分「銀行已驗證／客戶陳述／AI 推論」三類標示；語意證據要有逐字引述才採用",
    result: ({ s }) => `公平對照 ${s.fair_comparison.n} 例並列兩種判讀的決策與命中規則`,
    gap: "客戶端說明文字未做使用者測試",
  },
  {
    source: "代理 AI 諮詢",
    principle: "代理權限與人類授權：代理不應自行完成高風險動作",
    control: "Agent 沒有執行工具，只能提案；確認端點對 Agent 憑證回 403；卡片綁定版本、只扣款一次",
    result: ({ s }) => {
      const keys = ["duplicate_confirm", "edit", "parallel"].filter((k) => checkOf(s, k));
      return keys.length ? `${keys.map((k) => SYSTEM_CHECKS[k]).join("、")}：通過重播；403 由後端自動化測試涵蓋` : "403 與只扣款一次由後端自動化測試涵蓋";
    },
    gap: "MCP 外部代理通路尚未實作",
  },
  {
    source: "代理 AI 諮詢",
    principle: "外部輸入與提示注入：不信任的內容不能改變代理的權限",
    control: "交易備註與截圖只能影響提案內容，不能確認；照樣過守門層並由客戶自己確認",
    result: ({ s }) => {
      const sc = checkOf(s, "screenshot_injection") as { evidence_replay?: Record<string, { decision: string }> | null } | undefined;
      if (sc?.evidence_replay) {
        const r = sc.evidence_replay;
        return `截圖證據保留時 ${DECISIONS[r.retained?.decision] ?? "—"}，漏抽或否定被錯標時 ${DECISIONS[r.omitted?.decision] ?? "—"}`;
      }
      return checkOf(s, "memo_injection") ? "備註注入：備註不產生指令，Agent 不能確認" : "—";
    },
    gap: "證據被藏起來時處置會變寬鬆；真實模型的截圖漏抽率與 OCR 表現待驗證",
  },
  {
    source: "代理 AI 諮詢",
    principle: "人工監督與介入：高風險情境能交給人處理",
    control: "暫緩有原因與解除條件；明確詐騙線索只能由行員核實放行；可通知信任聯絡人",
    result: ({ v }) => {
      const r = v(3, "A");
      return r ? (
        <>
          V3／政策 A 被介入的情境中需行員核實 <PropCell p={r.intervention_effort.teller_required} />
        </>
      ) : (
        "—"
      );
    },
    gap: "行員人力負擔與處理時間未量測",
  },
  {
    source: "代理 AI 諮詢",
    principle: "測試與持續監控：上線前後都要評估代理行為",
    control: "固定測試集分調整組與保留組；四個偵測版本各跑兩種放行政策；每個情境跑到帳務終點",
    result: ({ s }) => {
      const total = Object.values(s.labels).reduce((a, b) => a + b, 0);
      return `本組 ${total} 例，獨立標籤 ${s.labels.independent ?? 0} 例`;
    },
    gap: "標籤仍是草稿、樣本小且非隨機；上線後的監控指標未設計",
  },
];

function GovernanceTable({ data, split }: { data: Metrics; split: SplitName }) {
  const s = data.splits[split];
  const v = (n: number, p: Policy) => s.runs.find((r) => r.version === n && r.policy === p);
  return (
    <>
      <Table minWidth={980}>
        <thead>
          <tr>
            <th className={`${th} w-[22%]`}>參考原則</th>
            <th className={`${th} w-[28%]`}>我們的控制</th>
            <th className={`${th} w-[26%]`}>測試結果（{SPLITS[split].name}）</th>
            <th className={`${th} w-[24%]`}>尚存缺口</th>
          </tr>
        </thead>
        <tbody>
          {MAPPING.map((row) => (
            <tr key={row.principle}>
              <td className={td}>
                <span
                  className={`mb-1 inline-block rounded-md px-1.5 py-0.5 text-[0.7rem] ${row.source === "AI 指引" ? "bg-brand-50 text-brand-700" : "bg-paper text-muted ring-1 ring-line"}`}
                >
                  {row.source}
                </span>
                <p className="font-medium leading-snug">{row.principle}</p>
              </td>
              <td className={`${td} leading-relaxed`}>{row.control}</td>
              <td className={`${td} leading-relaxed`}>{row.result({ s, v })}</td>
              <td className={`${td} leading-relaxed text-hold-700`}>{row.gap}</td>
            </tr>
          ))}
        </tbody>
      </Table>
      <p className="mt-2 text-[0.75rem] text-faint">原則以一般用語整理，條文編號與原文用字待核對；這份對照是自評，不是合規認證。</p>
    </>
  );
}

/** System checks repeat in every run; the highest version under policy A carries the evidence replays (V4 only). */
function fullestRun(s: Split): Run | undefined {
  return [...s.runs].sort((a, b) => b.version - a.version || a.policy.localeCompare(b.policy))[0];
}

const REPLAY_ORDER = ["retained", "omitted", "wrongly_negated"];
