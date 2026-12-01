export default function Home() {
  return (
    <main className="mx-auto max-w-2xl px-6 py-16">
      <h1 className="text-3xl font-semibold">防詐守門網銀 Agent</h1>
      <a className="mt-6 inline-block text-indigo-700 underline" href="/api/health">
        查看本機 API 與資料庫狀態
      </a>
    </main>
  );
}
