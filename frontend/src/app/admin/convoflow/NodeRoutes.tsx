import type { ReactNode } from "react";
import { ArrowRight, ChevronRight } from "lucide-react";

type Translate = (th: string, en: string) => string;
type Destination = { id: string; label: string };
type Route = { destination: Destination | null; options: Destination[] };

export type NodeRouting = {
  routeFor: (branch: string | null) => Route;
  onChange: (branch: string | null, target: string | null) => void;
};

export function NextNodeField({ route, onChange, tr, branchLabel, required = false }: {
  route: Route;
  onChange: (target: string | null) => void;
  tr: Translate;
  branchLabel?: string;
  required?: boolean;
}) {
  const { destination, options } = route;
  return <label className="grid gap-1">{tr("ขั้นตอนถัดไป", "Next node")}
    <select className="min-w-0 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm"
      aria-label={branchLabel ? tr(`ขั้นตอนถัดไปของ ${branchLabel}`, `Next node for ${branchLabel}`) : undefined}
      value={destination?.id ?? ""} disabled={!destination && !options.length}
      onChange={event => onChange(event.target.value || null)}>
      <option value="">{required ? tr("ยังไม่ได้เชื่อม", "Not connected")
        : branchLabel ? tr("จบที่กิ่งนี้", "End this branch") : tr("จบ Workflow ที่นี่", "End workflow here")}</option>
      {destination && !options.some(option => option.id === destination.id) &&
        <option value={destination.id}>{destination.label}</option>}
      {options.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
    </select>
    {!destination && !options.length && <span className="text-xs text-fg-2">{tr("ยังไม่มีขั้นตอนที่ต่อได้", "No available node to connect.")}</span>}
  </label>;
}

export function RouteCard({ label, route, onChange, tr, description, children }: {
  label: string;
  route: Route;
  onChange: (target: string | null) => void;
  tr: Translate;
  description?: string;
  children?: ReactNode;
}) {
  return <details className="group rounded-lg border border-border bg-surface">
    <summary className="flex min-h-9 cursor-pointer list-none flex-wrap items-center gap-x-2 gap-y-1 rounded-lg px-2.5 py-1.5 focus-visible:outline-2 focus-visible:outline-brand [&::-webkit-details-marker]:hidden">
      <span className="min-w-0 wrap-anywhere font-medium">{label}</span>
      <span className="flex min-w-0 items-center gap-1 text-xs text-fg-2">
        {route.destination && <ArrowRight size={12} className="shrink-0" aria-hidden />}
        <span className="wrap-anywhere">{route.destination?.label ?? tr("จบที่กิ่งนี้", "Ends here")}</span>
      </span>
      <ChevronRight size={14} className="ms-auto shrink-0 text-fg-2 group-open:rotate-90" aria-hidden />
    </summary>
    <div className="grid gap-2 border-t border-border p-2.5">
      {description && <p className="text-xs text-fg-2">{description}</p>}
      <NextNodeField route={route} onChange={onChange} tr={tr} branchLabel={label} />
      {children}
    </div>
  </details>;
}
