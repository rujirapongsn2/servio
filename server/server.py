from app.environment import load_environment
from app.log_setup import configure_logging

load_environment()
configure_logging()

import time
import re
from collections.abc import AsyncIterator
from logging import getLogger
from typing import Any, Dict
import uuid
import json
import base64
import audioop
import secrets


from agents import Runner, trace
from app.agent_execution import execution_scope, stream_agent, knowledge_context as build_knowledge_context
from agents.voice import (
    VoiceStreamEventAudio,
    VoiceWorkflowBase,
)
import numpy as np
from app.agent_config import get_runtime_starting_agent
from fastapi.concurrency import run_in_threadpool
from app.auth import get_current_user, decode_access_token
from app.utils import (
    WebsocketHelper,
    concat_audio_chunks,
    extract_audio_chunk,
    is_audio_complete,
    is_new_audio_chunk,
    is_new_text_message,
    is_sync_message,
    is_text_output,
    process_inputs,
)
from app.telephony_utils import TelephonyUtils, TwilioHelper
from app.session_manager import session_manager
from app.intent_service import intent_service
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, Request, Response, status, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer
import asyncio
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import os


from pathlib import Path
from app.voice_config import create_voice_pipeline, create_welcome_speech

app = FastAPI()

# Import and include admin and public routes
from app.admin_routes import router as admin_router, public_router
from app.convohub_inbox import finish_takeover, web_send_check
from app.omnichannel_policy import refusal
app.include_router(admin_router)
app.include_router(public_router)
from app.widget_theme_routes import admin_router as widget_theme_admin_router, public_router as widget_theme_public_router
app.include_router(widget_theme_admin_router)
app.include_router(widget_theme_public_router)
from app.local_image_rag import router as knowledge_image_router
app.include_router(knowledge_image_router)
from app.local_audio_rag import router as knowledge_audio_router
app.include_router(knowledge_audio_router)
from app.local_video_rag import router as knowledge_video_router
from app.video_attachments import router as video_attachment_router
app.include_router(knowledge_video_router)
app.include_router(video_attachment_router)
from app.provider_model_routes import router as provider_model_router
app.include_router(provider_model_router)

# Database initialization
from app.database import init_database

@app.on_event("startup")
async def startup_event():
    logger.info("Starting up server...")
    # Supervise separately even when the scheduler runs in another process or fails to start.
    if os.getenv("CONVOFLOW_MONITOR_ENABLED", "true").lower() == "true":
        from app.convoflow_monitor import monitor_loop
        app.state.convoflow_monitor = asyncio.create_task(monitor_loop())
    try:
        init_database()
        logger.info("Database initialized successfully")
        from app.knowledge_video import enabled
        from app.video_attachments import worker_loop
        if enabled():
            app.state.video_worker = asyncio.create_task(worker_loop())
        if os.getenv("CONVOFLOW_WORKER_ENABLED", "").lower() == "true":
            from app.convoflow_worker import worker_loop as convoflow_worker
            app.state.convoflow_worker = asyncio.create_task(convoflow_worker())
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")


@app.on_event("shutdown")
async def shutdown_workers():
    for name in ("video_worker", "convoflow_worker", "convoflow_monitor"):
        task = getattr(app.state, name, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


logger = getLogger(__name__)

# Configure CORS with environment variable support for production
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "").split(",") if os.getenv("ALLOWED_ORIGINS") else [
    "https://localhost",
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:3002",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    "http://127.0.0.1:3002",
]

# For development: allow all origins ONLY if explicitly in development mode
if os.getenv("ENVIRONMENT") == "development":
    # In development, be more permissive
    ALLOWED_ORIGINS = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
    expose_headers=["*"],
)


optional_bearer = HTTPBearer(auto_error=False)


@app.middleware("http")
async def enforce_admin_scope(request: Request, call_next):
    path = request.url.path
    auth_paths = {"/api/admin/auth/login", "/api/admin/auth/me", "/api/admin/auth/change-password"}
    # Read the token with the same HTTPBearer that get_current_user uses (the scheme is case-insensitive there),
    # so every header that authenticates a route is scoped here too.
    credentials = await optional_bearer(request) if path.startswith("/api/") and path not in auth_paths else None
    if credentials:
        try:
            payload = decode_access_token(credentials.credentials)
            username = payload.get("sub")
        except Exception:
            username = None
        if username:
            from app import database as _db
            from app.convohub_registry import workspace_account, workspace_only_request
            scoped = payload.get("is_workspace_only") is True or await run_in_threadpool(workspace_account, username)
            operator_route = (
                request.method == "GET" and path in {"/api/admin/team-agents", "/api/admin/convohub/registry/team-sources"}
                or re.match(r"^/api/admin/team-agents/[0-9]+/convohub/channels(?:/|$)", path)
            )
            if scoped or (path.startswith("/api/admin") and not operator_route
                          and await run_in_threadpool(_db.is_operator_only_user, username)):
                workspace_route = path == "/api/admin/workspaces" or path.startswith("/api/admin/workspaces/")
                registry_list = path == "/api/admin/convohub/registry" and request.method == "GET"
                standalone_line = re.match(r"/api/admin/convohub/registry/[0-9]+/line/", path)
                registry_edit = request.method in {"PATCH", "DELETE"} and re.fullmatch(
                    r"/api/admin/convohub/registry/[0-9]+", path,
                )
                convoflow_route = path.startswith("/api/admin/convoflow/")
                if workspace_route or registry_list or standalone_line or registry_edit or convoflow_route:
                    context = workspace_only_request.set(True)
                    try:
                        return await call_next(request)
                    finally:
                        workspace_only_request.reset(context)
                return JSONResponse(status_code=403, content={"detail": "This account cannot access this resource"})
    return await call_next(request)

