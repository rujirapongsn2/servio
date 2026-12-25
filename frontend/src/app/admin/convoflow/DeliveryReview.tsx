"use client";

import type { DeliveryCard } from "./model";

type Translate = (thai: string, english: string) => string;

/** Sender, recipient and masked content of one real send, shown before a person allows it. */
export function DeliveryReview({ card, tr }: { card: DeliveryCard; tr: Translate }) {
  const credential = {
    token: tr("โทเคนที่เก็บไว้", "Stored token"), header: tr("คีย์ที่เก็บไว้", "Stored key"),
    none: tr("ไม่ใช้โทเคน", "No credential"),
  }[card.credential];
  const rows = [
    [tr("ผู้ส่ง", "Sender"), [card.sender ?? tr("ไม่ทราบเจ้าของ", "Unknown owner"), credential].join(" · ")],
    [tr("ผู้รับ", "Recipient"), card.recipient || tr("ยังไม่ระบุ ตรวจจากที่อยู่", "Not named. Check the address")],
    [tr("ปลายทาง", "Destination"), `${card.destination} · ${card.method} ${card.address}`],
    ...(card.approvedBy ? [[tr("ผู้อนุมัติ", "Approved by"), card.approvedBy]] : []),
  ];
  return <div className="grid min-w-0 gap-2 rounded-lg border border-border p-3 text-sm">
    <dl className="grid min-w-0 gap-1.5">
      {rows.map(([label, value]) => <div key={label} className="grid min-w-0 gap-x-3 sm:grid-cols-[6rem_minmax(0,1fr)]">
        <dt className="text-fg-2">{label}</dt><dd className="min-w-0 wrap-anywhere">{value}</dd>
      </div>)}
    </dl>
    <details>
      <summary className="cursor-pointer text-brand">{tr("คำขอที่ปกปิดข้อมูล", "Masked request")}</summary>
      <p className="mt-1 text-xs text-fg-2">{tr("ซ่อนเบอร์โทร อีเมล และค่าคงที่ แต่ไม่ซ่อนชื่อคน ปลายทางได้รับข้อมูลจริง",
        "Phone numbers, emails and fixed values are hidden here. Names are not. The destination receives the real content.")}</p>
      <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap text-xs wrap-anywhere">{JSON.stringify(card.payload, null, 2)}</pre>
    </details>
  </div>;
}
