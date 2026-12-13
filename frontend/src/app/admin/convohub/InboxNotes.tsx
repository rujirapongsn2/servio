import { useEffect, useState } from "react";
import { LockKeyhole } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

function parseNotes(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) ||
    !(value.next_before === null || typeof value.next_before === "number")) throw new Error("Invalid notes");
  return { before: value.next_before, notes: value.items.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.text !== "string"
      || typeof row.author !== "string" || typeof row.at !== "string") throw new Error("Invalid note");
    return { id: row.id, text: row.text, author: row.author, at: row.at };
  }) };
}

export function InboxNotes({ path, thai, locale, onSaved }: { path: string; thai: boolean; locale: string; onSaved?: () => void }) {
  const t = (th: string, en: string) => thai ? th : en;
  const [page, setPage] = useState<ReturnType<typeof parseNotes> | null>(null);
  const [revision, setRevision] = useState(0);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseNotes).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(() => { if (!controller.signal.aborted) setError("load"); });
    return () => controller.abort();
  }, [path, revision]);

  async function save() {
    if (!text.trim() || busy) return;
    setBusy(true);
    setError("");
    try {
      await workflowRequest(path, { method: "POST", body: JSON.stringify({ text }) });
      setText("");
      setRevision(value => value + 1);
      onSaved?.();
    } catch { setError("save"); }
    finally { setBusy(false); }
  }

  async function loadMore() {
    if (!page?.before || busy) return;
    setBusy(true);
    setError("");
    try {
      const next = parseNotes(await workflowRequest(`${path}?before=${page.before}`));
      setPage({ before: next.before, notes: [...page.notes, ...next.notes] });
    } catch { setError("load"); }
    finally { setBusy(false); }
  }

  return <section aria-label={t("บันทึกภายใน", "Internal notes")} className="grid shrink-0 gap-2 bg-surface p-3">
    {page?.notes.length ? <div className="max-h-[22dvh] space-y-2 overflow-y-auto">
      {page.notes.map(note => <article key={note.id} className="rounded-lg border border-border bg-app p-2 text-sm">
        <div className="text-xs text-fg-2">{note.author} · <time dateTime={note.at}>{new Date(note.at).toLocaleString(locale)}</time></div>
        <p className="whitespace-pre-wrap break-words">{note.text}</p>
      </article>)}
      {page.before && <Button variant="ghost" size="sm" disabled={busy} onClick={() => void loadMore()}>{t("โหลดบันทึกก่อนหน้า", "Load earlier notes")}</Button>}
    </div> : null}
    {error && <p role="alert" className="text-xs text-danger">{error === "save"
      ? t("บันทึกไม่สำเร็จ", "Could not save note.") : t("โหลดบันทึกไม่สำเร็จ", "Could not load notes.")}</p>}
    <form className="grid gap-2" onSubmit={event => { event.preventDefault(); void save(); }}>
      <textarea aria-label={t("ข้อความบันทึกภายใน", "Internal note text")} rows={2} maxLength={2000}
        className="min-w-0 rounded-lg border border-border bg-surface p-2 text-sm" value={text} onChange={event => setText(event.target.value)} disabled={busy} />
      <Button size="sm" className="w-fit" type="submit" disabled={busy || !text.trim()}>
        <LockKeyhole aria-hidden />{t("บันทึกภายใน", "Save internal note")}
      </Button>
    </form>
  </section>;
}