# Serve Softnix.png placed at repo root via a simple static endpoint
@app.get("/assets/Softnix.png")
def softnix_logo_png():
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    path = os.path.join(root_dir, "Softnix.png")
    if os.path.exists(path):
        return FileResponse(path)
    return HTMLResponse("Softnix.png not found", status_code=404)

@app.get("/api/health")
async def health_check():
    return {"status": "healthy"}

class Workflow(VoiceWorkflowBase):
    def __init__(self, connection: WebsocketHelper, session_id: str):
        self.connection = connection
        self.session_id = session_id

    async def run(self, input_text: str, *, knowledge_context: str | None = None, knowledge_context_kind: str = "product", video_presentation: tuple[str, dict] | None = None) -> AsyncIterator[str]:
        conversation_history, latest_agent = await self.connection.show_user_input(
            input_text
        )
        
        # Update session manager with user message
        await session_manager.update_session(self.session_id, {"content": input_text}, is_user=True)

        # Check for Manual Mode
        session = session_manager.sessions.get(self.session_id)
        if session and (session.mode == "MANUAL" or session.pending_operator):
            # In manual mode, we don't run the agent. 
            # The admin will respond via a separate channel (WebSocket).
            # We might want to send a "typing" indicator or just nothing.
            return

        if session:
            session.response_in_progress = True
        try:
            evidence = build_knowledge_context(knowledge_context, knowledge_context_kind)
            with execution_scope(latest_agent, getattr(self.connection, 'check_access', None)):
                output = stream_agent(
                    latest_agent,
                    conversation_history + ([evidence] if evidence else []),
                )

                async for event in output.stream_events():
                    await self.connection.handle_new_item(event)

                    if is_text_output(event):
                        yield event.data.delta  # type: ignore

                await self.connection.text_output_complete(output, is_done=True, knowledge_context=evidence,
                                                           video_presentation=video_presentation)
        except Exception:
            logger.exception("Agent run failed for session %s", self.session_id)
            error_message = (
                "ขออภัย ระบบตัวแทนของทีมนี้ขัดข้องชั่วคราว "
                "กรุณาลองใหม่อีกครั้ง หรือให้ผู้ดูแลตรวจสอบการตั้งค่า agent และ tools"
            )
            await self.connection.send_assistant_message(error_message, agent_name="servio:ai_failed")
            await session_manager.update_session(self.session_id, {"content": error_message}, is_user=False)
            return
        finally:
            if session:
                session.response_in_progress = False
                finish_takeover(session)
        
        # Update session manager with agent response (full response is in connection.partial_response or we can capture it here)
        # Actually connection.text_output_complete clears partial_response.
        # We can get the last message from history.
        if self.connection.history and self.connection.history[-1]["role"] == "assistant":
             await session_manager.update_session(self.session_id, {"content": self.connection.history[-1]["content"]}, is_user=False)
             
             # Trigger Real-Time Intent Analysis (Fire and Forget)
             asyncio.create_task(intent_service.analyze_and_update(self.session_id, self.connection.history))


async def respond(workflow: Workflow, connection: WebsocketHelper, session_id: str, user_input: str, *, speak=False):
    """Streams the AI answer and, when asked, speaks it.

    An Inbox takeover waits until the last stream finishes. A spoken answer keeps the room busy until its audio is sent.
    """
    live = session_manager.sessions.get(session_id)
    # A room already with staff gets no AI answer, so nothing is spoken and staff replies are not held up.
    holding = speak and live is not None and live.mode != "MANUAL" and not live.pending_operator
    if holding:
        live.background_responses += 1
    try:
        async for new_output_tokens in workflow.run(user_input):
            await connection.stream_response(new_output_tokens, is_text=True)
        if speak and (live is None or holding):
            from app.chat_media import speech
            import io, wave
            spoken = await speech(str(connection.history[-1].get('content', '')))
            with wave.open(io.BytesIO(spoken)) as wav:
                await connection.send_audio_chunk(VoiceStreamEventAudio(data=np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)))
    finally:
        if holding:
            live.background_responses -= 1
            finish_takeover(live)


# In-memory store for pending stream tokens
# Format: {token: timestamp}
PENDING_STREAM_TOKENS: Dict[str, float] = {}
STREAM_TOKEN_EXPIRY = 60  # Token valid for 60 seconds



