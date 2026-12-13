import { useSyncExternalStore } from "react";
import { CircleOff, Hand, Sparkles, UserRound, type LucideIcon } from "lucide-react";

type Mode = "AI" | "MANUAL" | "OFFLINE";
export type Responder = "ai" | "staff" | "unassigned" | "offline";

export function responder(mode: Mode, operator: string | null): Responder {
  if (mode === "AI") return "ai";
  if (mode === "OFFLINE") return "offline";
  return operator ? "staff" : "unassigned";
}

function onStorage(change: () => void) {
  window.addEventListener("storage", change);
  return () => window.removeEventListener("storage", change);
}

/** The signed-in admin, so a badge can say "you" instead of repeating your own username. */
export function useCurrentUser() {
  return useSyncExternalStore(onStorage, () => localStorage.getItem("adminUsername"), () => null);
}

const styles: Record<Responder, { icon: LucideIcon; tone: string }> = {
  ai: { icon: Sparkles, tone: "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950 dark:text-emerald-200" },
  staff: { icon: UserRound, tone: "border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-700 dark:bg-sky-950 dark:text-sky-200" },
  unassigned: { icon: Hand, tone: "border-rose-300 bg-rose-50 text-rose-800 dark:border-rose-700 dark:bg-rose-950 dark:text-rose-200" },
  offline: { icon: CircleOff, tone: "border-border bg-muted text-fg-2" },
};
const quiet = "border-border bg-transparent text-fg-2";

function label(kind: Responder, operator: string | null, mine: boolean, thai: boolean, long: boolean) {
  switch (kind) {
    case "ai": return long ? (thai ? "AI ตอบอัตโนมัติ" : "AI is replying") : "AI";
    case "staff":
      if (mine) return thai ? "คุณกำลังตอบ" : "You are replying";
      return long ? (thai ? `${operator} กำลังตอบ` : `${operator} is replying`) : operator ?? "";
    case "unassigned": return long ? (thai ? "ต้องตอบเอง · ยังไม่มีใครรับ" : "Needs a person · no one assigned") : (thai ? "ต้องตอบเอง" : "Needs a person");
    case "offline": return thai ? "จบการเชื่อมต่อ" : "Offline";
  }
}

export function ResponderBadge({ mode, operator, thai, long = false }: {
  mode: Mode; operator: string | null; thai: boolean; long?: boolean;
}) {
  const me = useCurrentUser();
  const kind = responder(mode, operator);
  const mine = kind === "staff" && !!me && operator === me;
  const { icon: Icon, tone } = styles[kind];
  const text = label(kind, operator, mine, thai, long);
  return <span data-responder={kind} data-mine={mine || undefined} title={label(kind, operator, mine, thai, true)}
    className={`inline-flex min-w-0 max-w-full shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium ${tone}`}>
    <Icon size={12} className="shrink-0" aria-hidden />
    <span className={long ? "break-all" : "truncate"}>{text}</span>
    {!long && <span className="sr-only">{label(kind, operator, mine, thai, true)}</span>}
  </span>;
}

const summaryOrder: Responder[] = ["unassigned", "staff", "ai"];

/** Counts rooms by who replies; each count filters the list, and a zero stays grey so it never alarms. */
export function ResponderSummary({ items, thai, selected, onSelect }: {
  items: { mode: Mode; operator: string | null }[]; thai: boolean;
  selected: Responder | null; onSelect: (kind: Responder | null) => void;
}) {
  const counts = new Map<Responder, number>();
  for (const item of items) {
    const kind = responder(item.mode, item.operator);
    counts.set(kind, (counts.get(kind) ?? 0) + 1);
  }
  const names: Record<Responder, string> = {
    unassigned: thai ? "ต้องตอบเอง" : "Needs a person", staff: thai ? "เจ้าหน้าที่" : "Staff", ai: "AI", offline: "",
  };
  return <div role="group" className="flex flex-wrap gap-1 text-xs" aria-label={thai ? "กรองตามผู้ตอบ" : "Filter by who is replying"}>
    {summaryOrder.map(kind => {
      const count = counts.get(kind) ?? 0;
      const pressed = selected === kind;
      const { icon: Icon, tone } = styles[kind];
      return <button key={kind} type="button" data-responder-count={kind} aria-pressed={pressed} disabled={!count && !pressed}
        onClick={() => onSelect(pressed ? null : kind)}
        className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-medium transition-shadow focus-visible:outline-2 focus-visible:outline-brand disabled:cursor-default ${count ? tone : quiet} ${pressed ? "ring-2 ring-current/40" : count ? "hover:shadow-sm" : ""}`}>
        <Icon size={12} aria-hidden />{names[kind]} <span className="tabular-nums">{count}</span>
      </button>;
    })}
  </div>;
}
