import type { ReactNode } from "react";
import { ChevronDown } from "lucide-react";

export function SettingsSection({ title, step, status, open, children }: {
  title: string;
  step?: number;
  status?: string;
  open?: boolean;
  children: ReactNode;
}) {
  return <details open={open} className="group rounded-lg border border-hairline bg-surface">
    <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 rounded-lg px-3 py-2 text-sm font-medium hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 [&::-webkit-details-marker]:hidden">
      {step !== undefined && <span className="grid size-6 shrink-0 place-items-center rounded-full bg-sky-100 text-xs text-sky-900">{step}</span>}
      <span className="min-w-0 flex-1 break-words">{title}</span>
      {status && <span className="max-w-[40%] break-words text-right text-xs font-normal text-fg-2">{status}</span>}
      <ChevronDown size={16} aria-hidden className="shrink-0 transition-transform group-open:rotate-180 motion-reduce:transition-none" />
    </summary>
    <div className="space-y-3 border-t border-hairline px-3 py-3">{children}</div>
  </details>;
}
