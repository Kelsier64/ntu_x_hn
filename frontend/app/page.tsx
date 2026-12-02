const PAGES = [
  { href: "/demo", title: "demo 控制台", note: "左客戶、右行員，重設情境、時間加速、冷靜期、驗證碼" },
  { href: "/app", title: "客戶網銀", note: "對話與卡片（手機版面）" },
  { href: "/teller", title: "行員後台", note: "案件清單與核實處置" },
  { href: "/contact", title: "信任聯絡人", note: "暫緩通知（手機版面）" },
  { href: "/governance", title: "評估與治理", note: "四版本比較、樣本數與區間、治理對照" },
  { href: "/design", title: "視覺方向", note: "全部卡片與長輩模式" },
];

export default function Home() {
  return (
    <main className="mx-auto max-w-2xl px-6 py-16">
      <p className="text-[0.8rem] font-medium tracking-wide text-brand-600">示範銀行</p>
      <h1 className="text-3xl font-semibold">防詐守門網銀 Agent</h1>
      <ul className="mt-8 divide-y divide-line rounded-2xl border border-line bg-surface">
        {PAGES.map((p) => (
          <li key={p.href}>
            <a href={p.href} className="flex items-baseline gap-3 px-5 py-3.5 hover:bg-paper/60">
              <span className="font-mono text-[0.85rem] text-brand-600">{p.href}</span>
              <span className="font-medium">{p.title}</span>
              <span className="ml-auto text-right text-[0.82rem] text-muted">{p.note}</span>
            </a>
          </li>
        ))}
      </ul>
      <a className="mt-6 inline-block text-[0.85rem] text-brand-600 underline" href="/api/health">
        查看本機 API 與資料庫狀態
      </a>
    </main>
  );
}
