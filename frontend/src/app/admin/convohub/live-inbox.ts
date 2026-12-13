import { useEffect, useState } from "react";
import { getWebsocketBaseUrl } from "@/lib/api";
import { isRow } from "@/lib/convohub-inbox";

/** Live Web Chat sessions from the admin monitor; without a team it covers every team the user operates. */
export function useLiveInbox(teamId?: number, enabled = true) {
  const [online, setOnline] = useState(false);
  const [revision, setRevision] = useState(0);
  const [counts, setCounts] = useState<Map<number, number>>(() => new Map());
  useEffect(() => {
    let socket: WebSocket;
    let reconnect: ReturnType<typeof setTimeout> | undefined;
    let debounce: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    let failures = 0;
    const changed = () => {
      if (!debounce) debounce = setTimeout(() => {
        debounce = undefined;
        setRevision(value => value + 1);
      }, 250);
    };
    const connect = () => {
      const token = localStorage.getItem("adminToken");
      if (!token || stopped || !enabled) return;
      const params = new URLSearchParams({ token });
      if (teamId !== undefined) params.set("team_agent_id", String(teamId));
      socket = new WebSocket(`${getWebsocketBaseUrl()}/admin/monitor?${params}`);
      socket.onopen = () => { failures = 0; };
      socket.onmessage = event => {
        try {
          const data: unknown = JSON.parse(event.data);
          if (isRow(data) && data.type === "sessions_list") {
            const active = new Map<number, number>();
            if (Array.isArray(data.sessions)) for (const session of data.sessions) {
              if (isRow(session) && session.channel_type === "web_widget" && typeof session.api_key_id === "number") {
                active.set(session.api_key_id, (active.get(session.api_key_id) ?? 0) + 1);
              }
            }
            setCounts(active);
            setOnline(true);
            changed();
          }
        } catch { /* Ignore frames outside the monitor protocol. */ }
      };
      socket.onclose = event => {
        if (stopped) return;
        setOnline(false);
        if (event.code === 1008) return;
        // Keep retrying through restarts and sleep, backing off to once a minute.
        failures += 1;
        reconnect = setTimeout(connect, Math.min(2500 * 2 ** (failures - 1), 60000));
      };
    };
    if (!enabled) return;
    const retryNow = () => {
      if (document.hidden || !reconnect || socket?.readyState === WebSocket.OPEN || socket?.readyState === WebSocket.CONNECTING) return;
      clearTimeout(reconnect);
      reconnect = undefined;
      connect();
    };
    connect();
    const reconcile = setInterval(changed, 10000);
    document.addEventListener("visibilitychange", retryNow);
    window.addEventListener("online", retryNow);
    return () => {
      document.removeEventListener("visibilitychange", retryNow);
      window.removeEventListener("online", retryNow);
      stopped = true;
      socket?.close();
      clearTimeout(reconnect);
      clearTimeout(debounce);
      clearInterval(reconcile);
    };
  }, [teamId, enabled]);
  return { online, revision, counts };
}
