import { useEffect, useId, useState } from "react";
import { Gauge, RefreshCw } from "lucide-react";

type Provider = "codex" | "claude";
type QuotaWindow = { used_percent: number; resets_at: number | null; reset_label: string };
type AccountUsage = {
  status: "available" | "unavailable" | "signed_out" | "api_key" | "not_installed" | "error";
  five_hour: QuotaWindow | null;
  weekly: QuotaWindow | null;
};

const providers = [{ id: "codex", label: "Codex" }, { id: "claude", label: "Claude" }] as const;
const windows = [{ id: "five_hour", label: "5시간" }, { id: "weekly", label: "주간" }] as const;
const messages: Record<Exclude<AccountUsage["status"], "available">, string> = {
  unavailable: "공급자가 이 계정의 한도 사용률을 제공하지 않았습니다.",
  signed_out: "구독 계정으로 로그인해 주세요.",
  api_key: "API 키로 연결됨 · 구독 한도 적용 대상 아님",
  not_installed: "CLI를 설치한 뒤 다시 확인해 주세요.",
  error: "사용량을 확인하지 못했습니다. 다시 확인해 주세요.",
};
const failedUsage: AccountUsage = { status: "error", five_hour: null, weekly: null };
const resetMonths = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];

function Quota({ provider, label, value }: { provider: string; label: string; value: QuotaWindow | null }) {
  const remaining = value ? 100 - value.used_percent : null;
  return <div className="account-usage__quota">
    <div><span>{label}</span>{remaining === null ? <span>미제공</span> :
      <strong>{remaining.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}% 남음</strong>}</div>
    {remaining !== null ? <meter aria-label={`${provider} ${label} 한도 잔여량`} min={0} max={100} value={remaining}
      className={remaining <= 20 ? "account-usage__meter--low" : undefined} /> : null}
  </div>;
}

function localizeResetLabel(label: string): string {
  const text = label.trim();
  const match = /^([a-z]{3})\s+(\d{1,2}),\s+(0?[1-9]|1[0-2])(?::([0-5]\d))?\s*(am|pm)(?:\s*\(([^()]+)\))?$/i.exec(text);
  if (!match) return text || "시각 미제공";

  const [, month, day, hour, minute, period, zone] = match;
  const monthNumber = resetMonths.indexOf(month.toLowerCase()) + 1;
  const dayNumber = Number(day);
  if (!monthNumber || dayNumber < 1 || dayNumber > 31) return text;

  const dayPeriod = period.toLowerCase() === "am" ? "오전" : "오후";
  const minutes = minute && minute !== "00" ? ` ${Number(minute)}분` : "";
  const timezone = zone?.trim().toLowerCase() === "asia/seoul" ? "한국 시간" : zone?.trim();
  return `${monthNumber}월 ${dayNumber}일 ${dayPeriod} ${Number(hour)}시${minutes}${timezone ? ` (${timezone})` : ""}`;
}

function ResetTime({ value }: { value: QuotaWindow }) {
  if (value.resets_at === null) return <>{localizeResetLabel(value.reset_label)}</>;
  const date = new Date(value.resets_at * 1000);
  return <time dateTime={date.toISOString()}>
    {date.toLocaleString("ko-KR", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}
  </time>;
}

export function AccountUsageControl({ active }: { active: boolean }) {
  const headingId = useId();
  const [usage, setUsage] = useState<Partial<Record<Provider, AccountUsage>>>({});
  const [refreshVersion, setRefreshVersion] = useState(0);
  const checking = providers.some(({ id }) => !usage[id]);

  useEffect(() => {
    if (!active) return;
    let current = true;
    setUsage({});
    void Promise.all(providers.map(async ({ id }) => {
      let result: AccountUsage;
      try { result = await window.orchestrator.request<AccountUsage>("providers.accountUsage", { provider: id }); }
      catch { result = failedUsage; }
      if (current) setUsage(previous => ({ ...previous, [id]: result }));
    }));
    return () => { current = false; };
  }, [active, refreshVersion]);

  return <section className="maker-panel account-usage" aria-labelledby={headingId}>
    <header className="account-usage__header">
      <h2 id={headingId}><Gauge size={17} aria-hidden="true" />계정 한도</h2>
      <button type="button" className="maker-button" disabled={checking}
        onClick={() => setRefreshVersion(version => version + 1)}>
        <RefreshCw size={15} aria-hidden="true" />{checking ? "확인 중…" : "새로 확인"}
      </button>
    </header>
    <div className="account-usage__providers" aria-live="polite">
      {providers.map(({ id, label }) => {
        const result = usage[id];
        return <section className="account-usage__row" key={id} aria-label={label}>
          <h3>{label}</h3>
          {!result ? <p>확인 중…</p> : result.status === "available" ? windows.map(window =>
            <Quota key={window.id} provider={label} label={window.label} value={result[window.id]} />
          ) : <p>{messages[result.status]}</p>}
        </section>;
      })}
    </div>
    {providers.some(({ id }) => usage[id]?.status === "available") ? <details className="account-usage__reset">
      <summary>리셋 시간</summary>
      <dl>{providers.map(({ id, label }) => {
        const result = usage[id];
        if (result?.status !== "available") return null;
        return <div key={id}><dt>{label}</dt><dd>{windows.map(({ id, label }) => {
          const value = result[id];
          return value ? <span key={id}>{label} <ResetTime value={value} /></span> : null;
        })}</dd></div>;
      })}</dl>
    </details> : null}
  </section>;
}