@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, api_key: str = Query(None)):
    # Validate API key before accepting connection
    from app import database

    if not api_key:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "API key is required"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Extract Origin header for domain validation
    origin = websocket.headers.get("origin") or websocket.headers.get("Origin")

    api_key_data = database.validate_api_key(api_key, origin=origin)
    if not api_key_data:
        await websocket.accept()
        error_message = "Invalid or expired API key"
        if origin:
            error_message += f" or unauthorized origin: {origin}"
        await websocket.send_json({"type": "error", "message": error_message})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Increment usage count for this API key
    database.increment_api_key_usage(api_key)

    # Extract team context from API key
    voice_response_enabled = api_key_data.get("voice_response_enabled", True)
    team_agent_id = api_key_data.get("team_agent_id")
    channel_type = api_key_data.get("channel_type", "web_widget")

    # Resolve team name
    team_agent_name = None
    if team_agent_id:
        team = database.get_team_agent_by_id(team_agent_id)
        if team:
            team_agent_name = team["name"]

    session_id = str(uuid.uuid4())
    await session_manager.connect(
        websocket, session_id,
        source="text_widget",
        team_agent_id=team_agent_id,
        team_agent_name=team_agent_name,
        channel_type=channel_type,
        api_key_id=api_key_data.get("id"),
    )

    from app.knowledge_image_search import assigned_bundles, ImageSearchRequest, KnowledgeInquiryRequest, resolve_inquiry
    from pydantic import ValidationError

    from app.video_attachments import issue_upload_grant
    video_grant = await asyncio.to_thread(issue_upload_grant, session_id, team_agent_id, api_key_data.get("id"), origin)
    await websocket.send_json({
        "type": "session.config",
        "video_upload_token": video_grant,
        "knowledge_video_enabled": video_grant is not None,
        "voice_response_enabled": voice_response_enabled,
        "knowledge_image_search_enabled": bool(await asyncio.to_thread(assigned_bundles, team_agent_id)),
    })

    try:
        with trace("Voice Agent Chat", disabled=True):
            # Compose a fresh coordinator agent scoped to the API key's team
            dynamic_starting_agent = get_runtime_starting_agent(team_agent_id)
            connection = WebsocketHelper(
                websocket, [], dynamic_starting_agent, session_id, voice_response_enabled,
                team_agent_id=team_agent_id,
                channel_type=channel_type,
                api_key_id=api_key_data.get("id"),
            )
            def authorize_channel():
                current = database.validate_api_key(api_key, origin)
                if not current or current.get('team_agent_id') != team_agent_id:
                    raise HTTPException(403, 'Channel access changed')
                check = getattr(connection.latest_agent, '_servio_check', None)
                if check:
                    check()
            connection.check_access = authorize_channel
            session_manager.register_helper(session_id, connection)
            audio_buffer = []

            workflow = Workflow(connection, session_id)
            image_search_task = None

            def start_image_search(request, generation, surface_id=None):
                live = session_manager.sessions.get(session_id)
                if live:
                    live.background_responses += 1
                task = asyncio.create_task(connection.search_knowledge_image(request, generation, surface_id))
                if live:
                    def finished(_):
                        live.background_responses -= 1
                        finish_takeover(live)
                    task.add_done_callback(finished)
                return task

            while True:
                try:
                    message = await websocket.receive_json()
                except WebSocketDisconnect:
                    print("Client disconnected")
                    break
                current_key = database.validate_api_key(api_key, origin)
                if not current_key or current_key.get('team_agent_id') != team_agent_id:
                    await websocket.send_json({'type': 'error', 'message': 'Channel access changed'})
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    break

                if image_search_task is not None and not image_search_task.done() and message.get("type") != "knowledge.image.search":
                    resetting = message.get("type") == "history.update" and (not message.get("inputs") or message.get("reset_agent") is True)
                    if not resetting:
                        await websocket.send_json({"type": "product.action.error", "message": "กำลังค้นหารูปภาพ กรุณารอสักครู่"})
                        continue

                if message.get("type") == "knowledge.image.search":
                    request_id = message.get("request_id")
                    request_id = request_id if isinstance(request_id, str) and len(request_id) <= 64 else None
                    if image_search_task is not None and not image_search_task.done():
                        await websocket.send_json({"type": "knowledge.image.error", "request_id": request_id, "code": "busy",
                            "message": "กำลังค้นหารูปภาพ กรุณารอสักครู่", "retryable": True})
                        continue
                    try:
                        request = ImageSearchRequest.model_validate(message)
                    except ValidationError:
                        await websocket.send_json({"type": "knowledge.image.error", "request_id": request_id, "code": "invalid_image",
                            "message": "ใช้รูป JPG หรือ PNG ขนาดไม่เกิน 10 MB และข้อความไม่เกิน 2,000 ตัวอักษร", "retryable": False})
                        continue
                    try:
                        generation = connection.image_search_session.begin(request.request_id)
                    except ValueError:
                        await websocket.send_json({"type": "knowledge.image.error", "request_id": request_id, "code": "duplicate_request",
                            "message": "ได้รับคำขอนี้แล้ว กรุณาค้นหาใหม่", "retryable": False})
                        continue
                    image_search_task = start_image_search(request, generation)
                elif message.get("type") == "a2ui.capabilities":
                    from app.a2ui_discovery import CATALOG_ID, enabled_for_team
                    capabilities = message.get("a2uiClientCapabilities", {})
                    supported = capabilities.get("supportedCatalogIds") if isinstance(capabilities, dict) else None
                    from app.a2ui_answers import CATALOG_ID as ANSWER_CATALOG_ID
                    negotiated = isinstance(supported, list) and len(supported) <= 10
                    eligible = await asyncio.to_thread(enabled_for_team, team_agent_id) if negotiated else False
                    connection.discovery.enabled = bool(eligible and CATALOG_ID in supported)
                    connection.answers.enabled = bool(eligible and ANSWER_CATALOG_ID in supported)
                elif message.get("type") == "a2ui.action":
                    from app.a2ui_discovery import ActionRequest
                    try:
                        action_request = ActionRequest.model_validate(message)
                        action = action_request.action
                        original = connection.discovery.require(action.surfaceId)
                        session = session_manager.sessions.get(session_id)
                        if session and (session.mode == "MANUAL" or session.pending_operator):
                            raise ValueError("Manual mode")
                        generation = connection.image_search_session.begin(action_request.request_id)
                        if action.name == "discovery.refine":
                            request = original.model_copy(update={"request_id": action_request.request_id, "refinement": action.context})
                            image_search_task = start_image_search(request, generation, action.surfaceId)
                            continue
                        inquiry = KnowledgeInquiryRequest(type="knowledge.product.inquire",
                            message_id=action.surfaceId, card_id=action.context.card_id)
                        reference = connection.image_search_session.reference(inquiry)
                        user_input, context = await asyncio.to_thread(resolve_inquiry, team_agent_id, reference)
                    except (ValueError, OSError, KeyError):
                        await websocket.send_json({"type": "product.action.error", "message": "รายการนี้หมดอายุหรือใช้ไม่ได้ กรุณาค้นหาใหม่"})
                        continue
                    async for new_output_tokens in workflow.run(user_input, knowledge_context=context):
                        await connection.stream_response(new_output_tokens, is_text=True)
                elif message.get("type") == "knowledge.video.refresh":
                    refreshed = await asyncio.to_thread(issue_upload_grant, session_id, team_agent_id, api_key_data.get("id"), origin)
                    await websocket.send_json({"type": "session.config", "voice_response_enabled": voice_response_enabled,
                        "knowledge_image_search_enabled": bool(await asyncio.to_thread(assigned_bundles, team_agent_id)),
                        "video_upload_token": refreshed, "knowledge_video_enabled": refreshed is not None})
                elif message.get("type") == "knowledge.video.inquire":
                    from app.video_attachments import VideoInquiry, attachment_context
                    request_id = message.get("request_id")
                    request_id = request_id if isinstance(request_id, str) and len(request_id) <= 64 else None
                    try:
                        inquiry = VideoInquiry.model_validate(message)
                        session = session_manager.sessions.get(session_id)
                        if session and (session.mode == "MANUAL" or session.pending_operator):
                            await websocket.send_json({"type": "knowledge.video.error", "request_id": request_id,
                                "message": "เจ้าหน้าที่กำลังดูแลบทสนทนานี้ กรุณารอเจ้าหน้าที่ตอบ", "retryable": False})
                            continue
                        context, presentation = await asyncio.to_thread(attachment_context,
                            str(inquiry.attachment_id), session_id, team_agent_id)
                    except (ValueError, OSError, KeyError, HTTPException):
                        await websocket.send_json({"type": "knowledge.video.error", "request_id": request_id,
                            "message": "คลิปยังไม่พร้อมหรือหมดอายุ กรุณาแนบคลิปใหม่", "retryable": False})
                        continue
                    async for new_output_tokens in workflow.run(inquiry.query, knowledge_context=context,
                        knowledge_context_kind="video", video_presentation=(str(inquiry.request_id), presentation)):
                        await connection.stream_response(new_output_tokens, is_text=True)
                elif message.get("type") == "knowledge.product.inquire":
                    try:
                        inquiry = KnowledgeInquiryRequest.model_validate(message)
                        reference = connection.image_search_session.reference(inquiry)
                        user_input, context = await asyncio.to_thread(resolve_inquiry, team_agent_id, reference)
                    except (ValueError, OSError, KeyError):
                        await websocket.send_json({"type": "product.action.error", "message": "รายการสินค้านี้ใช้ไม่ได้แล้ว กรุณาค้นหาใหม่"})
                        continue
                    async for new_output_tokens in workflow.run(user_input, knowledge_context=context):
                        await connection.stream_response(new_output_tokens, is_text=True)
                elif message.get("type") == "product.inquire":
                    user_input = connection.resolve_product_inquiry(message)
                    if user_input is None:
                        await websocket.send_json({
                            "type": "product.action.error",
                            "message": "รายการสินค้านี้ใช้ไม่ได้แล้ว กรุณาค้นหาใหม่",
                        })
                        continue
                    async for new_output_tokens in workflow.run(user_input):
                        await connection.stream_response(new_output_tokens, is_text=True)
                elif is_sync_message(message):
                    if message.get('inputs'):
                        await websocket.send_json({'type': 'error', 'message': 'Conversation history is maintained by the server; reset with empty inputs.'})
                        continue
                    connection.history = message["inputs"]
                    if not message["inputs"] or message.get("reset_agent", False):
                        connection.reset_presentations()
                        from app.video_attachments import reset_session
                        await asyncio.to_thread(reset_session, session_id)
                        refreshed = await asyncio.to_thread(issue_upload_grant, session_id, team_agent_id, api_key_data.get("id"), origin)
                        await websocket.send_json({"type": "session.config", "voice_response_enabled": voice_response_enabled,
                            "knowledge_image_search_enabled": bool(await asyncio.to_thread(assigned_bundles, team_agent_id)),
                            "video_upload_token": refreshed, "knowledge_video_enabled": refreshed is not None})
                        if image_search_task is not None:
                            image_search_task.cancel()
                            await asyncio.gather(image_search_task, return_exceptions=True)
                            image_search_task = None
                    if message.get("reset_agent", False):
                        # Recompose to pick up latest DB changes on reset
                        connection.latest_agent = get_runtime_starting_agent(team_agent_id)
                elif message.get('type') == 'chat.input':
                    from app.chat_inputs import ChatInput, prepare_input
                    try:
                        request = ChatInput.model_validate({key: value for key, value in message.items() if key != 'type'})
                        user_input = await prepare_input(request)
                    except (ValueError, OSError):
                        await websocket.send_json({'type': 'error', 'message': 'Invalid or unsupported attachment'})
                        continue
                    await respond(workflow, connection, session_id, user_input, speak=request.speak)
                elif is_new_text_message(message):
                    try:
                        user_input = process_inputs(message, connection)
                    except (ValueError, KeyError, TypeError):
                        await websocket.send_json({'type': 'error', 'message': 'Invalid text input'})
                        continue
                    async for new_output_tokens in workflow.run(user_input):
                        await connection.stream_response(new_output_tokens, is_text=True)

                # Handle a new audio chunk
                elif is_new_audio_chunk(message):
                    # Update source to voice_widget if it's the first audio chunk
                    if session_manager.sessions.get(session_id) and session_manager.sessions[session_id].source == "text_widget":
                        session_manager.sessions[session_id].source = "voice_widget"
                        await session_manager.broadcast_sessions_list()
                    
                    audio_buffer.append(extract_audio_chunk(message))

                # Send full audio to the agent
                elif is_audio_complete(message):
                    start_time = time.perf_counter()

                    def transform_data(data):
                        nonlocal start_time
                        if start_time:
                            print(
                                f"Time taken to first byte: {time.perf_counter() - start_time}s"
                            )
                            start_time = None
                        return data

                    audio_input = concat_audio_chunks(audio_buffer)
                    
                    # Check manual mode for audio too
                    live = session_manager.sessions.get(session_id)
                    if live and (live.mode == "MANUAL" or live.pending_operator):
                         # Just ignore audio in manual mode for now, or maybe transcribe it but don't respond
                         audio_buffer = []
                         continue

                    if live:
                        live.background_responses += 1
                    try:
                        output = await create_voice_pipeline(
                            workflow, transform_data=transform_data
                        ).run(audio_input)
                        async for event in output.stream():
                            await connection.send_audio_chunk(event)
                        await connection.send_audio_done()
                    finally:
                        if live:
                            live.background_responses -= 1
                            finish_takeover(live)
                    audio_buffer = []  # reset the audio buffer
    finally:
        # End analytics tracking
        if 'connection' in locals():
            connection.image_search_session.reset()
            connection.discovery.reset()
            if 'image_search_task' in locals() and image_search_task is not None:
                image_search_task.cancel()
                await asyncio.gather(image_search_task, return_exceptions=True)
            await connection.end_conversation(outcome="completed")
        from app.video_attachments import _session_grants
        _session_grants.pop(session_id, None)
        session_manager.disconnect(session_id)


