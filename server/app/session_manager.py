import asyncio
from typing import Dict, List, Optional, Any
from fastapi import WebSocket
from pydantic import BaseModel, Field
import time
import uuid

class SessionInfo(BaseModel):
    session_id: str
    start_time: float
    last_message_time: float
    mode: str = "AI"  # "AI" or "MANUAL"
    source: str = "text_widget"  # "text_widget", "voice_widget", or "phone"
    last_message_preview: str = ""
    messages: List[Dict] = []
    intent_group: Optional[str] = None
    intent_color: Optional[str] = None
    team_agent_id: Optional[int] = None
    team_agent_name: Optional[str] = None
    channel_type: Optional[str] = None  # "web_widget", "line", "facebook", "phone"
    channel_user_id: Optional[str] = None
    api_key_id: Optional[int] = None
    operator_username: Optional[str] = None
    # The monitor socket whose claim holds the room; None when the hold came from the ConvoHub inbox.
    operator_socket: Optional[int] = Field(default=None, exclude=True)
    pending_socket: Optional[int] = Field(default=None, exclude=True)
    pending_operator: Optional[str] = Field(default=None, exclude=True)
    response_in_progress: bool = False
    background_responses: int = 0
    operator_reply_in_progress: bool = False

    @property
    def reply_busy(self) -> bool:
        return self.response_in_progress or self.background_responses > 0 or self.operator_reply_in_progress

