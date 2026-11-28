import { CircleOff, Hand, Sparkles, UserRound, type LucideIcon } from "lucide-react";

type Mode = "AI" | "MANUAL" | "OFFLINE";
export type Responder = "ai" | "staff" | "unassigned" | "offline";

export function responder(mode: Mode, operator: string | null): Responder {
  if (mode === "AI") return "ai";
  if (mode === "OFFLINE") return "offline";
  return operator ? "staff" : "unassigned";
}

const styles: Record<Responder, { icon: LucideIcon; tone: string }> = {
  ai: { icon: Sparkles, tone: "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950 dark:text-emerald-200" },
  staff: { icon: UserRound, tone: "border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-700 dark:bg-sky-950 dark:text-sky-200" },
  unassigned: { icon: Hand, tone: "border-rose-300 bg-rose-50 text-rose-800 dark:border-rose-700 dark:bg-rose-950 dark:text-rose-200" },
  offline: { icon: CircleOff, tone: "border-border bg-muted text-fg-2" },
};

function label(kind: Responder, operator: string | null, thai: boolean, long: boolean) {
  switch (kind) {
    case "ai": return long ? (thai ? "AI ตอบอัตโนมัติ" : "AI is replying") : "AI";
    case "staff": return long ? (thai ? `เจ้าหน้าที่ตอบ · ${operator}` : `Staff replying · ${operator}`) : operator ?? "";
    case "unassigned": return long ? (thai ? "ต้องตอบเอง · ยังไม่มีผู้รับช่วง" : "Manual · no one assigned") : (thai ? "ต้องตอบเอง" : "Manual");
    case "offline": return thai ? "จบการเชื่อมต่อ" : "Offline";
  }
}

export function ResponderBadge({ mode, operator, thai, long = false }: {
  mode: Mode; operator: string | null; thai: boolean; long?: boolean;
}) {
  const kind = responder(mode, operator);
  const { icon: Icon, tone } = styles[kind];
  const text = label(kind, operator, thai, long);
  return <span data-responder={kind} title={label(kind, operator, thai, true)}
    className={`inline-flex min-w-0 max-w-full shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium ${tone}`}>
    <Icon size={12} className="shrink-0" aria-hidden />
    <span className={long ? "break-all" : "truncate"}>{text}</span>
    {!long && <span className="sr-only">{label(kind, operator, thai, true)}</span>}
  </span>;
}

export function ResponderSummary({ items, thai }: { items: { mode: Mode; operator: string | null }[]; thai: boolean }) {
  const counts = new Map<Responder, number>();
  for (const item of items) counts.set(responder(item.mode, item.operator), (counts.get(responder(item.mode, item.operator)) ?? 0) + 1);
  const shown: [Responder, string][] = [
    ["ai", thai ? "AI ตอบ" : "AI"], ["staff", thai ? "เจ้าหน้าที่ตอบ" : "Staff"], ["unassigned", thai ? "ต้องตอบเอง" : "Manual"],
  ];
  if (!items.length) return null;
  return <p className="flex flex-wrap gap-1.5 text-xs" aria-label={thai ? "สถานะผู้ตอบของห้องที่โหลดแล้ว" : "Who is replying in loaded rooms"}>
    {shown.map(([kind, name]) => {
      const { icon: Icon, tone } = styles[kind];
      return <span key={kind} data-responder-count={kind} className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-medium ${tone}`}>
        <Icon size={12} aria-hidden />{name} <span className="tabular-nums">{counts.get(kind) ?? 0}</span>
      </span>;
    })}
  </p>;
}