@app.websocket("/ws/twilio-stream")
async def twilio_stream_endpoint(websocket: WebSocket):
    # Remove early query param check
    # We will validate in the 'start' event

    # Clean up old tokens occasionally
    current_time = time.time()
    to_remove = [k for k, v in PENDING_STREAM_TOKENS.items() if current_time - v > STREAM_TOKEN_EXPIRY]
    for k in to_remove:
        if k in PENDING_STREAM_TOKENS:
            del PENDING_STREAM_TOKENS[k]

    # session_manager.connect will handle accept()
    stream_sid = None
    session_id = str(uuid.uuid4())

    # Resolve default team for phone calls
    from app import database as _db
    default_team_id = _db.get_default_team_id()
    default_team_name = None
    if default_team_id:
        default_team = _db.get_team_agent_by_id(default_team_id)
        if default_team:
            default_team_name = default_team["name"]

    # Register session with tracking for Admin Dashboard
    await session_manager.connect(
        websocket, session_id,
        source="phone",
        team_agent_id=default_team_id,
        team_agent_name=default_team_name,
        channel_type="phone",
    )
    # Set mode to AI by default
    session_manager.set_mode(session_id, "AI")
    
    connection = None
    audio_buffer = []
    
    # VAD State
    silence_frames = 0
    has_spoken = False

    try:
        # 1. Wait for 'start' event to get streamSid, token, and init
        while True:
            data_str = await websocket.receive_text()
            data = json.loads(data_str)
            if data['event'] == 'start':
                stream_sid = data['start']['streamSid']
                print(f"Twilio Stream started: {stream_sid}")
                
                # Extract and Validate Token from customParameters
                custom_params = data['start'].get('customParameters', {})
                token = custom_params.get('token')
                
                print(f"--- Debug WebSocket Token (Start Event) ---")
                print(f"Received Token: {token}")
                
                if not token or token not in PENDING_STREAM_TOKENS:
                    print("Twilio Stream Rejecting: Invalid or missing token")
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return

                token_time = PENDING_STREAM_TOKENS[token]
                # Check expiry
                if time.time() - token_time > STREAM_TOKEN_EXPIRY:
                     print("Twilio Stream Rejecting: Expired token")
                     del PENDING_STREAM_TOKENS[token]
                     await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                     return
                
                # Consume token
                del PENDING_STREAM_TOKENS[token]
                print("Twilio Stream Authenticated Successfully")
                break
            elif data['event'] == 'connected':
                continue
        
        # 2. Init Agent
        with trace("Voice Agent Phone Call"):
            dynamic_starting_agent = get_runtime_starting_agent(default_team_id)
            # Initialize history list to track context
            history = []
            connection = TwilioHelper(websocket, history, dynamic_starting_agent, session_id, stream_sid, team_agent_id=default_team_id)
            # Register helper so session manager can control it (e.g. view transcripts)
            session_manager.register_helper(session_id, connection)
            
            # --- Welcome Message (Server-Side TTS) ---
            from app import database
            twilio_config = database.get_active_voip_config("twilio")
            if twilio_config and twilio_config.get("welcome_message"):
                welcome_text = twilio_config["welcome_message"]
                print(f"Playing Welcome Message: {welcome_text}")
                try:
                    response = await create_welcome_speech(welcome_text)

                    # Read binary content
                    audio_bytes = response.content
                    
                    # Convert raw bytes (int16) to float32 numpy array
                    audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)
                    audio_float32 = audio_int16.astype(np.float32) / 32768.0
                    
                    # Send to user
                    await connection.send_audio_chunk(VoiceStreamEventAudio(data=audio_float32))
                    
                    # Update Session Manager (for Admin UI)
                    await session_manager.update_session(session_id, {"content": welcome_text}, is_user=False)
                    
                    # Update Agent Context (Critical for Language Consistency)
                    # This tells the Agent that it has already spoken this text.
                    history.append({
                        "role": "assistant",
                        "content": welcome_text
                    })
                    
                except Exception as e:
                    print(f"Failed to play welcome message: {e}")
            # -----------------------------------------
            
            workflow = Workflow(connection, session_id)
            
            # Init state for main loop
            audio_buffer = []
            silence_frames = 0
            has_spoken = False
            ignore_until = 0
            
            # 3. Media Loop
            while True:
                try:
                    data_str = await websocket.receive_text()
                    data = json.loads(data_str)
                except WebSocketDisconnect:
                    break
                except Exception as e:
                    print(f"Error receiving data: {e}")
                    break

                if data['event'] == 'media':
                    # Echo Cancellation Check
                    if time.time() < ignore_until:
                        # Drain/Skip this packet as it is likely echo
                        continue
                        
                    payload = data['media']['payload']
                    # Decode Twilio audio -> Float32
                    # We keep raw ULW/PCM for VAD check before decoding to full float32 for model
                    ulaw_data = base64.b64decode(payload)
                    pcm_8k_chunk = TelephonyUtils.ulaw_to_pcm16(ulaw_data) # 160 samples (20ms)

                    # 1. VAD Check
                    # Debug: Calculate RMS manually to check levels
                    try:
                        rms = audioop.rms(pcm_8k_chunk, 2)
                    except:
                        rms = 0
                    
                    # Tune Threshold: 
                    # Noise/Breathing seems to be hitting 400-500 causing resets. 
                    # Real speech is > 1000.
                    # Set to 600 to filter out louder breathing/noise.
                    is_voice = rms > 600 
                    
                    if is_voice:
                         # Log only if we are transitioning from silence to voice, or just occasionally
                         if silence_frames > 0:
                             print(f"Voice started! RMS: {rms}")
                         silence_frames = 0
                         has_spoken = True
                    else:
                        silence_frames += 1
                        # Debug: If has_spoken is True, we are waiting for silence to fill up
                        if has_spoken and silence_frames % 10 == 0:
                             print(f"Waiting for silence... ({silence_frames}/30) RMS: {rms}")

                    # 2. Add to buffer (Float32 for AI)
                    chunk_float32 = TelephonyUtils.decode_twilio_payload(payload)
                    audio_buffer.append(chunk_float32)

                    # 3. VAD Trigger Check
                    # - We have spoken at least once in this turn
                    # - Silence has persisted for ~600ms (30 frames)
                    # - OR Buffer is getting too long (> 5 seconds), force send for responsiveness
                    
                    BUFFER_LIMIT = 250 # 250 * 20ms = 5 seconds
                    
                    should_process = False
                    reason = ""
                    
                    if has_spoken and silence_frames > 30:
                        should_process = True
                        reason = "silence"
                    elif len(audio_buffer) > BUFFER_LIMIT:
                        should_process = True
                        reason = "buffer_limit"
                        
                    if should_process:
                        print(f"Speech complete ({reason}). Buffer: {len(audio_buffer)} chunks. Processing...")
                        
                        audio_input = concat_audio_chunks(audio_buffer)
                        audio_buffer = []  # reset
                        silence_frames = 0
                        has_spoken = False
                        
                        # Run pipeline
                        print("Running VoicePipeline...")
                        output = await create_voice_pipeline(
                            workflow, transform_data=lambda x: x
                        ).run(audio_input)
                        
                        print("Streaming response...")
                        async for event in output.stream():
                            await connection.send_audio_chunk(event)
                        print("Response stream done.")
                        
                        # 4. Drain/Clear Echo Buffer (Crucial for Barge-in/Echo Cancellation)
                        # After we finish speaking, any audio that arrived *during* our speech 
                        # (or immediately after) is likely our own voice echo or delayed packets.
                        # We must drain the websocket inputs for a short duration to prevent 
                        # the AI from hearing itself and triggering again.
                        
                        IGNORE_DURATION = 1.2 # seconds to ignore new inputs after speaking
                        drain_start = time.time()
                        
                        # Reset our internal buffer state completely
                        audio_buffer = []  
                        silence_frames = 0
                        has_spoken = False
                        
                        print(f"Draining echo for {IGNORE_DURATION}s...")
                        try:
                            # We can't block strictly, but we can consume messages with a timeout
                            # Since we are in the main 'async for msg in websocket', we can't easily 
                            # call 'websocket.receive_json' here without breaking the outer loop iterator?
                            # Actually, we CANNOT call receive_json inside an async for loop on the same iterator safely
                            # in many frameworks, but passing 'websocket' iterator is tricky.
                            #
                            # BETTER APPROACH: Set a timestamp 'ignore_until'.
                            ignore_until = time.time() + IGNORE_DURATION
                            
                        except Exception as e:
                            print(f"Error draining: {e}")

                        # Signal end of turn (optional)
                        # await connection.send_audio_done()

                elif data['event'] == 'stop':
                    print("Twilio Stream stopped")
                    break
                    
    except Exception as e:
        print(f"Twilio Endpoint Error: {e}")
    finally:
        if connection:
            await connection.end_conversation(outcome="completed")
        if session_id:
            session_manager.disconnect(session_id)
        print(f"Twilio Stream Session Cleaned Up: {session_id}")


