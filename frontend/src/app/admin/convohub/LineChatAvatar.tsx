import { useEffect, useRef, useState, type ReactNode } from "react";
import Image from "next/image";
import { MessageCircle, UserRound, Users } from "lucide-react";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

export function LineChatAvatar({ path, group, size = 32 }: { path: string; group: boolean; size?: number }) {
  return <ProfileAvatar endpoint={path + "/avatar"} size={size} icon={group ? Users : MessageCircle} />;
}

function ProfileAvatar({ endpoint, size, icon: Icon, onName }: {
  endpoint?: string; size: number; icon: typeof UserRound; onName?: (name: string) => void;
}) {
  const element = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(false);
  const [url, setUrl] = useState("");
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    if (!endpoint) return;
    if (!element.current || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        setVisible(true);
        observer.disconnect();
      }
    });
    observer.observe(element.current);
    return () => observer.disconnect();
  }, [endpoint]);

  useEffect(() => {
    if (!visible || !endpoint) return;
    const controller = new AbortController();
    workflowRequest(endpoint, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted || !isRow(value)) return;
      if (typeof value.picture_url === "string") setUrl(value.picture_url);
      if (typeof value.display_name === "string") onName?.(value.display_name);
    }).catch(() => { /* Keep the chat icon when LINE has no usable profile. */ });
    return () => controller.abort();
  }, [endpoint, onName, visible]);

  return <span ref={element} aria-hidden="true" data-line-avatar={loaded ? "photo" : "icon"}
    className="relative grid shrink-0 place-items-center overflow-hidden rounded-full bg-emerald-100 text-emerald-900"
    style={{ width: size, height: size }}>
    {!loaded && <Icon size={Math.round(size * 0.53)} />}
    {url && <Image src={url} alt="" unoptimized width={size} height={size} referrerPolicy="no-referrer"
      className={`absolute inset-0 size-full object-cover ${loaded ? "" : "opacity-0"}`}
      onLoad={() => setLoaded(true)} onError={() => { setLoaded(false); setUrl(""); }} />}
  </span>;
}

export function LineMessageSender({ endpoint, fallbackName, continuation, children }: {
  endpoint?: string; fallbackName: string; continuation: boolean; children: ReactNode;
}) {
  const [name, setName] = useState("");
  return <>
    {continuation ? <span className="size-7 shrink-0" aria-hidden />
      : <ProfileAvatar endpoint={endpoint} size={28} icon={UserRound} onName={setName} />}
    <div className="flex min-w-0 max-w-[90%] flex-col items-start gap-1">
      {!continuation && <span className="break-words px-1 text-xs text-white [text-shadow:0_1px_1px_rgb(0_0_0/0.3)]">{name || fallbackName}</span>}
      {children}
    </div>
  </>;
}
