"use client";

import { useEffect, useState, useRef, useMemo } from "react";
import { useRouter } from "next/navigation";
import { Button } from "@/components/ui/Button";
import { Badge } from "@/components/ui/Badge";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { getApiBaseUrl, getWebsocketBaseUrl } from "@/lib/api";
import { useTeam } from "@/lib/team-context";
import { useAdminLocale } from "@/lib/admin-locale";
import { useLiveSessionAccess } from "@/lib/use-live-session-access";
import ReactMarkdown from "react-markdown";

function formatTimeAgo(timestamp: number) {
    const seconds = Math.floor((Date.now() - timestamp * 1000) / 1000);
    if (seconds < 60) return `${seconds}s ago`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    return `${Math.floor(hours / 24)}d ago`;
}

function renderMessageContent(content: unknown): string {
    if (typeof content === 'string') {
        return content;
    }

    if (Array.isArray(content)) {
        // If it's an array, extract text from each item
        return content.map(item => {
            if (typeof item === 'string') return item;
            if (item && typeof item === 'object' && item.text) return item.text;
            return '';
        }).filter(Boolean).join('\n');
    }

    if (typeof content === 'object' && content !== null) {
        // If it's an object with a 'text' property, use that
        if ("text" in content && typeof content.text === "string") {
            return content.text;
        }
        // Otherwise, stringify it (fallback)
        return JSON.stringify(content);
    }

    return String(content);
}

type Mode = "AI" | "MANUAL";
type RefusedAction = "admin_message" | "set_mode";
type Refusal = { action: RefusedAction; reasons: string[]; override: Mode | null };

const REFUSAL_TEXT: Record<string, [th: string, en: string]> = {
    held_by_other: ["ผู้ดูแลคนอื่นกำลังดูแลห้องนี้อยู่", "another operator is handling this room."],
    reply_busy: ["กำลังส่งคำตอบอยู่ ลองอีกครั้งในอีกสักครู่", "a reply is being sent. Try again in a moment."],
    not_manual: ["เปลี่ยนเป็นโหมด Manual ก่อนส่งข้อความ", "switch to Manual Mode before sending."],
    unavailable: ["ห้องนี้ไม่พร้อมให้ทำรายการนี้", "this action is not available for this conversation."],
    opted_out: ["ผู้เยี่ยมชมรายนี้ไม่รับข้อความแล้ว", "this visitor opted out of messages."],
};

function refusalText({ action, reasons }: Refusal, th: boolean) {
    const reason = reasons.find(item => item in REFUSAL_TEXT);
    const [thai, english] = reason ? REFUSAL_TEXT[reason]
        : ["ข้อความนี้ส่งในบทสนทนานี้ไม่ได้", "this message is not allowed for this conversation."];
    if (action === "set_mode") return th ? `ยังไม่ได้เปลี่ยนโหมด: ${thai}` : `Mode not changed: ${english}`;
    return th ? `ยังไม่ได้ส่ง: ${thai}` : `Not sent: ${english}`;
}

type LiveMessage = { content: unknown; timestamp: number; role: string; agent_name?: string };

interface Session {
    session_id: string;
    start_time: number;
    last_message_time: number;
    mode: Mode;
    source: "text_widget" | "voice_widget" | "phone";
    last_message_preview: string;
    messages: LiveMessage[];
    intent_group?: string;
    intent_color?: string;
    team_agent_id?: number | null;
    team_agent_name?: string | null;
    channel_type?: string | null;
}

export default function MonitorPage() {
    const allowed = useLiveSessionAccess();
    const router = useRouter();
    const { copy } = useAdminLocale();
    useEffect(() => {
        if (allowed === false) router.replace("/admin/convohub");
    }, [allowed, router]);
    if (!allowed) return null;
    return <div className="space-y-4">
        <h1 className="text-2xl font-semibold">{copy.liveSessions}</h1>
        <LiveSessions />
    </div>;
}