@app.websocket("/ws/admin/monitor")
async def admin_monitor_endpoint(
    websocket: WebSocket,
    session_id: str = Query(None),
    token: str = Query(None),
    team_agent_id: int | None = Query(None),
):
    if not token:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "Authentication required"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        token_payload = decode_access_token(token)
        current_user = token_payload.get("sub")
    except Exception as e:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": f"Invalid token: {str(e)}"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    if not current_user:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "Authentication required"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    from app import database as _db

    from app.convohub_registry import workspace_account
    if token_payload.get("is_workspace_only") is True or await run_in_threadpool(workspace_account, current_user):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    if session_id and (session_id not in session_manager.sessions
                       or not await run_in_threadpool(_db.has_any_team_role, current_user, "admin")):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Team enforcement: verify session team context
    session_team_id = None
    allowed_team_ids = None
    if session_id and session_id in session_manager.sessions:
        session_team_id = session_manager.sessions[session_id].team_agent_id
        if session_team_id is None:
            allowed_team_ids = _db.get_accessible_team_ids(current_user, "admin")
            if allowed_team_ids is not None:
                await websocket.accept()
                await websocket.send_json({"type": "error", "message": "You do not have access to this session"})
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
        elif not _db.has_team_access(current_user, session_team_id, "admin"):
            await websocket.accept()
            await websocket.send_json({"type": "error", "message": "You do not have access to this session"})
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        else:
            allowed_team_ids = [session_team_id]
    elif team_agent_id is not None:
        if not _db.has_team_access(current_user, team_agent_id, "operator"):
            await websocket.accept()
            await websocket.send_json({"type": "error", "message": "You do not have access to this Team Agent"})
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        allowed_team_ids = [team_agent_id]
    else:
        allowed_team_ids = _db.get_accessible_team_ids(current_user, "operator")

    def room_refusal(target, *, force: bool = False) -> str | None:
        """Why this admin cannot act on the room now; a lost session or lost team access stays generic."""
        if target is None or (
            _db.get_accessible_team_ids(current_user, "admin") is not None if target.team_agent_id is None
            else not _db.has_team_access(current_user, target.team_agent_id, "admin")
        ):
            return "unavailable"
        if target.reply_busy:
            return "reply_busy"
        # Only a team admin of the room's team or a super admin passes the check above, so force may override.
        if target.operator_username not in (None, current_user) and not force:
            return "held_by_other"
        return None

    async def refuse(kind: str, reasons: list[str], alternatives: list[str], **fields):
        await websocket.send_json({"type": f"{kind}.refused", "session_id": session_id,
                                   "reasons": reasons, "alternatives": alternatives, **fields})

    try:
        # Registered inside the try, so a socket closed during the handshake is still unregistered by finally.
        await session_manager.connect_admin(
            websocket,
            session_id,
            team_agent_id=team_agent_id,
            allowed_team_ids=allowed_team_ids,
            username=current_user,
        )
        if session_id:
            await websocket.send_json({
                "type": "session_team",
                "session_id": session_id,
                "team_agent_id": session_team_id,
            })
        while True:
            data = await websocket.receive_json()
            if not session_id or data.get("session_id") != session_id:
                continue
            target_session = session_manager.sessions.get(session_id)
            if data.get("type") == "set_mode" and data.get("mode") in ("AI", "MANUAL"):
                mode = data["mode"]
                reason = room_refusal(target_session, force=data.get("force") is True)
                if (reason == "reply_busy" and mode == "MANUAL" and target_session.mode == "AI"
                        and target_session.channel_type == "web_widget" and target_session.team_agent_id is not None
                        and not target_session.operator_reply_in_progress and not target_session.operator_username
                        and target_session.pending_operator in (None, current_user)):
                    if not target_session.pending_operator:
                        target_session.pending_operator = current_user
                        target_session.pending_socket = id(websocket)
                    await websocket.send_json({"type": "set_mode.pending", "session_id": session_id})
                    continue
                if reason:
                    await refuse("set_mode", [reason], ["take_over"] if reason == "held_by_other" else [], mode=mode)
                    continue
                session_manager.set_mode(session_id, mode, operator=current_user if mode == "MANUAL" else None,
                                         via=websocket)

            elif data.get("type") == "admin_message" and data.get("content"):
                content = data["content"]
                reason = room_refusal(target_session) or (None if target_session.mode == "MANUAL" else "not_manual")
                if reason:
                    await refuse("admin_message", [reason], ["take_over"] if reason == "held_by_other" else [],
                                 content=content)
                    continue
                decision = web_send_check(target_session, "operator")
                if not decision.allowed:
                    await refuse("admin_message", **refusal(decision), content=content)
                    continue
                if target_session.operator_username is None:
                    # Only the holder sends: writing in a released room takes it over, as the monitor has no separate claim.
                    session_manager.set_mode(session_id, "MANUAL", operator=current_user, via=websocket)
                target_session.operator_reply_in_progress = True
                try:
                    await session_manager.send_to_user(session_id, content)
                finally:
                    target_session.operator_reply_in_progress = False

    except WebSocketDisconnect:
        pass
    finally:
        session_manager.disconnect_admin(websocket, session_id)


