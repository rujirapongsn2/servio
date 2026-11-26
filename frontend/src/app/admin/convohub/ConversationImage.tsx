"use client";

import { useEffect, useRef, useState } from "react";
import { ImageIcon, X } from "lucide-react";
import { getApiBaseUrl } from "@/lib/api";

export default function ConversationImage({ path, thai }: { path: string; thai: boolean }) {
  const panel = useRef<HTMLDivElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const [visible, setVisible] = useState(false);
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!panel.current || visible) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) setVisible(true);
    }, { rootMargin: "160px" });
    observer.observe(panel.current);
    return () => observer.disconnect();
  }, [visible]);

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let objectUrl: string | null = null;
    const token = localStorage.getItem("adminToken");
    void fetch(`${getApiBaseUrl()}/api/admin${path}`, {
      headers: { Authorization: `Bearer ${token ?? ""}` }, cache: "no-store", signal: controller.signal,
    }).then(async response => {
      if (!response.ok || response.headers.get("content-type") !== "image/jpeg") throw new Error("Image unavailable");
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, visible]);

  const label = thai ? "รูปภาพจากลูกค้า" : "Customer image";
  return <div ref={panel} className="max-w-[90%]">
    {url ? <button type="button" onClick={() => dialog.current?.showModal()} aria-label={thai ? "ขยายรูปภาพ" : "Enlarge image"}
      className="block overflow-hidden rounded-2xl border border-border bg-white focus-visible:ring-2 focus-visible:ring-sky-600">
      {/* The authenticated preview is a local blob URL. */}
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={url} alt={label} className="max-h-60 w-auto max-w-full object-contain" />
    </button> : <div className="flex min-h-16 items-center gap-2 rounded-xl border border-border bg-white px-3 text-sm text-slate-700">
      <ImageIcon size={16} aria-hidden />{failed ? (thai ? "เปิดภาพไม่ได้" : "Image unavailable") : label}
    </div>}
    <dialog ref={dialog} aria-label={label} className="m-auto max-h-[90dvh] w-fit max-w-[94vw] overflow-auto rounded-2xl bg-slate-950 p-2 text-white backdrop:bg-black/70">
      <form method="dialog" className="mb-1 flex justify-end">
        <button type="submit" className="rounded-lg p-2 hover:bg-white/20" aria-label={thai ? "ปิดรูปภาพ" : "Close image"}><X size={20} /></button>
      </form>
      {/* eslint-disable-next-line @next/next/no-img-element */}
      {url && <img src={url} alt={label} className="max-h-[76dvh] w-auto max-w-full rounded-xl object-contain" />}
    </dialog>
  </div>;
}
