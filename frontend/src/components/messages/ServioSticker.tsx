export const SERVIO_STICKERS = [
  { text: "👋✨", th: "สวัสดี", en: "Hello", colors: "bg-sky-100 text-sky-900" },
  { text: "🙏💛", th: "ขอบคุณ", en: "Thank you", colors: "bg-amber-100 text-amber-900" },
  { text: "👍⭐", th: "รับทราบ", en: "Got it", colors: "bg-emerald-100 text-emerald-900" },
  { text: "💚🌿", th: "ยินดีช่วย", en: "Happy to help", colors: "bg-teal-100 text-teal-900" },
];

export function findServioSticker(text: string) {
  return SERVIO_STICKERS.find(sticker => sticker.text === text.trim());
}

export function ServioSticker({ sticker, thai = true, compact = false }: {
  sticker: (typeof SERVIO_STICKERS)[number]; thai?: boolean; compact?: boolean;
}) {
  return <span role="img" aria-label={thai ? sticker.th : sticker.en}
    className={`inline-flex flex-col items-center justify-center gap-1 rounded-3xl font-bold ${sticker.colors} ${compact ? "px-2 py-1.5" : "min-w-28 px-4 py-3"}`}>
    <span aria-hidden className={compact ? "text-xl" : "text-4xl"}>{sticker.text}</span>
    <span aria-hidden className="text-xs">{thai ? sticker.th : sticker.en}</span>
  </span>;
}