@app.get("/api/admin/sessions")
async def get_active_sessions(
    team_agent_id: int | None = Query(None),
    current_user: str = Depends(get_current_user),
):
    from app import database as _db
    if not _db.has_any_team_role(current_user, "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Live Sessions requires an administrator")
    if team_agent_id is not None:
        if not _db.has_team_access(current_user, team_agent_id, "admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this Team Agent")
        return session_manager.get_all_sessions(team_agent_id=team_agent_id)

    accessible_team_ids = _db.get_accessible_team_ids(current_user, "admin")
    sessions = session_manager.get_all_sessions(team_agent_id=None)
    if accessible_team_ids is None:
        return sessions
    if not accessible_team_ids:
        return []
    return [s for s in sessions if s.team_agent_id in accessible_team_ids]


@app.post("/incoming-call")
async def incoming_call_endpoint(request: Request):
    """
    Dynamic endpoint for Twilio Webhook with signature validation.
    Returns TwiML that connects to the WebSocket on the same host.
    """
    from app.auth import validate_twilio_signature
    from app import database

    # Get Twilio configuration
    twilio_config = database.get_active_voip_config("twilio")

    # Validate Twilio signature if auth_token is configured
    if twilio_config and twilio_config.get("auth_token"):
        # Get signature from headers
        twilio_signature = request.headers.get("X-Twilio-Signature", "")

        if not twilio_signature:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Twilio signature"
            )

        # Get full URL
        url = str(request.url)
        
        # FIX: Force https if behind proxy/ngrok (Twilio signs with https)
        # Nginx/ngrok sends http internally, causing mismatch
        if request.headers.get("X-Forwarded-Proto") == "https" and url.startswith("http://"):
            url = url.replace("http://", "https://", 1)

        # Get form data
        form_data = await request.form()
        params = dict(form_data)

        # Validate signature
        print(f"--- Debug Twilio Signature ---")
        print(f"Request URL: {url}")

        print(f"Twilio Signature: {twilio_signature}")
        print(f"Auth Token: {twilio_config['auth_token'][:5]}...") # Hide full token
        
        is_valid = validate_twilio_signature(
            signature=twilio_signature,
            url=url,
            params=params,
            auth_token=twilio_config["auth_token"]
        )
        print(f"Is Valid: {is_valid}")
        print(f"------------------------------")

        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Twilio signature"
            )


    # Generate a short-lived token for the stream
    stream_token = secrets.token_urlsafe(16)
    PENDING_STREAM_TOKENS[stream_token] = time.time()

    host = request.headers.get("host") or "localhost:8000"
    # If behind ngrok, header 'host' is usually the ngrok domain.
    # Protocol: if https is used, web socket should be wss.
    # We can assume wss for ngrok.

    xml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="wss://{host}/ws/twilio-stream">
            <Parameter name="token" value="{stream_token}" />
        </Stream>
    </Connect>
</Response>
"""
    # Debug XML
    print(f"--- TwiML Response ---")
    print(xml_content)
    print(f"----------------------")
    return Response(content=xml_content, media_type="application/xml")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