function LiveSessions() {
    const { selectedTeamId, selectedTeam, loading: teamsLoading } = useTeam();
    const [sessions, setSessions] = useState<Session[]>([]);
    const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
    const [messages, setMessages] = useState<LiveMessage[]>([]);
    const { locale } = useAdminLocale();
    const th = locale === "th";
    const [mode, setMode] = useState<Mode>("AI");
    const [inputMessage, setInputMessage] = useState("");
    const [pending, setPending] = useState(false);
    const [refused, setRefused] = useState<Refusal | null>(null);
    const [isConnected, setIsConnected] = useState(false);
    const apiBaseUrl = getApiBaseUrl();
    const websocketBase = getWebsocketBaseUrl();

    const wsRef = useRef<WebSocket | null>(null);
    const messagesEndRef = useRef<HTMLDivElement>(null);

    // Poll for active sessions
    useEffect(() => {
        if (teamsLoading) return;

        const fetchSessions = async () => {
            try {
                const token = localStorage.getItem("adminToken");
                const params = selectedTeamId ? `?team_agent_id=${selectedTeamId}` : "";
                const res = await fetch(`${apiBaseUrl}/api/admin/sessions${params}`, {
                    headers: {
                        "Authorization": `Bearer ${token}`
                    }
                });
                if (res.ok) {
                    const data = await res.json();
                    setSessions(data);
                }
            } catch (error) {
                console.error("Failed to fetch sessions", error);
            }
        };

        fetchSessions();
        const interval = setInterval(fetchSessions, 5000);
        return () => clearInterval(interval);
    }, [apiBaseUrl, selectedTeamId, teamsLoading]);

    useEffect(() => {
        if (selectedSessionId && !sessions.some((session) => session.session_id === selectedSessionId)) {
            setSelectedSessionId(null);
            setMessages([]);
            setIsConnected(false);
        }
    }, [selectedSessionId, sessions]);

    // Group sessions by team
    const sessionsByTeam = useMemo(() => {
        const groups: Record<string, Session[]> = {};
        for (const s of sessions) {
            const key = s.team_agent_name || "Unknown Team";
            if (!groups[key]) groups[key] = [];
            groups[key].push(s);
        }
        return groups;
    }, [sessions]);

    const sessionList = useRef(sessions);
    useEffect(() => { sessionList.current = sessions; }, [sessions]);

    // Connect to WebSocket when a session is selected
    useEffect(() => {
        if (!selectedSessionId) return;

        // Close existing connection
        if (wsRef.current) {
            wsRef.current.close();
        }

        const token = localStorage.getItem("adminToken");
        const params = new URLSearchParams({
            session_id: selectedSessionId,
            token: token || "",
        });
        if (selectedTeamId) params.set("team_agent_id", String(selectedTeamId));
        const wsUrl = `${websocketBase}/admin/monitor?${params}`;
        const ws = new WebSocket(wsUrl);
        setPending(false);
        setRefused(null);

        ws.onopen = () => {
            setIsConnected(true);
            console.log("Connected to monitor WS");
        };

        ws.onmessage = (event) => {
            const data = JSON.parse(event.data);
            if (data.type === "history") {
                setMessages(data.messages);
                // Also update mode if available in session list (or we should fetch it)
                const session = sessionList.current.find(s => s.session_id === selectedSessionId);
                if (session) setMode(session.mode);
            } else if (data.type === "new_message") {
                setMessages(prev => [...prev, data.message]);
            } else if (data.type === "admin_message.refused" && data.session_id === selectedSessionId) {
                setRefused({ action: "admin_message", reasons: data.reasons ?? [],
                    override: data.alternatives?.includes("take_over") ? "MANUAL" : null });
                setInputMessage(current => current || data.content);
            } else if (data.type === "set_mode.refused" && data.session_id === selectedSessionId) {
                setRefused({ action: "set_mode", reasons: data.reasons ?? [],
                    override: data.alternatives?.includes("take_over") ? data.mode : null });
            } else if (data.type === "set_mode.pending" && data.session_id === selectedSessionId) {
                setPending(true);
            } else if (data.type === "mode_update") {
                setPending(false);
                setRefused(null);
                setMode(data.mode);
                // Update session list too
                setSessions(prev => prev.map(s => s.session_id === selectedSessionId ? { ...s, mode: data.mode } : s));
            }
        };

        ws.onclose = () => {
            if (wsRef.current !== ws) return;
            setPending(false);
            setIsConnected(false);
        };

        wsRef.current = ws;

        return () => {
            ws.close();
        };
    }, [selectedSessionId, selectedTeamId, websocketBase]);

    // Scroll to bottom
    useEffect(() => {
        messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }, [messages]);

    const handleSendMessage = () => {
        if (!inputMessage.trim() || !wsRef.current || mode !== "MANUAL") return;
        setRefused(null);

        wsRef.current.send(JSON.stringify({
            type: "admin_message",
            session_id: selectedSessionId,
            content: inputMessage
        }));
        setInputMessage("");
    };

    const changeMode = (newMode: Mode, force = false) => {
        if (!wsRef.current) return;
        setRefused(null);
        wsRef.current.send(JSON.stringify({
            type: "set_mode",
            session_id: selectedSessionId,
            mode: newMode,
            ...(force && { force: true }),
        }));
    };

    const override = refused?.override ?? null;

    return (
        <div className="h-[calc(100vh-6rem)] flex gap-6">
            {/* Session List */}
            <div className="w-1/3 bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 overflow-hidden flex flex-col">
                <div className="p-4 border-b border-gray-200 dark:border-gray-700">
                    <div className="flex items-center justify-between">
                        <h2 className="font-semibold text-gray-900 dark:text-white">
                            Active Sessions ({sessions.length})
                        </h2>
                        {selectedTeam && (
                            <Badge variant="brand">{selectedTeam.name}</Badge>
                        )}
                    </div>
                </div>
                <div className="flex-1 overflow-y-auto p-2 space-y-2">
                    {Object.entries(sessionsByTeam).map(([teamName, teamSessions]) => (
                        <div key={teamName}>
                            {/* Team group header */}
                            {!selectedTeamId && Object.keys(sessionsByTeam).length > 1 && (
                                <div className="px-2 py-1.5 text-xs font-semibold text-blue-700 dark:text-blue-400 bg-blue-50 dark:bg-blue-900/20 rounded-md mb-1 flex items-center gap-2">
                                    <span className="w-1.5 h-1.5 rounded-full bg-blue-500"></span>
                                    {teamName}
                                    <span className="text-gray-400 font-normal">({teamSessions.length})</span>
                                </div>
                            )}
                            {teamSessions.map(session => (
                                <button
                                    key={session.session_id}
                                    onClick={() => setSelectedSessionId(session.session_id)}
                                    className={`w-full text-left p-3 rounded-lg border transition-all mb-1 ${selectedSessionId === session.session_id
                                        ? "border-blue-500 bg-blue-50 dark:bg-blue-900/20"
                                        : "border-gray-200 dark:border-gray-700 hover:bg-gray-50 dark:hover:bg-gray-700"
                                        }`}
                                >
                                    <div className="flex justify-between items-start mb-1">
                                        <span className="font-medium text-sm text-gray-900 dark:text-white truncate">
                                            {session.session_id.substring(0, 8)}...
                                        </span>
                                        <div className="flex gap-1">
                                            {session.intent_group && (
                                                <span
                                                    className="text-[10px] px-2 py-0.5 rounded-full text-white font-medium truncate max-w-[80px]"
                                                    style={{ backgroundColor: session.intent_color || '#999' }}
                                                    title={session.intent_group}
                                                >
                                                    {session.intent_group}
                                                </span>
                                            )}
                                            <StatusBadge status={session.mode} variant={session.mode === "MANUAL" ? "warning" : "success"}/>
                                        </div>
                                    </div>
                                    <div className="flex items-center gap-2 mb-2">
                                        {session.source === "phone" && (
                                            <span title="Phone Call" className="text-gray-600 dark:text-gray-400">📞</span>
                                        )}
                                        {session.source === "voice_widget" && (
                                            <span title="Voice Chat" className="text-gray-600 dark:text-gray-400">🎙️</span>
                                        )}
                                        {session.source === "text_widget" && (
                                            <span title="Text Chat" className="text-gray-600 dark:text-gray-400">💬</span>
                                        )}
                                        <span className="text-[10px] text-gray-500 uppercase font-bold">
                                            {session.source.replace('_', ' ')}
                                        </span>
                                        {session.channel_type && (
                                            <span className="text-[10px] text-blue-500">{session.channel_type}</span>
                                        )}
                                    </div>
                                    <p className="text-xs text-gray-500 dark:text-gray-400 truncate mb-1">
                                        {session.last_message_preview || "No messages yet"}
                                    </p>
                                    <p className="text-[10px] text-gray-400">
                                        Started {formatTimeAgo(session.start_time)}
                                    </p>
                                </button>
                            ))}
                        </div>
                    ))}
                    {sessions.length === 0 && (
                        <div className="text-center py-8 text-gray-500 dark:text-gray-400 text-sm">
                            No active sessions
                        </div>
                    )}
                </div>
            </div>

            {/* Chat View */}
            <div className="flex-1 bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 overflow-hidden flex flex-col">
                {selectedSessionId ? (
                    <>
                        {/* Header */}
                        <div className="p-4 border-b border-gray-200 dark:border-gray-700 flex justify-between items-center bg-gray-50 dark:bg-gray-900/50">
                            <div>
                                <h2 className="font-semibold text-gray-900 dark:text-white">
                                    Session: {selectedSessionId}
                                </h2>
                                <p className="text-xs text-gray-500">
                                    {isConnected ? "Connected" : "Connecting..."}
                                </p>
                            </div>
                            <div className="flex flex-wrap items-center gap-3">
                                <div className={`text-sm font-medium ${mode === "MANUAL" ? "text-yellow-600" : "text-green-600"}`}>
                                    Current: {mode} Mode
                                </div>
                                <Button
                                    variant={mode === "AI" ? "outline" : "primary"}
                                    disabled={pending}
                                    onClick={() => changeMode(mode === "AI" ? "MANUAL" : "AI")}
                                    className={mode === "AI" ? "border-yellow-500 text-yellow-600 hover:bg-yellow-50" : "bg-green-600 hover:bg-green-700"}
                                >
                                    {pending ? (th ? "รอ AI ตอบเสร็จ" : "Waiting for AI reply") : mode === "AI" ? "Switch to Manual Mode" : "Switch to AI Mode"}
                                </Button>
                            </div>
                        </div>

                        {/* Messages */}
                        <div className="flex-1 overflow-y-auto p-4 space-y-4 bg-gray-50/50 dark:bg-gray-900/50">
                            {messages.map((msg, idx) => (
                                <div key={idx} className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}>
                                    <div className={`max-w-[85%] wrap-anywhere p-3 rounded-lg ${msg.role === "user"
                                        ? "bg-blue-600 text-white rounded-br-none"
                                        : "bg-white dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-bl-none shadow-sm"
                                        }`}>
                                        <div className={`text-sm prose prose-sm max-w-none ${msg.role === "user" ? "prose-invert" : "dark:prose-invert"}`}>
                                            <ReactMarkdown>{renderMessageContent(msg.content)}</ReactMarkdown>
                                        </div>
                                        <span className={`text-[10px] mt-1 block ${msg.role === "user" ? "text-blue-100" : "text-gray-400"}`}>
                                            {msg.role === "user" ? "You" : msg.agent_name || "Assistant"} • {new Date(msg.timestamp * 1000).toLocaleTimeString()}
                                        </span>
                                    </div>
                                </div>
                            ))}
                            <div ref={messagesEndRef} />
                        </div>

                        {/* Input Area */}
                        <div className="p-4 border-t border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800">
                            {refused && <div role="alert" className="mb-2 flex flex-wrap items-center gap-2 text-sm text-red-600 dark:text-red-400">
                                <span>{refusalText(refused, th)}</span>
                                {override && <Button size="sm" variant="outline" onClick={() => changeMode(override, true)}>
                                    {override === "MANUAL" ? (th ? "รับช่วงดูแลห้องนี้" : "Take over this room")
                                        : (th ? "ให้ AI ตอบแทน" : "Return to AI anyway")}
                                </Button>}
                            </div>}
                            {mode === "MANUAL" ? (
                                <form
                                    onSubmit={(e) => {
                                        e.preventDefault();
                                        handleSendMessage();
                                    }}
                                    className="flex gap-2"
                                >
                                    <input
                                        type="text"
                                        value={inputMessage}
                                        onChange={(e) => setInputMessage(e.target.value)}
                                        placeholder="Type a message to the user..."
                                        className="flex-1 p-2 border border-gray-300 dark:border-gray-600 rounded-lg bg-gray-50 dark:bg-gray-900 focus:outline-none focus:ring-2 focus:ring-blue-500"
                                    />
                                    <Button type="submit" disabled={!inputMessage.trim()}>
                                        Send
                                    </Button>
                                </form>
                            ) : (
                                <div className="text-center text-sm text-gray-500 dark:text-gray-400 py-2 bg-gray-50 dark:bg-gray-900 rounded-lg border border-dashed border-gray-300 dark:border-gray-700">
                                    Switch to Manual Mode to send messages
                                </div>
                            )}
                        </div>
                    </>
                ) : (
                    <div className="flex-1 flex items-center justify-center text-gray-500 dark:text-gray-400">
                        Select a session to monitor
                    </div>
                )}
            </div>
        </div >
    );
}