class SessionManager:
    def __init__(self):
        # Map session_id -> SessionInfo
        self.sessions: Dict[str, SessionInfo] = {}
        # Map session_id -> User WebSocket
        self.active_connections: Dict[str, WebSocket] = {}
        # Map session_id -> WebsocketHelper
        self.active_helpers: Dict[str, Any] = {}
        # Map session_id -> List[Admin WebSocket]
        self.admin_connections: Dict[str, List[WebSocket]] = {}
        # Dashboard admin websockets (viewing all sessions, no specific session_id)
        self.dashboard_admins: List[WebSocket] = []
        # Map admin websocket -> allowed team filter context.
        # None means all teams (super admin or legacy fallback).
        self.admin_team_context: Dict[int, Optional[set[int]]] = {}
        # Map session monitor websocket -> (username, session_id).
        self.monitor_users: Dict[int, tuple[str, str]] = {}

    async def connect(
        self,
        websocket: WebSocket,
        session_id: str,
        source: str = "text_widget",
        team_agent_id: Optional[int] = None,
        team_agent_name: Optional[str] = None,
        channel_type: Optional[str] = None,
        channel_user_id: Optional[str] = None,
        api_key_id: Optional[int] = None,
    ):
        await websocket.accept()
        self.active_connections[session_id] = websocket
        if session_id not in self.sessions:
            self.sessions[session_id] = SessionInfo(
                session_id=session_id,
                start_time=time.time(),
                last_message_time=time.time(),
                source=source,
                team_agent_id=team_agent_id,
                team_agent_name=team_agent_name,
                channel_type=channel_type,
                channel_user_id=channel_user_id,
                api_key_id=api_key_id,
            )
        # Notify admins of new session
        await self.broadcast_sessions_list()

    def register_helper(self, session_id: str, helper: Any):
        self.active_helpers[session_id] = helper

    def disconnect(self, session_id: str):
        if session_id in self.active_connections:
            del self.active_connections[session_id]
        if session_id in self.active_helpers:
            del self.active_helpers[session_id]
        if session_id in self.sessions:
            session = self.sessions[session_id]
            if session.operator_username and session.channel_type == "web_widget" and session.api_key_id:
                self.set_mode(session_id, "AI")
            del self.sessions[session_id]
        # Notify admins of session removal
        asyncio.create_task(self.broadcast_sessions_list())

    async def connect_admin(
        self,
        websocket: WebSocket,
        session_id: Optional[str] = None,
        team_agent_id: Optional[int] = None,
        allowed_team_ids: Optional[List[int]] = None,
        username: Optional[str] = None,
    ):
        await websocket.accept()
        if team_agent_id is not None:
            self.admin_team_context[id(websocket)] = {team_agent_id}
        elif allowed_team_ids is not None:
            self.admin_team_context[id(websocket)] = set(allowed_team_ids)
        else:
            self.admin_team_context[id(websocket)] = None
        if session_id:
            if username:
                self.monitor_users[id(websocket)] = (username, session_id)
            # Admin monitoring specific session
            if session_id not in self.admin_connections:
                self.admin_connections[session_id] = []

            # Force single connection per session to prevent duplicates
            self.admin_connections[session_id] = [websocket]
            # Send initial history if available
            if session_id in self.sessions:
                await websocket.send_json({
                    "type": "history",
                    "messages": self.sessions[session_id].messages
                })
        else:
            # Admin viewing dashboard (all sessions)
            if websocket not in self.dashboard_admins:
                self.dashboard_admins.append(websocket)
            # Send initial session list
            await self.broadcast_sessions_list()

    def disconnect_admin(self, websocket: WebSocket, session_id: Optional[str] = None):
        if session_id and session_id in self.admin_connections:
            if websocket in self.admin_connections[session_id]:
                self.admin_connections[session_id].remove(websocket)
        if websocket in self.dashboard_admins:
            self.dashboard_admins.remove(websocket)
        self.admin_team_context.pop(id(websocket), None)
        self.monitor_users.pop(id(websocket), None)
        session = self.sessions.get(session_id) if session_id else None
        if session and session.pending_socket == id(websocket):
            session.pending_operator = session.pending_socket = None
        if session is None or session.operator_socket != id(websocket):
            return
        holder = (session.operator_username, session_id)
        other = next((key for key, entry in self.monitor_users.items() if entry == holder), None)
        if other is not None:
            session.operator_socket = other
        elif not session.reply_busy:
            # Released as the inbox releases: the room stays MANUAL with no holder, so AI does not resume unasked.
            self.set_mode(session_id, "MANUAL")
        else:
            # Mid-reply the hold stays (a team admin can force-release it), but no longer points at the closed socket,
            # whose id a later socket could reuse.
            session.operator_socket = None

    async def update_session(self, session_id: str, message: Dict, is_user: bool = True):
        if session_id in self.sessions:
            session = self.sessions[session_id]
            session.last_message_time = time.time()
            content = message.get("content", "")
            if isinstance(content, str):
                session.last_message_preview = content[:50]
            
            # Append to history
            msg_entry = {
                "role": "user" if is_user else "assistant",
                "content": content,
                "timestamp": time.time()
            }
            session.messages.append(msg_entry)
            
            # Broadcast to monitoring admins
            if session_id in self.admin_connections:
                for admin_ws in self.admin_connections[session_id]:
                    try:
                        await admin_ws.send_json({
                            "type": "new_message",
                            "message": msg_entry
                        })
                    except:
                        pass # Handle disconnects

            # Update dashboard
            await self.broadcast_sessions_list()

    async def broadcast_sessions_list(self):
        """Send session list summary to all dashboard admin websockets."""
        stale = []
        for admin_ws in self.dashboard_admins:
            try:
                allowed_team_ids = self.admin_team_context.get(id(admin_ws))
                # Send all sessions as a summary list (without full message history)
                session_list = []
                for s in self.sessions.values():
                    if allowed_team_ids is not None and s.team_agent_id not in allowed_team_ids:
                        continue
                    session_list.append({
                        "session_id": s.session_id,
                        "start_time": s.start_time,
                        "last_message_time": s.last_message_time,
                        "mode": s.mode,
                        "source": s.source,
                        "last_message_preview": s.last_message_preview,
                        "intent_group": s.intent_group,
                        "intent_color": s.intent_color,
                        "team_agent_id": s.team_agent_id,
                        "team_agent_name": s.team_agent_name,
                        "channel_type": s.channel_type,
                        "api_key_id": s.api_key_id,
                    })
                await admin_ws.send_json({
                    "type": "sessions_list",
                    "sessions": session_list,
                })
            except Exception:
                stale.append(admin_ws)
        for ws in stale:
            if ws in self.dashboard_admins:
                self.dashboard_admins.remove(ws)
            self.admin_team_context.pop(id(ws), None)

    def get_all_sessions(self, team_agent_id: Optional[int] = None) -> List[SessionInfo]:
        sessions = list(self.sessions.values())
        if team_agent_id is not None:
            sessions = [session for session in sessions if session.team_agent_id == team_agent_id]
        return sessions

    def set_mode(self, session_id: str, mode: str, *, operator: str | None = None, via: WebSocket | None = None, record_incident: bool = True):
        if session_id in self.sessions:
            session = self.sessions[session_id]
            session.pending_operator = session.pending_socket = None
            previous = session.operator_username
            session.mode = mode
            session.operator_username = operator if mode == "MANUAL" else None
            session.operator_socket = id(via) if session.operator_username and via else None
            if (record_incident and session.channel_type == "web_widget" and session.api_key_id
                    and session.operator_username != previous):
                from app.convoflow_incidents import web_mode
                try:
                    web_mode(session, session.operator_username)
                except Exception as exc:
                    import logging
                    logging.warning("Web Chat operator change failed (%s)", type(exc).__name__)
            # Notify admins
            asyncio.create_task(self.broadcast_mode_update(session_id, mode))

    async def broadcast_mode_update(self, session_id: str, mode: str):
        if session_id in self.admin_connections:
            for admin_ws in self.admin_connections[session_id]:
                try:
                    await admin_ws.send_json({
                        "type": "mode_update",
                        "mode": mode
                    })
                except:
                    pass
        await self.broadcast_sessions_list()

    async def update_session_intent(self, session_id: str, group: str, color: str):
        if session_id in self.sessions:
            self.sessions[session_id].intent_group = group
            self.sessions[session_id].intent_color = color
            # Broadcast update to dashboard (which uses sessions list)
            await self.broadcast_sessions_list()

    async def send_to_user(self, session_id: str, message: str):
        if session_id in self.active_helpers:
            helper = self.active_helpers[session_id]
            await helper.send_admin_message(message)
            # Also update our local history tracking
            await self.update_session(session_id, {"content": message}, is_user=False)

    def get_intent_statistics(self, team_agent_id: Optional[int] = None, team_ids: Optional[List[int]] = None,
                              include_unassigned: bool = False) -> dict:
        """Get real-time intent distribution statistics from active sessions"""
        sessions = self.get_all_sessions(team_agent_id=team_agent_id)
        if team_ids is not None:
            sessions = [session for session in sessions if session.team_agent_id in team_ids
                        or (include_unassigned and session.team_agent_id is None)]
        stats = {
            "total_active_sessions": len(sessions),
            "by_intent": {},
            "unclassified": 0,
            "timestamp": time.time()
        }

        # Count sessions by intent group
        for session_info in sessions:
            intent = session_info.intent_group
            if intent:
                stats["by_intent"][intent] = stats["by_intent"].get(intent, 0) + 1
            else:
                stats["unclassified"] += 1

        return stats

session_manager = SessionManager()
