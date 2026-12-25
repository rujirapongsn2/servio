from sqlalchemy.exc import IntegrityError
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Request, UploadFile, File, Response, Form
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from pathlib import Path

from app import database, model_settings, widget_theme, default_chat_models
from app.auth import get_current_user, verify_password, create_access_token
from app.convoflow_incident_routes import router as incident_router
from app.convoflow_templates import router as template_router
from app.convoflow import can_view_workspace_flows, router as convoflow_router
from app.convohub_inbox import router as convohub_inbox_router
from app.convohub_line import pilot_enabled, receive_webhook, router as convohub_line_router
from app.convohub_line_setup import OBSERVATIONS as LINE_OBSERVATIONS, router as convohub_line_setup_router
from app.convohub_registry import router as convohub_registry_router
from app.convohub_registry_line import public_router as convohub_registry_line_public, router as convohub_registry_line_router
from app.convohub_whatsapp import public_router as convohub_whatsapp_public, router as convohub_whatsapp_router
from app.convohub_whatsapp_agent import router as convohub_whatsapp_agent_router
from app.convohub_whatsapp_inbox import numbers_router as convohub_whatsapp_numbers_router, router as convohub_whatsapp_inbox_router
from app.convohub_whatsapp_media import router as convohub_whatsapp_media_router
from app.convohub_whatsapp_send import router as convohub_whatsapp_send_router
from app.omnichannel_consent import router as omnichannel_consent_router
from app.db_config import get_db
from app.models import (
    LoginRequest,
    LoginResponse,
    ChangePasswordRequest,
    AgentResponse,
    CreateAgentRequest,
    UpdateAgentRequest,
    UpdateWorkflowAgentRequest,
    UpdateWorkflowMembersRequest,
    DeleteWorkflowAgentRequest,
    CreateWorkflowAgentRequest,
    CreateWorkflowToolRequest,
    CreatedToolResponse,
    CreatedProviderResponse,
    TestAgentRequest,
    TestAgentResponse,
    ToolResponse,
    CreateCustomToolRequest,
    UpdateCustomToolRequest,
    OptimizePromptRequest,
    OptimizePromptResponse,
    MessageResponse,
    SystemInfoResponse,
    FileStoreResponse,
    FileStoreFileResponse,
    CreateFileStoreRequest,
    FileUploadJobStartResponse,
    FileUploadJobResponse,
    TestFileStoreRequest,
    TestFileStoreResponse,
    OKFBundleResponse,
    ImageSearchSettingsRequest,
    ImageSearchSettingsResponse,
    OKFImportJobResponse,
    OKFConceptResponse,
    UpdateOKFConceptRequest,
    ReindexOKFSourceRequest,
    TestOKFBundleRequest,
    TestOKFBundleResponse,
    VoIPProviderResponse,
    CreateVoIPProviderRequest,
    UpdateVoIPProviderRequest,
    ChannelConfigResponse,
    UpdateChannelConfigRequest,
    ApiKeyResponse,
    CreateApiKeyRequest,
    UpdateApiKeyRequest,
    LLMProviderResponse,
    CreateLLMProviderRequest,
    UpdateLLMProviderRequest,
    IntentRuleResponse,
    CreateIntentRuleRequest,
    UpdateIntentRuleRequest,
    IntentGroupResponse,
    TeamAgentResponse,
    TeamAgentListResponse,
    CreateTeamAgentRequest,
    UpdateTeamAgentRequest,
    UpdateTeamMembersRequest,
    AdminUserResponse,
    CreateAdminUserRequest,
    UpdateAdminUserRequest,
    UpdateTeamUsersRequest,
)
from app.okf_service import MAX_ARCHIVE_BYTES, OKFService, OKFValidationError, OKFSourceUnavailableError
from app.orm_models import OKFImportJob, OKFBundle
from app import knowledge_image_policy
from app.okf_service import _bundle_available_to_team

from app.workspace_teams import router as workspace_teams_router
from app.convosight import can_view_convosight, router as convosight_router
from app.convosight_sources import router as convosight_sources_router
from app.source_selection import router as source_selection_router
from app.workspace_access import public_router as workspace_invite_router, router as workspace_access_router
from app.convohub_registry import workspace_account

router = APIRouter(prefix="/api/admin", tags=["admin"])
router.include_router(convohub_inbox_router)
router.include_router(convoflow_router)
router.include_router(template_router)
router.include_router(incident_router)
router.include_router(convohub_line_router)
router.include_router(convohub_line_setup_router)
router.include_router(convohub_registry_router)
router.include_router(convohub_registry_line_router)
router.include_router(convohub_whatsapp_router)
router.include_router(convohub_whatsapp_inbox_router)
router.include_router(convohub_whatsapp_numbers_router)
router.include_router(convohub_whatsapp_agent_router)
router.include_router(convohub_whatsapp_media_router)
router.include_router(convohub_whatsapp_send_router)
router.include_router(omnichannel_consent_router)
router.include_router(workspace_access_router)
router.include_router(workspace_teams_router)
router.include_router(convosight_router)
router.include_router(convosight_sources_router)
router.include_router(source_selection_router)

MAX_FILE_STORE_FILE_SIZE_BYTES = 50 * 1024 * 1024


def _gemini_creation_enabled() -> bool:
    """Legacy cloud file-search writes are opt-in. Reads still work for old agents."""
    return os.getenv("GEMINI_DOCUMENT_SEARCH_CREATE_ENABLED", "false").lower() in ("1", "true", "yes")


def _require_gemini_creation_enabled() -> None:
    if not _gemini_creation_enabled():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Gemini Document Search creation/upload is disabled; use Local Knowledge.",
        )
FILE_UPLOAD_JOBS: Dict[str, Dict[str, Any]] = {}
OKF_IMPORT_JOBS: Dict[str, Dict[str, Any]] = {}


def require_team_access(current_user: str, team_agent_id: Optional[int], min_role: str = "viewer") -> None:
    if team_agent_id is not None and not database.has_team_access(current_user, team_agent_id, min_role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this Team Agent",
        )


@dataclass(frozen=True)
class TeamScope:
    """Which conversations a legacy analytics read may cover."""
    teams: List[int]
    # Conversations recorded before teams existed have no team; like other legacy reads, they belong to the default team.
    unassigned: bool

    @property
    def empty(self) -> bool:
        return not self.teams and not self.unassigned

    def sql(self, column: str) -> str:
        return f"({column} = ANY(%s) OR (%s AND {column} IS NULL))"

    def params(self) -> tuple:
        return (self.teams, self.unassigned)


def analytics_teams(current_user: str, team_agent_id: Optional[int]) -> Optional[TeamScope]:
    """The requested team, else every team the user can view; None means every conversation."""
    if team_agent_id is not None:
        require_team_access(current_user, team_agent_id, "viewer")
        return TeamScope([team_agent_id], team_agent_id == database.get_default_team_id())
    teams = database.get_accessible_team_ids(current_user, "viewer")
    if teams is None:
        return None
    default = database.get_default_team_id()
    return TeamScope(teams, default is not None and default in teams)


def _require_resolved_team_access(current_user: str, team_agent_id: Optional[int], min_role: str = "viewer") -> int:
    """Authorize an explicit team or the legacy default before reading its data."""
    if team_agent_id is None:
        team_agent_id = database.get_default_team_id()
    if team_agent_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No default Team Agent is configured")
    require_team_access(current_user, team_agent_id, min_role)
    return team_agent_id


def require_super_admin(current_user: str) -> None:
    admin = database.get_admin_by_username(current_user)
    if not admin or not admin.get("is_super_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can perform this action",
        )


def require_user_management_access(current_user: str) -> None:
    if not database.can_manage_users(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to manage users",
        )


def require_team_admin_scope_access(current_user: str) -> None:
    """
    Allow super admin or users with team role >= admin on at least one team.
    Use this for admin-scope features that are not user-management.
    """
    if not database.has_any_team_role(current_user, "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this admin feature",
        )


def sanitize_tool_name(name: str) -> str:
    """
    Sanitize a tool name to meet OpenAI API requirements.

    OpenAI requires tool names to match pattern: ^[a-zA-Z0-9_-]+$
    This function:
    1. Removes all non-ASCII characters
    2. Replaces spaces with underscores
    3. Keeps only letters, numbers, underscores, and hyphens
    4. Ensures the name is not empty (uses 'tool' as fallback)
    """
    # Remove non-ASCII characters
    ascii_name = name.encode('ascii', 'ignore').decode('ascii')

    # Replace spaces with underscores
    ascii_name = ascii_name.replace(' ', '_')

    # Keep only valid characters: a-z, A-Z, 0-9, _, -
    sanitized = re.sub(r'[^a-zA-Z0-9_-]', '', ascii_name)

    # If name is empty after sanitization, use a default
    if not sanitized:
        sanitized = 'file_store_tool'

    return sanitized


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _set_upload_job_state(job_id: str, **updates: Any) -> None:
    job = FILE_UPLOAD_JOBS.get(job_id)
    if not job:
        return
    job.update(updates)


def _process_file_store_upload_job(
    job_id: str,
    store_id: int,
    gemini_store_id: str,
    temp_path: str,
    original_filename: str,
    file_size: int,
) -> None:
    try:
        from app.gemini_service import GeminiFileSearchService

        _set_upload_job_state(
            job_id,
            status="processing",
            progress=10,
            stage="Preparing file for Gemini",
        )

        service = GeminiFileSearchService()
        _set_upload_job_state(
            job_id,
            progress=35,
            stage="Uploading file to Vector Database",
        )
        result = service.upload_file(
            store_id=gemini_store_id,
            file_path=temp_path,
        )

        if not result.get("success"):
            raise RuntimeError(result.get("error", "Upload failed"))

        _set_upload_job_state(
            job_id,
            progress=85,
            stage="Saving file metadata",
        )
        database.add_file_to_store(
            file_store_id=store_id,
            filename=result["filename"],
            original_filename=original_filename,
            file_size=file_size,
        )

        _set_upload_job_state(
            job_id,
            status="completed",
            progress=100,
            stage="Upload completed",
            completed_at=_utc_now_iso(),
        )
    except Exception as exc:
        _set_upload_job_state(
            job_id,
            status="failed",
            stage="Upload failed",
            error=str(exc),
            completed_at=_utc_now_iso(),
        )
    finally:
        temp_file = Path(temp_path)
        if temp_file.exists():
            temp_file.unlink()


# Authentication endpoints
@router.options("/auth/login")
async def login_options():
    """Handle CORS preflight for login endpoint"""
    return Response(status_code=200)

@router.post("/auth/login", response_model=LoginResponse)
async def login(request: LoginRequest):
    """Login endpoint that returns JWT token"""
    admin = database.get_admin_by_username(request.username)

    if not admin or not verify_password(request.password, admin["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    is_workspace_only = workspace_account(request.username)
    access_token = create_access_token(data={
        "sub": request.username,
        "is_workspace_only": is_workspace_only,
        "is_super_admin": admin.get("is_super_admin", False),
    })
    return LoginResponse(
        access_token=access_token,
        username=request.username,
        is_workspace_only=is_workspace_only,
        is_super_admin=admin.get("is_super_admin", False),
        is_operator_only=database.is_operator_only_user(request.username),
        is_viewer_only=database.is_viewer_only_user(request.username),
        can_manage_users=database.can_manage_users(request.username),
    )


@router.get("/auth/me")
async def get_current_user_info(current_user: str = Depends(get_current_user)):
    """Return current user info from JWT"""
    admin = database.get_admin_by_username(current_user)
    workspace_only = workspace_account(current_user)
    return {
        "username": current_user,
        "is_workspace_only": workspace_only,
        "can_view_workspace_flows": bool(admin and can_view_workspace_flows(current_user)),
        "can_view_convosight": bool(admin and can_view_convosight(current_user)),
        "is_super_admin": admin.get("is_super_admin", False) if admin else False,
        "is_operator_only": database.is_operator_only_user(current_user),
        "is_viewer_only": database.is_viewer_only_user(current_user),
        "can_view_live_sessions": not workspace_only and database.has_any_team_role(current_user, "admin"),
        "can_manage_users": database.can_manage_users(current_user),
    }


@router.post("/auth/change-password", response_model=MessageResponse)
async def change_password(
    request: ChangePasswordRequest,
    current_user: str = Depends(get_current_user)
):
    """Change password for current user"""
    admin = database.get_admin_by_username(current_user)

    if not admin or not verify_password(request.current_password, admin["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect"
        )

    success = database.update_admin_password(current_user, request.new_password)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update password"
        )

    return MessageResponse(message="Password changed successfully")


# Intent Rule endpoints
@router.get("/intent-rules", response_model=List[IntentRuleResponse])
async def get_intent_rules(current_user: str = Depends(get_current_user)):
    """Get all intent detection rules"""
    require_user_management_access(current_user)
    return database.get_all_intent_rules()

@router.post("/intent-rules", response_model=IntentRuleResponse)
async def create_intent_rule(
    request: CreateIntentRuleRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new intent rule"""
    require_user_management_access(current_user)
    try:
        rule = database.create_intent_rule(request.dict())
        return rule
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )

@router.put("/intent-rules/{rule_id}", response_model=IntentRuleResponse)
async def update_intent_rule(
    rule_id: int,
    request: UpdateIntentRuleRequest,
    current_user: str = Depends(get_current_user)
):
    """Update an intent rule"""
    require_user_management_access(current_user)
    rule = database.update_intent_rule(rule_id, request.dict(exclude_unset=True))
    if not rule:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rule not found"
        )
    return rule

@router.delete("/intent-rules/{rule_id}", response_model=MessageResponse)
async def delete_intent_rule(
    rule_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete an intent rule"""
    require_user_management_access(current_user)
    success = database.delete_intent_rule(rule_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rule not found"
        )
    return MessageResponse(message="Rule deleted successfully")

@router.get("/intent-groups", response_model=List[IntentGroupResponse])
async def get_intent_groups(current_user: str = Depends(get_current_user)):
    """Get standard intent groups for dropdown"""
    require_user_management_access(current_user)
    from app.intent_service import STANDARD_INTENT_GROUPS
    return STANDARD_INTENT_GROUPS

@router.get("/intent-statistics")
async def get_intent_statistics(
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """
    Get real-time intent distribution statistics from active sessions

    Returns:
    {
        "total_active_sessions": int,
        "by_intent": {
            "Smooth Resolution": int,
            "Repetitive / Looping": int,
            ...
        },
        "unclassified": int,
        "timestamp": float,
        "intent_groups": [
            {
                "group": str,
                "color": str,
                "count": int
            }
        ]
    }
    """
    from app.session_manager import session_manager
    from app.intent_service import STANDARD_INTENT_GROUPS

    scope = analytics_teams(current_user, team_agent_id)
    stats = session_manager.get_intent_statistics(team_ids=scope and scope.teams, include_unassigned=bool(scope and scope.unassigned))

    # Enrich with intent group metadata (color)
    intent_groups = []
    for group_config in STANDARD_INTENT_GROUPS:
        group_name = group_config["group"]
        count = stats["by_intent"].get(group_name, 0)
        intent_groups.append({
            "group": group_name,
            "color": group_config["color"],
            "count": count
        })

    return {
        **stats,
        "intent_groups": intent_groups
    }

@router.post("/intent-rules/init-defaults", response_model=MessageResponse)
async def init_default_rules(current_user: str = Depends(get_current_user)):
    """Initialize default intent rules if none exist"""
    require_user_management_access(current_user)
    from app.intent_service import STANDARD_INTENT_GROUPS
    
    existing_rules = database.get_all_intent_rules()
    if len(existing_rules) > 0:
        return MessageResponse(message="Default rules already exist")
    
    created_count = 0
    for group_info in STANDARD_INTENT_GROUPS:
        try:
            database.create_intent_rule({
                "group": group_info["group"],
                "color": group_info["color"],
                "keywords": group_info["default_keywords"],
                "description": group_info["description"]
            })
            created_count += 1
        except Exception as e:
            print(f"Error creating default rule for {group_info['group']}: {e}")
    
    return MessageResponse(message=f"Created {created_count} default intent rules")

# Team Agent endpoints
@router.get("/team-agents")
async def get_team_agents(current_user: str = Depends(get_current_user)):
    """Get all team agents"""
    teams = database.get_all_team_agents(username=current_user)
    return teams


@router.post("/team-agents", response_model=MessageResponse)
async def create_team_agent(
    request: "CreateTeamAgentRequest",
    current_user: str = Depends(get_current_user)
):
    """Create a new team agent"""
    from app.models import CreateTeamAgentRequest
    team_id = database.create_team_agent(
        name=request.name,
        slug=request.slug,
        description=request.description,
        created_by=current_user,
    )
    return MessageResponse(message=f"Team agent created with ID {team_id}")


@router.get("/team-agents/{team_id}")
async def get_team_agent(team_id: int, current_user: str = Depends(get_current_user)):
    """Get a team agent by ID with members"""
    require_team_access(current_user, team_id, "viewer")
    team = database.get_team_agent_by_id(team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return team


@router.put("/team-agents/{team_id}", response_model=MessageResponse)
async def update_team_agent(
    team_id: int,
    request: "UpdateTeamAgentRequest",
    current_user: str = Depends(get_current_user)
):
    """Update a team agent"""
    require_team_access(current_user, team_id, "admin")
    from app.models import UpdateTeamAgentRequest
    success = database.update_team_agent(
        team_id=team_id,
        name=request.name,
        slug=request.slug,
        description=request.description,
        status=request.status
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return MessageResponse(message="Team agent updated")


@router.delete("/team-agents/{team_id}", response_model=MessageResponse)
async def delete_team_agent(team_id: int, current_user: str = Depends(get_current_user)):
    """Delete a team agent"""
    if not database.has_exact_team_role(current_user, team_id, "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only team admins can delete Team Agent",
        )
    success = database.delete_team_agent(team_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return MessageResponse(message="Team agent deleted")


@router.get("/team-agents/{team_id}/members")
async def get_team_agent_members(team_id: int, current_user: str = Depends(get_current_user)):
    """Get members of a team agent"""
    require_team_access(current_user, team_id, "viewer")
    team = database.get_team_agent_by_id(team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return database.get_team_agent_members(team_id)


@router.put("/team-agents/{team_id}/members", response_model=MessageResponse)
async def update_team_agent_members(
    team_id: int,
    request: "UpdateTeamMembersRequest",
    current_user: str = Depends(get_current_user)
):
    """Update the members of a team agent"""
    require_team_access(current_user, team_id, "admin")
    from app.models import UpdateTeamMembersRequest
    for agent_id in request.member_agent_ids:
        if not database.user_can_access_agent(current_user, agent_id, "viewer"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Agent {agent_id} is not available to this user"
            )
    success = database.set_team_agent_members(
        team_id=team_id,
        member_agent_ids=request.member_agent_ids,
        starting_agent_id=request.starting_agent_id
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return MessageResponse(message="Team members updated")


@router.get("/team-agents/{team_id}/workflow")
async def get_team_workflow(team_id: int, current_user: str = Depends(get_current_user)):
    from app.team_workflow import get_snapshot

    require_team_access(current_user, team_id, "viewer")
    try:
        snapshot = get_snapshot(team_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Team Agent not found")
    snapshot["can_edit"] = database.has_team_access(current_user, team_id, "admin")
    return snapshot


@router.get("/team-agents/{team_id}/workflow/member-options")
async def get_team_workflow_member_options(team_id: int, current_user: str = Depends(get_current_user)):
    from app.team_workflow import get_member_options

    require_team_access(current_user, team_id, "admin")
    try:
        return get_member_options(team_id, current_user)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))


@router.put("/team-agents/{team_id}/workflow/members")
async def update_team_workflow_members(team_id: int, request: UpdateWorkflowMembersRequest,
                                       current_user: str = Depends(get_current_user)):
    from app.team_workflow import WorkflowConflict, update_workflow_members

    require_team_access(current_user, team_id, "admin")
    try:
        update_workflow_members(team_id, request, current_user)
        return {"success": True}
    except WorkflowConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.delete("/team-agents/{team_id}/workflow/agents/{agent_id}")
async def delete_team_workflow_agent(team_id: int, agent_id: int, request: DeleteWorkflowAgentRequest,
                                     current_user: str = Depends(get_current_user)):
    from app.team_workflow import WorkflowConflict, delete_workflow_agent

    require_team_access(current_user, team_id, "admin")
    try:
        return {"agent_id": delete_workflow_agent(team_id, agent_id, request)}
    except WorkflowConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.put("/team-agents/{team_id}/workflow/agents/{agent_id}")
async def update_team_workflow_agent(
    team_id: int,
    agent_id: int,
    request: UpdateWorkflowAgentRequest,
    current_user: str = Depends(get_current_user),
):
    from app.team_workflow import WorkflowConflict, update_workflow_agent

    require_team_access(current_user, team_id, "admin")
    snapshot = database.get_all_agents(team_agent_id=team_id)
    previous = next((agent for agent in snapshot if agent["id"] == agent_id), None)
    if previous is None:
        raise HTTPException(404, "Agent not found in this Team Agent")
    await default_chat_models.validate_selection(request.model, request.llm_provider_id, previous)
    try:
        return {"agent_id": update_workflow_agent(team_id, agent_id, request)}
    except WorkflowConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.post("/team-agents/{team_id}/workflow/agents")
async def create_team_workflow_agent(team_id: int, request: CreateWorkflowAgentRequest,
                                     current_user: str = Depends(get_current_user)):
    from app.team_workflow import WorkflowConflict, create_workflow_agent

    require_team_access(current_user, team_id, "admin")
    from app.orm_models import WorkflowCreationReceipt
    with database.get_db() as db:
        receipt = db.get(WorkflowCreationReceipt, (team_id, str(request.request_id)))
        replay_id = receipt.resource_id if receipt and receipt.resource_kind == "agent" else None
    previous = database.get_agent_by_id(replay_id) if replay_id else None
    await default_chat_models.validate_selection(request.model, request.llm_provider_id, previous)
    try:
        return {"agent_id": create_workflow_agent(team_id, request)}
    except WorkflowConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.post("/team-agents/{team_id}/workflow/tools")
async def create_team_workflow_tool(team_id: int, request: CreateWorkflowToolRequest,
                                    current_user: str = Depends(get_current_user)):
    from app.team_workflow import WorkflowConflict, create_workflow_tool

    require_team_access(current_user, team_id, "admin")
    try:
        return {"tool_id": create_workflow_tool(team_id, request, current_user)}
    except WorkflowConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


# User Management endpoints
@router.get("/users")
async def get_users(current_user: str = Depends(get_current_user)):
    """Get all admin users"""
    require_user_management_access(current_user)
    return database.get_all_admins()


@router.post("/users", response_model=MessageResponse)
async def create_user(
    body: CreateAdminUserRequest,
    current_user: str = Depends(get_current_user),
):
    """Create a new admin user"""
    require_super_admin(current_user)
    user_id = database.create_admin(
        username=body.username,
        password=body.password,
    )
    return MessageResponse(message=f"User created with ID {user_id}")


@router.put("/users/{user_id}", response_model=MessageResponse)
async def update_user(
    user_id: int,
    body: UpdateAdminUserRequest,
    current_user: str = Depends(get_current_user),
):
    """Update an admin user"""
    require_user_management_access(current_user)
    current_admin = database.get_admin_by_username(current_user) or {}
    is_super_admin = bool(current_admin.get("is_super_admin"))
    if not is_super_admin and body.username is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only super admin can change usernames",
        )
    if body.password is None and body.username is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields to update",
        )
    success = database.update_admin(
        user_id=user_id,
        username=body.username if is_super_admin else None,
        password=body.password,
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    return MessageResponse(message="User updated")


@router.delete("/users/{user_id}", response_model=MessageResponse)
async def delete_user(
    user_id: int,
    current_user: str = Depends(get_current_user),
):
    """Delete an admin user"""
    require_user_management_access(current_user)
    try:
        success = database.delete_admin(user_id)
    except IntegrityError:
        raise HTTPException(409, "Transfer resource ownership before removing this account") from None
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    return MessageResponse(message="User deleted")


@router.get("/team-agents/{team_id}/users")
async def get_team_users(
    team_id: int,
    current_user: str = Depends(get_current_user),
):
    """Get users assigned to a team"""
    require_team_access(current_user, team_id, "admin")
    team = database.get_team_agent_by_id(team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    return database.get_team_users(team_id)


@router.put("/team-agents/{team_id}/users", response_model=MessageResponse)
async def update_team_users(
    team_id: int,
    body: UpdateTeamUsersRequest,
    current_user: str = Depends(get_current_user),
):
    """Update user roles for a team"""
    require_team_access(current_user, team_id, "owner")
    team = database.get_team_agent_by_id(team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team agent not found"
        )
    for user_entry in body.users:
        admin_id = user_entry.get("admin_id")
        role = user_entry.get("role")
        if admin_id is not None:
            database.set_user_team_role(admin_id, team_id, role)
    return MessageResponse(message="Team users updated")


# Agent endpoints
@router.get("/default-chat-models")
async def get_default_chat_models(current_user: str = Depends(get_current_user)):
    return await default_chat_models.available_default_chat_models()


@router.get("/model-defaults")
async def get_model_defaults(current_user: str = Depends(get_current_user)):
    return {"default_agent_model": model_settings.default_agent_model(),
            "agent_models": model_settings.default_agent_models()}


@router.get("/agents", response_model=List[AgentResponse])
async def get_agents(
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get all agents"""
    require_team_access(current_user, team_agent_id, "viewer")
    accessible_team_ids = None
    if team_agent_id is None:
        accessible_team_ids = database.get_accessible_team_ids(current_user, "viewer")
    agents = database.get_all_agents(
        team_agent_id=team_agent_id,
        accessible_team_ids=accessible_team_ids,
    )
    return agents


@router.get("/agents/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get a single agent by ID"""
    require_team_access(current_user, team_agent_id, "viewer")
    agent = database.get_agent_by_id(agent_id)

    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    if team_agent_id is not None and not any(
        item["id"] == agent_id for item in database.get_all_agents(team_agent_id=team_agent_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found in this Team Agent"
        )
    if team_agent_id is None and not database.user_can_access_agent(current_user, agent_id, "viewer"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )

    if team_agent_id is not None:
        agent = next(item for item in database.get_all_agents(team_agent_id=team_agent_id) if item["id"] == agent_id)
    return agent


@router.post("/agents", response_model=MessageResponse)
async def create_agent(
    request: CreateAgentRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Create a new agent"""
    require_team_access(current_user, team_agent_id, "admin")
    await default_chat_models.validate_selection(request.model, request.llm_provider_id)
    try:
        agent_id = database.create_agent(
            name=request.name,
            instructions=request.instructions,
            model=request.model,
            tool_ids=request.tool_ids,
            handoff_agent_ids=request.handoff_agent_ids,
            is_starting_agent=request.is_starting_agent,
            llm_provider_id=request.llm_provider_id,
            team_agent_id=team_agent_id,
        )
        return MessageResponse(message=f"Agent created successfully with ID {agent_id}")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create agent: {str(e)}"
        )


@router.put("/agents/{agent_id}", response_model=MessageResponse)
async def update_agent(
    agent_id: int,
    request: UpdateAgentRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Update an existing agent"""
    require_team_access(current_user, team_agent_id, "admin")
    if not database.user_can_access_agent(current_user, agent_id, "admin", team_agent_id=team_agent_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    await default_chat_models.validate_selection(
        request.model, request.llm_provider_id, database.get_agent_by_id(agent_id))
    try:
        success = database.update_agent(
            agent_id=agent_id,
            name=request.name,
            instructions=request.instructions,
            model=request.model,
            tool_ids=request.tool_ids,
            handoff_agent_ids=request.handoff_agent_ids,
            is_starting_agent=request.is_starting_agent,
            llm_provider_id=request.llm_provider_id,
            team_agent_id=team_agent_id,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )

    return MessageResponse(message="Agent updated successfully")


@router.delete("/agents/{agent_id}", response_model=MessageResponse)
async def delete_agent(
    agent_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Delete an agent"""
    require_team_access(current_user, team_agent_id, "admin")
    if not database.user_can_access_agent(current_user, agent_id, "admin", team_agent_id=team_agent_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    if team_agent_id is not None and team_agent_id not in database.get_agent_team_ids(agent_id):
        raise HTTPException(status_code=404, detail="Agent not found in this Team Agent")
    try:
        success = database.delete_agent(agent_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )

    return MessageResponse(message="Agent deleted successfully")


@router.post("/agents/{agent_id}/test", response_model=TestAgentResponse)
async def test_agent(
    agent_id: int,
    request: TestAgentRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Test an agent with a sample message (streaming aggregation)."""
    from agents import Runner
    from app.agent_config import (
        build_agent_from_db,
        start_tool_logging,
        get_tool_log,
        get_tool_citations,
        get_tool_by_name,
    )
    from app.utils import is_text_output, is_new_output_item
    from app.knowledge_image_presentations import hydrate_knowledge_images
    from app.knowledge_audio_presentations import hydrate_knowledge_media
    from app.local_video_rag import hydrate_knowledge_videos

    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    if not database.user_can_access_agent(current_user, agent_id, "viewer", team_agent_id=team_agent_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )

    agent_data = database.get_agent_by_id(agent_id)

    if not agent_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )

    try:
        # Build agent from database configuration
        agent = build_agent_from_db(agent_data, runtime_team_agent_id=team_agent_id)

        # If force_tool provided, limit tools and prime instructions/message
        user_message = request.message
        if request.force_tool and request.force_tool.name:
            forced_name = request.force_tool.name

            # Try to find existing tool instance on the agent
            forced_tool = None
            for t in getattr(agent, 'tools', []) or []:
                tname = getattr(t, 'name', getattr(t, '__name__', None))
                if tname == forced_name:
                    forced_tool = t
                    break

            # If not present, try to construct tool by name from DB config
            if forced_tool is None:
                for t in agent_data.get("tools", []):
                    if t.get("name") == forced_name:
                        tconfig = json.loads(t.get("config")) if t.get("config") else {}
                        forced_tool = get_tool_by_name(forced_name, tconfig, runtime_team_agent_id=team_agent_id)
                        break

            if forced_tool is not None:
                # Restrict to the forced tool only for this test
                agent.tools = [forced_tool]

            # Prime instructions hard requirement for this test
            args = request.force_tool.arguments or {}
            args_str = json.dumps(args, ensure_ascii=False)
            agent.instructions = (
                "[TEST ONLY] You MUST call the tool '" + forced_name +
                "' exactly once using arguments: " + args_str + ". "
                "If the tool is unavailable or fails, explain the error. "
            ) + "\n\n" + agent.instructions

            # Also hint in the user's message to bias the model
            user_message = (
                request.message
                + f"\n\n[TEST HINT] Use tool '{forced_name}' with arguments: {args_str}"
            )

        # Stream the agent response and aggregate text
        response_text = ""
        tool_calls = []
        citation_tools: list[str] = []
        tool_outputs: list[dict] = []
        calls: dict[str, tuple[str, Optional[int]]] = {}
        presentations = {}

        # Start per-request tool logging so dynamic tools can log invocations
        start_tool_logging()

        output = Runner.run_streamed(
            agent,
            [{"role": "user", "content": user_message}],
        )

        async for event in output.stream_events():
            if is_text_output(event):
                response_text += event.data.delta  # type: ignore[attr-defined]
            elif is_new_output_item(event):
                item = event.item.to_input_item()
                call_id = item.get("call_id")
                if item.get("type") == "function_call" and isinstance(call_id, str):
                    name = item["name"]
                    args = item.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            pass
                    tool_calls.append({"name": name, "arguments": args})
                    if name not in citation_tools:
                        citation_tools.append(name)
                    bundle_id = next((
                        getattr(tool, "_servio_knowledge_bundle_id", None)
                        for tool in event.item.agent.tools
                        if getattr(tool, "name", None) == name
                    ), None)
                    calls[call_id] = (name, bundle_id)
                elif item.get("type") == "function_call_output" and isinstance(call_id, str):
                    name, bundle_id = calls.pop(call_id, ("", None))
                    value = item.get("output")
                    tool_outputs.append({"name": name, "output": value})
                    if bundle_id is not None and len(presentations) < 50:
                        presentation = (
                            hydrate_knowledge_images(value, team_agent_id, bundle_id)
                            or hydrate_knowledge_media(value, team_agent_id, bundle_id)
                            or hydrate_knowledge_videos(value, team_agent_id, bundle_id)
                        )
                        if presentation is not None:
                            presentations[call_id] = presentation

        # Merge SDK-detected tool calls with explicit logs from tools
        logged_calls = get_tool_log()
        if logged_calls:
            for c in logged_calls:
                name = c.get('name')
                args = c.get('arguments', {})
                if name and not any(tc.get('name') == name and tc.get('arguments') == args for tc in tool_calls):
                    tool_calls.append({'name': name, 'arguments': args})

        citations = list(dict.fromkeys(citation_tools + get_tool_citations()))

        return TestAgentResponse(
            response=response_text or "No response",
            tool_calls=tool_calls,
            citations=citations,
            tool_outputs=tool_outputs,
            presentations=presentations,
        )

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to test agent: {str(e)}"
        )


@router.post("/agents/optimize-prompt", response_model=OptimizePromptResponse)
async def optimize_prompt(
    request: OptimizePromptRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Optimize agent instructions using AI"""
    require_team_access(current_user, team_agent_id, "admin")
    from openai import OpenAI
    from app import provider_service, database

    try:
        # Determine which provider and model to use
        options = model_settings.client_options("PROMPT_OPTIMIZE")
        api_key = options["api_key"]
        base_url = options["base_url"]
        model = request.model.strip() or model_settings.optimize_model()

        if request.llm_provider_id:
            with database.get_db() as db:
                provider = provider_service.get_provider_by_id(db, request.llm_provider_id)
                if provider:
                    api_key = provider.api_key
                    base_url = provider.base_url
                    # Use the provider's default model if request.model is empty? 
                    # Usually request.model is set by the UI.
        
        if not api_key:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No API key found for the selected provider and no default OpenAI key set."
            )

        client = OpenAI(api_key=api_key, base_url=base_url)

        # Construct the optimization prompt
        system_prompt = """You are an expert at writing agent instructions for conversational AI systems.
Your task is to improve and optimize agent instructions to make them clear, actionable, and effective.

Guidelines for optimization:
1. Be specific and clear about the agent's role and capabilities
2. Use action-oriented language
3. Structure instructions logically
4. Include guidelines for tone and style
5. Specify when to use tools if applicable
6. Add error handling guidance
7. Keep instructions concise but comprehensive
8. Use bullet points or numbered lists for clarity
9. Avoid unnecessary jargon
10. Ensure the agent knows how to handle edge cases

Return only the optimized instructions without any additional commentary or explanation."""

        user_prompt = f"""Optimize these agent instructions:

Current Instructions:
{request.instructions}

Provide optimized instructions that are clear, actionable, and follow best practices for conversational AI agents."""

        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
        )

        optimized = response.choices[0].message.content.strip()

        return OptimizePromptResponse(optimized_instructions=optimized)

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to optimize prompt: {str(e)}"
        )


# Tool endpoints
@router.get("/tools")
async def get_tools(
    response: Response,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get tools, optionally filtered by team"""
    resolved_team_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    if team_agent_id is None:
        response.headers["Deprecation"] = "true"
        response.headers["Sunset"] = "Sat, 01 Aug 2026 00:00:00 GMT"
    try:
        tools = database.get_all_tools(team_agent_id=resolved_team_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return tools


@router.get("/tools/{tool_id}")
async def get_tool(
    tool_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get a single tool by ID"""
    resolved_team_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    try:
        tool = database.get_tool_by_id(tool_id, team_agent_id=resolved_team_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error

    if not tool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tool not found"
        )

    return tool


@router.get("/system-info", response_model=SystemInfoResponse)
async def system_info(
    request: Request,
    response: Response,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Return dynamic system information for the Admin UI."""
    response.headers["Cache-Control"] = "private, no-store"
    require_team_access(current_user, team_agent_id, "viewer")
    import os, sys, datetime

    # Backend URL from request
    backend_url = str(request.base_url).rstrip('/')
    # Frontend origin hint from Referer (best-effort)
    frontend_origin = request.headers.get('origin') or request.headers.get('referer')
    if frontend_origin:
        # Trim paths if referer
        try:
            from urllib.parse import urlparse
            parsed = urlparse(frontend_origin)
            frontend_origin = f"{parsed.scheme}://{parsed.netloc}"
        except Exception:
            pass

    # Flags
    disable_mcp = os.getenv("DISABLE_MCP", "").lower() in {"1", "true", "yes"} or os.getenv(
        "AGENTS_SAFE_MODE_DISABLE_EXTERNAL", ""
    ).lower() in {"1", "true", "yes"}
    mcp_enabled = not disable_mcp
    openai_api_key_set = bool(os.getenv("OPENAI_API_KEY"))

    from app.system_monitor import monitor
    video_worker = getattr(request.app.state, "video_worker", None)
    observations = await monitor(team_agent_id, video_worker_running=video_worker is not None and not video_worker.done())

    return SystemInfoResponse(
        backend_url=backend_url,
        frontend_origin=frontend_origin,
        server_time=datetime.datetime.utcnow().isoformat() + "Z",
        python_version=sys.version.split()[0],
        mcp_enabled=mcp_enabled,
        openai_api_key_set=openai_api_key_set,
        **observations,
    )


@router.post("/tools", response_model=CreatedToolResponse)
async def create_tool(
    request: CreateCustomToolRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Create a custom API tool, optionally owned by a team"""
    require_team_access(current_user, team_agent_id, "admin")
    from app.custom_api import validate_custom_api_config
    from app.tool_secrets import SecretError
    try:
        validate_custom_api_config(request.config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    try:
        tool_id = database.create_custom_tool(
            request.name, request.config, request.icon,
            team_agent_id=team_agent_id,
            visibility=request.visibility or "team",
            created_by_username=current_user,
        )
        if request.assign_agent_id is not None:
            if not database.user_can_access_agent(current_user, request.assign_agent_id, "admin", team_agent_id=team_agent_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You do not have permission to assign tools to this agent",
                )
            assigned = database.assign_tool_to_agent(
                agent_id=request.assign_agent_id,
                tool_id=tool_id,
                team_agent_id=team_agent_id,
            )
            if not assigned:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Failed to auto-assign tool to target agent",
                )
        return CreatedToolResponse(message=f"Tool created successfully with ID {tool_id}", tool_id=tool_id)
    except SecretError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create tool." if request.config.get("type", "custom_api") == "custom_api" and "request" in request.config else f"Failed to create tool: {str(e)}"
        )


@router.put("/tools/{tool_id}", response_model=MessageResponse)
async def update_tool(
    tool_id: int,
    request: UpdateCustomToolRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Update a custom API tool"""
    require_team_access(current_user, team_agent_id, "admin")
    from app.custom_api import validate_custom_api_config
    try:
        validate_custom_api_config(request.config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    from app.tool_secrets import SecretError
    try:
        success = database.update_custom_tool(
            tool_id, request.name, request.config, request.icon,
            team_agent_id=team_agent_id,
            visibility=request.visibility,
        )
    except SecretError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tool not found or is not a custom tool"
        )

    return MessageResponse(message="Tool updated successfully")


@router.delete("/tools/{tool_id}", response_model=MessageResponse)
async def delete_tool(
    tool_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Delete a custom API tool"""
    require_team_access(current_user, team_agent_id, "admin")
    success = database.delete_custom_tool(tool_id, team_agent_id=team_agent_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tool not found or is not a custom tool"
        )

    return MessageResponse(message="Tool deleted successfully")


@router.put("/tools/{tool_id}/visibility", response_model=MessageResponse)
async def update_tool_visibility(
    tool_id: int,
    request: Request,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Update a tool's visibility (team or global)"""
    body = await request.json()
    visibility = body.get("visibility")
    request_team_agent_id = body.get("team_agent_id", team_agent_id)
    require_team_access(current_user, request_team_agent_id, "admin")
    if visibility not in ("team", "global"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visibility must be 'team' or 'global'"
        )
    success = database.set_tool_visibility(tool_id, visibility, team_agent_id=request_team_agent_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tool not found"
        )
    return MessageResponse(message=f"Tool visibility updated to {visibility}")


# OKF Knowledge endpoints
async def _save_okf_upload_sources(
    upload_dir: Path,
    display_name: str,
    files: Optional[List[UploadFile]],
    file: Optional[UploadFile],
    pasted_text: Optional[str],
) -> List[Path]:
    source_paths: List[Path] = []
    total = 0
    uploads = list(files or [])
    if file is not None:
        uploads.append(file)

    for upload in uploads:
        filename = Path(upload.filename or "knowledge.txt").name
        target = upload_dir / filename
        with target.open("wb") as temp_file:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="Knowledge upload exceeds 50MB",
                    )
                temp_file.write(chunk)
        source_paths.append(target)

    if pasted_text and pasted_text.strip():
        paste_name = sanitize_tool_name(display_name) or "pasted_knowledge"
        paste_path = upload_dir / f"{paste_name}.md"
        paste_path.write_text(pasted_text.strip(), encoding="utf-8")
        source_paths.append(paste_path)

    if not source_paths:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload knowledge files or paste text",
        )
    return source_paths


def _okf_job_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    return str(value)


def _okf_job_response(job: Any) -> Dict[str, Any]:
    if isinstance(job, OKFImportJob):
        return {
            "job_id": job.id,
            "status": job.status,
            "message": job.message or "",
            "bundle": job.bundle,
            "error": job.error,
            "warnings": job.warnings or [],
            "created_at": _okf_job_timestamp(job.created_at),
            "updated_at": _okf_job_timestamp(job.updated_at),
        }
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "message": job.get("message") or "",
        "bundle": job.get("bundle"),
        "error": job.get("error"),
        "warnings": job.get("warnings") or [],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }


def _update_okf_job(job_id: str, **updates: Any) -> None:
    job = OKF_IMPORT_JOBS.get(job_id)
    now = datetime.utcnow()
    if job:
        job.update(updates)
        job["updated_at"] = now.isoformat() + "Z"

    with get_db() as db:
        row = db.query(OKFImportJob).filter_by(id=job_id).first()
        if not row:
            return
        for key, value in updates.items():
            if hasattr(row, key):
                setattr(row, key, value)
        row.updated_at = now
        db.add(row)


def _create_okf_tool_for_bundle(
    bundle: Dict[str, Any],
    display_name: str,
    team_agent_id: Optional[int],
    visibility: str,
    current_user: str,
    assign_agent_id: Optional[int],
) -> int:
    tool_config = {
        "type": "okf_knowledge_graph",
        "description": f"Search local knowledge in {display_name.strip()}",
        "okf_bundle_id": bundle["id"],
        "queryable": bool(bundle.get("validation_summary", {}).get("queryable")),
        "display_name": display_name.strip(),
        "team_agent_id": team_agent_id,
        "retrieval": {
            "limit": 5,
            "expand_links": True,
        },
    }
    tool_id = database.create_custom_tool(
        f"{sanitize_tool_name(display_name)}_okf_{bundle['id']}",
        tool_config,
        icon="BookOpen",
        team_agent_id=team_agent_id,
        visibility=visibility,
        created_by_username=current_user,
    )
    bundle["tool_id"] = tool_id
    if assign_agent_id is not None:
        assigned = database.assign_tool_to_agent(
            agent_id=assign_agent_id,
            tool_id=tool_id,
            team_agent_id=team_agent_id,
        )
        if not assigned:
            raise OKFValidationError("Failed to auto-assign OKF capability to target agent")
    return tool_id


def _validate_okf_url_mode(import_mode, urls, file, files, pasted_text):
    if import_mode not in {"knowledge", "archive", "urls"}:
        raise HTTPException(status_code=400, detail="Import mode must be knowledge, archive, or urls")
    if import_mode == "urls":
        if file or files or pasted_text:
            raise HTTPException(status_code=400, detail="URL imports cannot include files or pasted text")
        from app.knowledge_urls import URLImportError, validate_urls
        try:
            return validate_urls(urls or [])
        except URLImportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if urls:
        raise HTTPException(status_code=400, detail="Select URL import mode to import URLs")
    return None


def _validate_queryable_upload(queryable, import_mode, file, files, pasted_text):
    if not queryable:
        return
    uploads = list(files or []) + ([file] if file is not None else [])
    names = [Path(upload.filename or "").name for upload in uploads]
    if len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="Use unique filenames for queryable uploads")
    if import_mode != "knowledge" or pasted_text or not any(
        Path(upload.filename or "").suffix.lower() in {".csv", ".xlsx"} for upload in uploads
    ):
        raise HTTPException(status_code=400, detail="Queryable data requires uploaded CSV or Excel (.xlsx) files")


def _run_okf_import_job(
    job_id: str,
    source_paths: List[str],
    import_mode: str,
    display_name: str,
    team_agent_id: Optional[int],
    visibility: str,
    current_user: str,
    create_tool: bool,
    assign_agent_id: Optional[int],
    cleanup_dir: str,
    urls: Optional[List[str]] = None,
    queryable: bool = False,
) -> None:
    try:
        _update_okf_job(job_id, status="processing", message="Preparing local knowledge")
        service = OKFService()
        paths = [Path(path) for path in source_paths]
        if import_mode == "archive":
            if len(paths) != 1:
                raise OKFValidationError("Advanced OKF archive import accepts one archive file")
            bundle = service.import_archive(
                archive_path=paths[0],
                display_name=display_name.strip(),
                team_agent_id=team_agent_id,
                visibility=visibility,
                created_by_username=current_user,
            )
        else:
            bundle = service.import_knowledge_files(
                source_paths=paths,
                **({"queryable": True} if queryable else {}),
                urls=urls,
                display_name=display_name.strip(),
                team_agent_id=team_agent_id,
                visibility=visibility,
                created_by_username=current_user,
                on_progress=lambda stage, source: _update_okf_job(job_id, message=f"{stage}: {source}" if source else stage),
            )

        # Queue processing already runs off the API request. Build vectors after
        # the OKF import transaction commits; failed embedding must not remove
        # the successfully imported source or its lexical search capability.
        from app.local_image_rag import enabled as image_search_enabled, try_index_bundle as index_images
        from app.local_audio_rag import try_index_bundle as index_audio
        from app.knowledge_audio import enabled as audio_search_enabled
        if audio_search_enabled():
            _update_okf_job(job_id, message="Indexing audio")
        audio_index = index_audio(bundle['id'])
        if audio_index['status'] == 'failed':
            bundle['validation_summary']['warnings'].append('Audio indexing failed. Retry reindex-vectors.')
        if image_search_enabled():
            _update_okf_job(job_id, message="Waiting to index images")
            def image_progress(completed: int, total: int, filename: Optional[str]) -> None:
                message = (
                    f"Indexing images · {completed}/{total} completed · {filename}"
                    if filename is not None
                    else f"Saving image index · {completed}/{total} processed"
                )
                _update_okf_job(job_id, message=message)
            image_index = index_images(bundle["id"], on_progress=image_progress)
        else:
            image_index = index_images(bundle["id"])
        if image_index["status"] == "failed":
            bundle["validation_summary"]["warnings"].append("Image indexing failed. Retry reindex-vectors.")
        from app.local_rag import enabled as hybrid_enabled, index_bundle
        if hybrid_enabled():
            try:
                _update_okf_job(job_id, message="Indexing text")
                index_bundle(bundle["id"])
            except Exception as vector_exc:
                import logging
                logging.getLogger(__name__).exception("Local vector index failed")
                _update_okf_job(job_id, message="Local vectors unavailable, lexical search remains ready")
                vector_warning = f"Local vector index failed: {type(vector_exc).__name__}"
                existing_warnings = list((bundle.get("validation_summary") or {}).get("warnings") or [])
                bundle["validation_summary"] = {**(bundle.get("validation_summary") or {}), "warnings": [*existing_warnings, vector_warning]}

        if create_tool:
            _update_okf_job(job_id, message="Creating agent capability")
            _create_okf_tool_for_bundle(
                bundle=bundle,
                display_name=display_name,
                team_agent_id=team_agent_id,
                visibility=visibility,
                current_user=current_user,
                assign_agent_id=assign_agent_id,
            )

        summary = bundle.get("validation_summary") or {}
        _update_okf_job(
            job_id,
            status="succeeded",
            message="Local knowledge is ready",
            bundle=bundle,
            warnings=summary.get("warnings", []),
        )
    except Exception as exc:
        _update_okf_job(
            job_id,
            status="failed",
            message="Import failed",
            error=str(exc),
        )
    finally:
        try:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        except Exception:
            pass


@router.get("/okf-bundles", response_model=List[OKFBundleResponse])
async def get_okf_bundles(
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get OKF bundles available to the selected Team Agent."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    return OKFService().list_bundles(team_agent_id=team_agent_id)


@router.get("/okf-bundles/import-capabilities")
async def get_knowledge_import_capabilities(
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    _require_resolved_team_access(current_user, team_agent_id, "admin")
    from app.knowledge_import_capabilities import import_capabilities
    return await import_capabilities()


@router.post("/okf-bundles/preview")
async def preview_okf_knowledge(
    team_agent_id: Optional[int] = None,
    display_name: str = Form("Knowledge Preview"),
    import_mode: str = Form("knowledge"),
    queryable: bool = Form(False),
    pasted_text: Optional[str] = Form(None),
    urls: Optional[List[str]] = Form(None),
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    current_user: str = Depends(get_current_user),
):
    """Preview friendly knowledge uploads before creating a local OKF bundle."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    urls = _validate_okf_url_mode(import_mode, urls, file, files, pasted_text)
    _validate_queryable_upload(queryable, import_mode, file, files, pasted_text)
    temp_dir = None
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="okf_preview_")
        source_paths = [] if urls is not None else await _save_okf_upload_sources(
            upload_dir=Path(temp_dir.name),
            display_name=display_name,
            files=files,
            file=file,
            pasted_text=pasted_text,
        )
        return await run_in_threadpool(
            OKFService().preview_knowledge_files,
            source_paths=source_paths,
            urls=urls,
            team_agent_id=team_agent_id,
            **({"queryable": True} if queryable else {}),
        )
    except OKFValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except HTTPException:
        raise
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


@router.post("/okf-bundles/import-jobs", response_model=OKFImportJobResponse)
async def start_okf_import_job(
    background_tasks: BackgroundTasks,
    team_agent_id: Optional[int] = None,
    display_name: str = Form(...),
    visibility: str = Form("team"),
    import_mode: str = Form("knowledge"),
    queryable: bool = Form(False),
    pasted_text: Optional[str] = Form(None),
    urls: Optional[List[str]] = Form(None),
    create_tool: bool = Form(True),
    assign_agent_id: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    current_user: str = Depends(get_current_user),
):
    """Start a background import job for local OKF knowledge."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    urls = _validate_okf_url_mode(import_mode, urls, file, files, pasted_text)
    _validate_queryable_upload(queryable, import_mode, file, files, pasted_text)
    if visibility not in ("team", "global"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visibility must be 'team' or 'global'",
        )
    if not display_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Display name is required",
        )
    if assign_agent_id is not None and not database.user_can_access_agent(current_user, assign_agent_id, "admin", team_agent_id=team_agent_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to assign tools to this agent",
        )

    upload_dir = Path(tempfile.mkdtemp(prefix="okf_import_job_"))
    try:
        source_paths = [] if urls is not None else await _save_okf_upload_sources(
            upload_dir=upload_dir,
            display_name=display_name,
            files=files,
            file=file,
            pasted_text=pasted_text,
        )
    except Exception:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise

    if import_mode == "archive" and len(source_paths) != 1:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Advanced OKF archive import accepts one archive file",
        )

    now_dt = datetime.utcnow()
    now = now_dt.isoformat() + "Z"
    job_id = str(uuid.uuid4())
    OKF_IMPORT_JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "message": "Import job queued",
        "bundle": None,
        "error": None,
        "warnings": [],
        "created_by": current_user,
        "team_agent_id": team_agent_id,
        "created_at": now,
        "updated_at": now,
    }
    admin = database.get_admin_by_username(current_user)
    with get_db() as db:
        db.add(OKFImportJob(
            id=job_id,
            status="queued",
            message="Import job queued",
            bundle=None,
            error=None,
            warnings=[],
            team_agent_id=team_agent_id,
            created_by_admin_id=admin.get("id") if admin else None,
            created_by_username=current_user,
            created_at=now_dt,
            updated_at=now_dt,
        ))
    background_tasks.add_task(
        _run_okf_import_job,
        job_id,
        [str(path) for path in source_paths],
        import_mode,
        display_name.strip(),
        team_agent_id,
        visibility,
        current_user,
        create_tool,
        assign_agent_id,
        str(upload_dir),
        urls,
        queryable,
    )
    return _okf_job_response(OKF_IMPORT_JOBS[job_id])


@router.get("/okf-bundles/import-jobs/{job_id}", response_model=OKFImportJobResponse)
async def get_okf_import_job(
    job_id: str,
    current_user: str = Depends(get_current_user),
):
    """Get the status of a background OKF import job."""
    with get_db() as db:
        job = db.query(OKFImportJob).filter_by(id=job_id).first()
        if job:
            if job.created_by_username != current_user:
                _require_resolved_team_access(current_user, job.team_agent_id, "admin")
            return _okf_job_response(job)

    job = OKF_IMPORT_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import job not found")
    if job.get("created_by") != current_user:
        _require_resolved_team_access(current_user, job.get("team_agent_id"), "admin")
    return _okf_job_response(job)


@router.post("/okf-bundles", response_model=OKFBundleResponse)
async def import_okf_bundle(
    team_agent_id: Optional[int] = None,
    display_name: str = Form(...),
    visibility: str = Form("team"),
    import_mode: str = Form("knowledge"),
    queryable: bool = Form(False),
    pasted_text: Optional[str] = Form(None),
    urls: Optional[List[str]] = Form(None),
    create_tool: bool = Form(True),
    assign_agent_id: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    current_user: str = Depends(get_current_user),
):
    """Import OKF knowledge from friendly uploads, pasted text, or advanced OKF archives."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    urls = _validate_okf_url_mode(import_mode, urls, file, files, pasted_text)
    _validate_queryable_upload(queryable, import_mode, file, files, pasted_text)
    if visibility not in ("team", "global"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visibility must be 'team' or 'global'",
        )
    if not display_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Display name is required",
        )
    if assign_agent_id is not None and not database.user_can_access_agent(current_user, assign_agent_id, "admin", team_agent_id=team_agent_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to assign tools to this agent",
        )

    temp_dir = None
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="okf_upload_")
        source_paths = [] if urls is not None else await _save_okf_upload_sources(
            upload_dir=Path(temp_dir.name),
            display_name=display_name,
            files=files,
            file=file,
            pasted_text=pasted_text,
        )

        service = OKFService()
        if import_mode == "archive":
            if len(source_paths) != 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Advanced OKF archive import accepts one archive file",
                )
            bundle = await run_in_threadpool(
                service.import_archive,
                archive_path=source_paths[0],
                display_name=display_name.strip(),
                team_agent_id=team_agent_id,
                visibility=visibility,
                created_by_username=current_user,
            )
        else:
            bundle = await run_in_threadpool(
                service.import_knowledge_files,
                source_paths=source_paths,
                **({"queryable": True} if queryable else {}),
                urls=urls,
                display_name=display_name.strip(),
                team_agent_id=team_agent_id,
                visibility=visibility,
                created_by_username=current_user,
            )

        if create_tool:
            _create_okf_tool_for_bundle(
                bundle=bundle,
                display_name=display_name,
                team_agent_id=team_agent_id,
                visibility=visibility,
                current_user=current_user,
                assign_agent_id=assign_agent_id,
            )

        # The legacy synchronous import endpoint also needs a fresh vector index.
        # Failure must not roll back the already-committed local OKF documents.
        from app.local_image_rag import try_index_bundle as index_images
        from app.local_audio_rag import try_index_bundle as index_audio
        audio_index = await run_in_threadpool(index_audio, bundle['id'])
        if audio_index['status'] == 'failed':
            bundle['validation_summary']['warnings'].append('Audio indexing failed. Retry reindex-vectors.')
        image_index = await run_in_threadpool(index_images, bundle["id"])
        if image_index["status"] == "failed":
            bundle["validation_summary"]["warnings"].append("Image indexing failed. Retry reindex-vectors.")
        from app.local_rag import enabled as hybrid_enabled, index_bundle
        if hybrid_enabled():
            try:
                await run_in_threadpool(index_bundle, bundle["id"])
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Could not index newly imported OKF bundle")
                bundle["vector_index_status"] = "failed"
            else:
                bundle["vector_index_status"] = "ready"
        return bundle
    except OKFValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to import OKF bundle: {str(e)}",
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _image_policy_bundle(db, bundle_id: int, team_agent_id: int, *, lock: bool = False):
    query = db.query(OKFBundle).filter_by(id=bundle_id)
    bundle = (query.with_for_update() if lock else query).first()
    if not bundle or not _bundle_available_to_team(db, bundle, team_agent_id):
        raise HTTPException(status_code=404, detail="OKF bundle not found")
    return bundle


def _can_edit_bundle(current_user: str, team_agent_id: int, bundle: OKFBundle) -> bool:
    admin = database.get_admin_by_username(current_user)
    super_admin = bool(admin and admin.get("is_super_admin"))
    return database.has_team_access(current_user, team_agent_id, "admin") and (
        bundle.owner_team_agent_id is None or bundle.owner_team_agent_id == team_agent_id or super_admin)


@router.post("/okf-bundles/table-drafts/import")
async def import_table_drafts(
    team_agent_id: Optional[int] = None,
    files: List[UploadFile] = File(...),
    current_user: str = Depends(get_current_user),
):
    _require_resolved_team_access(current_user, team_agent_id, "admin")
    _validate_queryable_upload(True, "knowledge", None, files, None)
    if any(Path(upload.filename or "").suffix.lower() not in {".csv", ".xlsx"} for upload in files):
        raise HTTPException(status_code=400, detail="Choose only CSV or Excel (.xlsx) files")
    from app.knowledge_table_editor import import_drafts
    try:
        with tempfile.TemporaryDirectory(prefix="table_drafts_") as temporary:
            paths = await _save_okf_upload_sources(Path(temporary), "tables", files, None, None)
            workbook = await run_in_threadpool(import_drafts, paths)
            return workbook.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Unable to import tables. Check file structure and size limits.") from exc


@router.get("/okf-bundles/{bundle_id}/tables")
async def get_editable_tables(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    with get_db() as db:
        bundle = _image_policy_bundle(db, bundle_id, team_agent_id)
        can_edit = _can_edit_bundle(current_user, team_agent_id, bundle)
    try:
        result = await run_in_threadpool(OKFService().editable_tables, bundle_id, team_agent_id)
        return {**result, "can_edit": can_edit}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Knowledge not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Table data is unavailable. Check the knowledge sources.") from exc


@router.put("/okf-bundles/{bundle_id}/tables")
async def save_editable_tables(
    bundle_id: int,
    request: Request,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    with get_db() as db:
        bundle = _image_policy_bundle(db, bundle_id, team_agent_id)
        if not _can_edit_bundle(current_user, team_agent_id, bundle):
            raise HTTPException(status_code=403, detail="Only the owning team can edit tables")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_ARCHIVE_BYTES:
            raise HTTPException(status_code=413, detail="Table data exceeds 50 MB")
    from pydantic import ValidationError
    from app.knowledge_table_editor import SaveEditableWorkbook, TableRevisionConflict
    try:
        payload = SaveEditableWorkbook.model_validate_json(bytes(body))
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail="Invalid table data. Check names, columns, rows and size limits.") from exc
    admin = database.get_admin_by_username(current_user)
    try:
        result = await run_in_threadpool(OKFService().save_editable_tables, bundle_id, team_agent_id, payload,
                                        super_admin=bool(admin and admin.get("is_super_admin")))
        return {**result, "can_edit": True}
    except TableRevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Only the owning team can edit tables") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Knowledge not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Unable to save tables. Check the data and size limits.") from exc


@router.get("/okf-bundles/{bundle_id}/image-search-settings", response_model=ImageSearchSettingsResponse)
async def get_image_search_settings(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    with get_db() as db:
        bundle = _image_policy_bundle(db, bundle_id, team_agent_id)
        return knowledge_image_policy.describe(db, bundle_id, _can_edit_bundle(current_user, team_agent_id, bundle))


@router.patch("/okf-bundles/{bundle_id}/image-search-settings", response_model=ImageSearchSettingsResponse)
async def update_image_search_settings(
    bundle_id: int,
    request: ImageSearchSettingsRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    with get_db() as db:
        bundle = _image_policy_bundle(db, bundle_id, team_agent_id, lock=True)
        if not _can_edit_bundle(current_user, team_agent_id, bundle):
            raise HTTPException(status_code=403, detail="Only the owning team can edit image search settings")
        if request.mode != knowledge_image_policy.active_mode():
            raise HTTPException(status_code=409, detail="Image search mode changed. Reload the settings before saving.")
        knowledge_image_policy.set_override(db, bundle_id, request.mode, request.min_score)
        result = knowledge_image_policy.describe(db, bundle_id, True, request.mode)
        db.commit()
        return result


@router.get("/okf-bundles/{bundle_id}", response_model=OKFBundleResponse)
async def get_okf_bundle(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get OKF bundle metadata."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    bundle = OKFService().get_bundle(bundle_id, team_agent_id=team_agent_id)
    if not bundle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    return bundle


@router.get("/okf-bundles/{bundle_id}/image")
async def get_okf_concept_image(
    bundle_id: int,
    concept_id: str,
    team_agent_id: Optional[int] = None,
    thumbnail: bool = False,
    current_user: str = Depends(get_current_user),
):
    """Read a document image using the same viewer access as its concept."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    image = await run_in_threadpool(
        OKFService().read_concept_image, bundle_id, concept_id, team_agent_id, thumbnail,
    )
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF image not found")
    data, mime = image
    return Response(content=data, media_type=mime, headers={
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    })


@router.get("/okf-bundles/{bundle_id}/concepts", response_model=List[OKFConceptResponse])
async def get_okf_concepts(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    query: Optional[str] = None,
    type: Optional[str] = None,
    tag: Optional[str] = None,
    current_user: str = Depends(get_current_user),
):
    """List concepts in an OKF bundle."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    if not OKFService().get_bundle(bundle_id, team_agent_id=team_agent_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    return OKFService().list_concepts(
        bundle_id=bundle_id,
        team_agent_id=team_agent_id,
        query=query,
        concept_type=type,
        tag=tag,
    )


@router.get("/okf-bundles/{bundle_id}/concepts/{concept_id:path}", response_model=OKFConceptResponse)
async def get_okf_concept(
    bundle_id: int,
    concept_id: str,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Read one OKF concept directly from the local bundle files."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    try:
        concept = OKFService().get_concept(bundle_id, concept_id, team_agent_id=team_agent_id)
    except OKFSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not concept:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF concept not found")
    return concept


@router.patch("/okf-bundles/{bundle_id}/concepts/{concept_id:path}", response_model=OKFConceptResponse)
async def update_okf_concept(
    bundle_id: int,
    concept_id: str,
    request: UpdateOKFConceptRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Edit one OKF concept source file and rebuild the local search index."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    bundle = OKFService().get_bundle(bundle_id, team_agent_id=team_agent_id)
    if not bundle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    admin = database.get_admin_by_username(current_user)
    if (
        bundle.get("owner_team_agent_id") is not None
        and bundle.get("owner_team_agent_id") != team_agent_id
        and not (admin and admin.get("is_super_admin"))
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owning team can edit this OKF bundle")
    try:
        updated = await run_in_threadpool(
            OKFService().update_concept,
            bundle_id=bundle_id,
            concept_id=concept_id,
            team_agent_id=team_agent_id,
            title=request.title,
            description=request.description,
            tags=request.tags,
            body=request.body,
            expected_updated_at=request.expected_updated_at,
        )
        # Keep vector retrieval current after an edit. Preserve the saved edit
        # even if shared GPU indexing fails; legacy lexical retrieval stays ready.
        from app.local_image_rag import try_index_bundle as index_images
        from app.local_audio_rag import try_index_bundle as index_audio
        audio_index = await run_in_threadpool(index_audio, bundle_id)
        if audio_index['status'] == 'failed':
            raise HTTPException(status_code=503, detail='Audio indexing failed. Retry reindex-vectors.')
        image_index = await run_in_threadpool(index_images, bundle_id)
        from app.local_rag import enabled as hybrid_enabled, index_bundle
        if hybrid_enabled():
            try:
                await run_in_threadpool(index_bundle, bundle_id)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Could not reindex edited OKF knowledge")
                raise HTTPException(
                    status_code=503,
                    detail="Document was saved but local vector reindex failed; retry reindex-vectors",
                )
        if image_index["status"] == "failed":
            raise HTTPException(status_code=503, detail="Knowledge was saved but image indexing failed. Retry reindex-vectors.")
        return updated
    except HTTPException:
        raise
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF concept not found")
    except OKFSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OKFValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to update OKF concept: {str(e)}")


@router.post("/okf-bundles/{bundle_id}/test", response_model=TestOKFBundleResponse)
async def test_okf_bundle(
    bundle_id: int,
    request: TestOKFBundleRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Test local OKF retrieval without calling external file search services."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "viewer")
    start_time = time.time()
    result = await run_in_threadpool(OKFService().query_bundle, bundle_id, request.query, team_agent_id=team_agent_id)
    return TestOKFBundleResponse(
        response=result["response"],
        concepts=result.get("concepts", []),
        images=result.get("images", []),
        audio=result.get("audio", []),
        response_time=time.time() - start_time,
    )


@router.post("/okf-bundles/{bundle_id}/reindex-vectors")
async def reindex_okf_vectors(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Re-embed a local knowledge bundle; never changes the embedding server."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    bundle = OKFService().get_bundle(bundle_id, team_agent_id=team_agent_id)
    if not bundle:
        raise HTTPException(status_code=404, detail="OKF bundle not found")
    admin = database.get_admin_by_username(current_user)
    if bundle.get("owner_team_agent_id") is not None and bundle.get("owner_team_agent_id") != team_agent_id and not (admin and admin.get("is_super_admin")):
        raise HTTPException(status_code=403, detail="Only owning team may reindex")
    from app.local_rag import enabled
    from app.local_image_rag import enabled as images_enabled
    from app.local_audio_rag import enabled as audio_enabled
    if not enabled() and not images_enabled() and not audio_enabled():
        raise HTTPException(status_code=409, detail="Enable LOCAL_KNOWLEDGE_HYBRID_ENABLED, LOCAL_KNOWLEDGE_IMAGES_ENABLED or LOCAL_KNOWLEDGE_AUDIO_ENABLED first")
    from fastapi.concurrency import run_in_threadpool
    try:
        return await run_in_threadpool(OKFService().reindex_hybrid, bundle_id, team_agent_id)
    except OKFSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("Local vector indexing failed")
        raise HTTPException(status_code=503, detail="Local vector indexing failed; check database and embedding service health") from exc


@router.post("/okf-bundles/{bundle_id}/reindex-source", response_model=OKFConceptResponse)
async def reindex_okf_source(
    bundle_id: int,
    request: ReindexOKFSourceRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    service = OKFService()
    bundle = service.get_bundle(bundle_id, team_agent_id=team_agent_id)
    if not bundle:
        raise HTTPException(status_code=404, detail="OKF bundle not found")
    admin = database.get_admin_by_username(current_user)
    if bundle.get("owner_team_agent_id") is not None and bundle["owner_team_agent_id"] != team_agent_id and not (admin and admin.get("is_super_admin")):
        raise HTTPException(status_code=403, detail="Only the owning team can refresh this knowledge")
    try:
        result = await run_in_threadpool(service.reindex_source, bundle_id, request.concept_id, team_agent_id,
                                         url=request.url, expected_updated_at=request.expected_updated_at)
        from app.local_image_rag import try_index_bundle as index_images
        from app.local_audio_rag import try_index_bundle as index_audio
        audio_index = await run_in_threadpool(index_audio, bundle_id)
        if audio_index['status'] == 'failed':
            raise HTTPException(status_code=503, detail='Audio indexing failed. Retry reindex-vectors.')
        image_index = await run_in_threadpool(index_images, bundle_id)
        from app.local_rag import enabled, index_bundle
        if enabled():
            try:
                await run_in_threadpool(index_bundle, bundle_id)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).exception("URL source saved but vector indexing failed")
                raise HTTPException(status_code=503, detail="URL content was replaced, but vector indexing failed. Retry reindex-vectors.") from exc
        if image_index["status"] == "failed":
            raise HTTPException(status_code=503, detail="Knowledge was saved but image indexing failed. Retry reindex-vectors.")
        return result
    except KeyError:
        raise HTTPException(status_code=404, detail="OKF source not found")
    except OKFSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OKFValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/okf-bundles/{bundle_id}/reindex", response_model=OKFBundleResponse)
async def reindex_okf_bundle(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Rebuild an OKF bundle index from its local source files."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    bundle = OKFService().get_bundle(bundle_id, team_agent_id=team_agent_id)
    if not bundle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    admin = database.get_admin_by_username(current_user)
    if (
        bundle.get("owner_team_agent_id") is not None
        and bundle.get("owner_team_agent_id") != team_agent_id
        and not (admin and admin.get("is_super_admin"))
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owning team can re-index this OKF bundle")
    try:
        result = await run_in_threadpool(OKFService().reindex_bundle, bundle_id, team_agent_id=team_agent_id)
        from app.local_image_rag import try_index_bundle as index_images
        from app.local_audio_rag import try_index_bundle as index_audio
        audio_index = result.get('audio_index') or await run_in_threadpool(index_audio, bundle_id)
        if audio_index['status'] == 'failed':
            raise HTTPException(status_code=503, detail='Audio indexing failed. Retry reindex-vectors.')
        image_index = await run_in_threadpool(index_images, bundle_id)
        from app.local_rag import enabled as hybrid_enabled, index_bundle
        if hybrid_enabled() and not result.get('vectors_refreshed'):
            try:
                await run_in_threadpool(index_bundle, bundle_id)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("OKF source reindexed but vector reindex failed")
                raise HTTPException(status_code=503, detail="OKF source saved; vector reindex failed. Retry reindex-vectors.")
        if image_index["status"] == "failed":
            raise HTTPException(status_code=503, detail="Knowledge was saved but image indexing failed. Retry reindex-vectors.")
        return result
    except HTTPException:
        raise
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    except OKFSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OKFValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to re-index OKF bundle: {str(e)}")


@router.delete("/okf-bundles/{bundle_id}", response_model=MessageResponse)
async def delete_okf_bundle(
    bundle_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Delete an owned OKF bundle, its local files, index rows, and tools."""
    team_agent_id = _require_resolved_team_access(current_user, team_agent_id, "admin")
    success = OKFService().delete_bundle(bundle_id, team_agent_id=team_agent_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OKF bundle not found")
    return MessageResponse(message="OKF bundle deleted successfully")


# File Store endpoints
@router.get("/file-stores", response_model=List[FileStoreResponse])
async def get_file_stores(current_user: str = Depends(get_current_user)):
    """Get all file stores"""
    require_team_admin_scope_access(current_user)
    stores = database.get_all_file_stores()
    return stores


@router.post("/file-stores", response_model=MessageResponse)
async def create_file_store(
    request: CreateFileStoreRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """Create a new file search store (legacy opt-in only)."""
    require_team_admin_scope_access(current_user)
    require_team_access(current_user, team_agent_id, "admin")
    _require_gemini_creation_enabled()
    try:
        from app.gemini_service import GeminiFileSearchService

        # Initialize Gemini service
        service = GeminiFileSearchService()

        # Create Gemini store
        result = service.create_store(display_name=request.display_name)
        gemini_store_id = result["store_id"]

        # Generate unique name from display name (sanitize for ASCII-only)
        name = sanitize_tool_name(request.display_name.lower())

        # Save to database
        store_id = database.create_file_store(
            name=name,
            gemini_store_id=gemini_store_id,
            display_name=request.display_name
        )

        # Auto-create tool if requested
        if request.create_tool:
            tool_name = f"{name}_search"
            tool_config = {
                "type": "gemini_file_search",
                "description": f"Search documents in {request.display_name}",
                "gemini_store_id": gemini_store_id
            }
            created_tool_id = database.create_custom_tool(
                tool_name,
                tool_config,
                icon="FileSearch",
                team_agent_id=team_agent_id,
                visibility="team" if team_agent_id else "global",
                created_by_username=current_user,
            )
            if request.assign_agent_id is not None:
                if not database.user_can_access_agent(current_user, request.assign_agent_id, "admin"):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="You do not have permission to assign tools to this agent",
                    )
                assigned = database.assign_tool_to_agent(
                    agent_id=request.assign_agent_id,
                    tool_id=created_tool_id,
                    team_agent_id=team_agent_id,
                )
                if not assigned:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Failed to auto-assign file store tool to target agent",
                    )

        return MessageResponse(
            message=f"File store created successfully with ID {store_id}. Gemini store: {gemini_store_id}"
        )

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create file store: {str(e)}"
        )


@router.delete("/file-stores/{store_id}", response_model=MessageResponse)
async def delete_file_store(
    store_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete a file store and optionally its Gemini store"""
    require_team_admin_scope_access(current_user)
    store = database.get_file_store_by_id(store_id)

    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File store not found"
        )

    try:
        from app.gemini_service import GeminiFileSearchService

        # Try to delete from Gemini (best effort)
        try:
            service = GeminiFileSearchService()
            service.delete_store(store["gemini_store_id"])
        except Exception as e:
            print(f"Warning: Could not delete Gemini store: {e}")

        # Delete from database (cascades to files)
        success = database.delete_file_store(store_id)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to delete file store from database"
            )

        return MessageResponse(message="File store deleted successfully")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete file store: {str(e)}"
        )


@router.get("/file-stores/{store_id}/files", response_model=List[FileStoreFileResponse])
async def get_files(
    store_id: int,
    current_user: str = Depends(get_current_user)
):
    """Get all files in a file store"""
    require_team_admin_scope_access(current_user)
    store = database.get_file_store_by_id(store_id)

    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File store not found"
        )

    files = database.get_files_by_store(store_id)
    return files


@router.post("/file-stores/{store_id}/upload", response_model=FileUploadJobStartResponse)
async def upload_file(
    store_id: int,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: str = Depends(get_current_user)
):
    """Upload a file to a Gemini file store (legacy opt-in only)."""
    require_team_admin_scope_access(current_user)
    _require_gemini_creation_enabled()
    store = database.get_file_store_by_id(store_id)

    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File store not found"
        )

    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file must have a filename",
        )

    try:
        temp_dir = Path("/tmp")
        safe_suffix = Path(file.filename).suffix if file.filename else ""
        temp_path = temp_dir / f"upload_{uuid.uuid4().hex}{safe_suffix}"
        file_size = 0
        chunk_size = 1024 * 1024

        with open(temp_path, "wb") as temp_file:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                file_size += len(chunk)
                if file_size > MAX_FILE_STORE_FILE_SIZE_BYTES:
                    temp_file.close()
                    temp_path.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="File is too large. Maximum supported size is 50MB per file.",
                    )
                temp_file.write(chunk)
        await file.close()

        job_id = uuid.uuid4().hex
        FILE_UPLOAD_JOBS[job_id] = {
            "job_id": job_id,
            "file_store_id": store_id,
            "filename": file.filename,
            "status": "queued",
            "progress": 0,
            "stage": "Queued for Gemini processing",
            "error": None,
            "uploaded_at": _utc_now_iso(),
            "completed_at": None,
        }
        background_tasks.add_task(
            _process_file_store_upload_job,
            job_id,
            store_id,
            store["gemini_store_id"],
            str(temp_path),
            file.filename,
            file_size,
        )

        return FileUploadJobStartResponse(
            job_id=job_id,
            status="queued",
            message=f"File '{file.filename}' accepted for processing",
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload file: {str(e)}"
        )


@router.get("/file-stores/upload-jobs/{job_id}", response_model=FileUploadJobResponse)
async def get_file_upload_job(
    job_id: str,
    current_user: str = Depends(get_current_user),
):
    """Get the current status of a file store upload job."""
    require_team_admin_scope_access(current_user)
    job = FILE_UPLOAD_JOBS.get(job_id)
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload job not found",
        )
    return FileUploadJobResponse(**job)


@router.delete("/file-stores/files/{file_id}", response_model=MessageResponse)
async def delete_file(
    file_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete a file from a file store"""
    require_team_admin_scope_access(current_user)
    # Note: Gemini API doesn't support individual file deletion
    # We only delete the record from our database
    success = database.delete_file(file_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File not found"
        )

    return MessageResponse(
        message="File record deleted successfully. Note: File remains in Gemini store."
    )


@router.post("/file-stores/{store_id}/test", response_model=TestFileStoreResponse)
async def test_file_store(
    store_id: int,
    request: TestFileStoreRequest,
    current_user: str = Depends(get_current_user)
):
    """Test a file store by querying it"""
    require_team_admin_scope_access(current_user)
    store = database.get_file_store_by_id(store_id)

    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File store not found"
        )

    try:
        from app.gemini_service import GeminiFileSearchService

        # Query the file store
        service = GeminiFileSearchService()
        start_time = time.time()
        result = service.query(
            store_id=store["gemini_store_id"],
            query=request.query
        )
        response_time = time.time() - start_time

        return TestFileStoreResponse(
            response=result["response"],
            grounding_sources=result.get("grounding_sources", []),
            metadata=result.get("metadata"),
            response_time=response_time
        )

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to test file store: {str(e)}"
        )


# VoIP Provider endpoints
@router.get("/voip-providers", response_model=List[VoIPProviderResponse])
async def get_voip_providers(current_user: str = Depends(get_current_user)):
    """Get all VoIP providers"""
    require_user_management_access(current_user)
    providers = database.get_all_voip_providers()
    
    # Initialize default Twilio provider if none exist
    if not providers:
        default_config = {
            "account_sid": "",
            "auth_token": "",
            "phone_number": ""
        }
        database.create_voip_provider("Twilio", "twilio", default_config, is_active=True)
        providers = database.get_all_voip_providers()

    return providers


@router.get("/voip-providers/{provider_id}", response_model=VoIPProviderResponse)
async def get_voip_provider(provider_id: int, current_user: str = Depends(get_current_user)):
    """Get a single VoIP provider by ID"""
    require_user_management_access(current_user)
    provider = database.get_voip_provider_by_id(provider_id)

    if not provider:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="VoIP provider not found"
        )

    return provider


@router.post("/voip-providers", response_model=MessageResponse)
async def create_voip_provider(
    request: CreateVoIPProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new VoIP provider"""
    require_user_management_access(current_user)
    try:
        provider_id = database.create_voip_provider(
            name=request.name,
            type=request.type,
            config=request.config,
            is_active=request.is_active
        )
        return MessageResponse(message=f"VoIP provider created successfully with ID {provider_id}")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create VoIP provider: {str(e)}"
        )


@router.put("/voip-providers/{provider_id}", response_model=MessageResponse)
async def update_voip_provider(
    provider_id: int,
    request: UpdateVoIPProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Update a VoIP provider"""
    require_user_management_access(current_user)
    success = database.update_voip_provider(
        provider_id=provider_id,
        name=request.name,
        type=request.type,
        config=request.config,
        is_active=request.is_active
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="VoIP provider not found"
        )

    return MessageResponse(message="VoIP provider updated successfully")


@router.delete("/voip-providers/{provider_id}", response_model=MessageResponse)
async def delete_voip_provider(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete a VoIP provider"""
    require_user_management_access(current_user)
    success = database.delete_voip_provider(provider_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="VoIP provider not found"
        )

    return MessageResponse(message="VoIP provider deleted successfully")


# Channel Config endpoints
@router.get("/channel-overview")
async def get_channel_overview(current_user: str = Depends(get_current_user)):
    from app.channel_overview import channel_overview
    return await run_in_threadpool(channel_overview, current_user)


@router.get("/channel-configs", response_model=List[ChannelConfigResponse])
async def get_channel_configs(
    response: Response,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    require_team_access(current_user, team_agent_id, "viewer")
    if team_agent_id is None:
        response.headers["Deprecation"] = "true"
        response.headers["Sunset"] = "Sat, 01 Aug 2026 00:00:00 GMT"
    configs = database.get_all_channel_configs(team_agent_id=team_agent_id)
    existing_types = {config["type"] for config in configs}
    team = database.get_team_agent_by_id(team_agent_id) if team_agent_id is not None else None
    team_prefix = f"/api/public/teams/{team['slug']}" if team else "/api/public"

    defaults = {
        "line": {
            "name": "Line Messaging",
            "config": {
                "channel_id": "",
                "channel_secret": "",
                "channel_access_token": "",
                "webhook_url": f"{team_prefix}/channels/line/webhook"
            },
            "is_active": False
        },
        "facebook": {
            "name": "Facebook Messaging",
            "config": {
                "page_id": "",
                "app_id": "",
                "app_secret": "",
                "page_access_token": "",
                "verify_token": "",
                "webhook_url": f"{team_prefix}/channels/facebook/webhook"
            },
            "is_active": False
        }
    }

    for channel_type, default in defaults.items():
        if channel_type not in existing_types:
            database.upsert_channel_config(
                channel_type=channel_type,
                name=default["name"],
                config=default["config"],
                is_active=default["is_active"],
                team_agent_id=team_agent_id,
            )

    return database.get_all_channel_configs(team_agent_id=team_agent_id)


@router.get("/channel-configs/{channel_type}", response_model=ChannelConfigResponse)
async def get_channel_config(
    channel_type: str,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    require_team_access(current_user, team_agent_id, "viewer")
    if channel_type not in {"line", "facebook"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported channel type"
        )

    config = database.get_channel_config(channel_type, team_agent_id=team_agent_id)
    if not config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Channel config not found"
        )

    return config


@router.put("/channel-configs/{channel_type}", response_model=ChannelConfigResponse)
async def update_channel_config(
    channel_type: str,
    request: UpdateChannelConfigRequest,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    require_team_access(current_user, team_agent_id, "admin")
    if channel_type not in {"line", "facebook"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported channel type"
        )

    keep = LINE_OBSERVATIONS if channel_type == "line" else ()
    return database.upsert_channel_config(
        channel_type=channel_type,
        name=request.name,
        config={key: value for key, value in request.config.items() if key not in keep},
        is_active=request.is_active,
        team_agent_id=team_agent_id,
        keep=keep,
    )


# LLM Provider endpoints
@router.get("/llm-providers", response_model=List[LLMProviderResponse])
async def get_llm_providers(current_user: str = Depends(get_current_user)):
    """Get all LLM providers"""
    from app import provider_service
    with database.get_db() as db:
        providers = provider_service.get_all_providers(db)
        return [
            LLMProviderResponse(
                id=p.id,
                name=p.name,
                base_url=p.base_url,
                api_key=p.api_key,
                is_default=p.is_default,
                created_at=p.created_at.isoformat(),
                updated_at=p.updated_at.isoformat()
            )
            for p in providers
        ]


@router.post("/llm-providers", response_model=CreatedProviderResponse)
async def create_llm_provider(
    request: CreateLLMProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        try:
            provider = provider_service.create_provider(db, request)
            return CreatedProviderResponse(message=f"Provider created successfully with ID {provider.id}", provider_id=provider.id)
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create provider: {str(e)}"
            )


@router.put("/llm-providers/{provider_id}", response_model=MessageResponse)
async def update_llm_provider(
    provider_id: int,
    request: UpdateLLMProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Update an LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        provider = provider_service.update_provider(db, provider_id, request)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        return MessageResponse(message="Provider updated successfully")


@router.delete("/llm-providers/{provider_id}", response_model=MessageResponse)
async def delete_llm_provider(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete an LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        success = provider_service.delete_provider(db, provider_id)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        return MessageResponse(message="Provider deleted successfully")


@router.get("/llm-providers/{provider_id}/models", response_model=List[dict])
async def get_provider_models(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Fetch available models from the provider"""
    from app import provider_service
    with database.get_db() as db:
        provider = provider_service.get_provider_by_id(db, provider_id)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        
        try:
            models = await provider_service.get_available_models(provider)
            # Return raw model data (usually list of objects or dicts)
            # If models are pydantic objects, dump them
            return [m.model_dump() if hasattr(m, 'model_dump') else m for m in models]
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to fetch models: {str(e)}"
            )


@router.put("/voip-providers/{provider_id}", response_model=MessageResponse)
async def update_voip_provider(
    provider_id: int,
    request: UpdateVoIPProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Update an existing VoIP provider"""
    require_user_management_access(current_user)
    success = database.update_voip_provider(
        provider_id=provider_id,
        name=request.name,
        type=request.type,
        config=request.config,
        is_active=request.is_active
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="VoIP provider not found"
        )

    return MessageResponse(message="VoIP provider updated successfully")


@router.delete("/voip-providers/{provider_id}", response_model=MessageResponse)
async def delete_voip_provider(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete a VoIP provider"""
    require_user_management_access(current_user)
    success = database.delete_voip_provider(provider_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="VoIP provider not found"
        )

    return MessageResponse(message="VoIP provider deleted successfully")


# Analytics endpoints
@router.get("/analytics/summary")
async def get_analytics_summary(
    period: str = "today",
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """
    Get analytics summary for dashboard

    Args:
        period: 'today', 'week', 'month', or 'all'
    """
    try:
        scope = analytics_teams(current_user, team_agent_id)
        summary = database.get_analytics_summary(period, team_ids=scope and scope.teams,
                                                 include_unassigned=bool(scope and scope.unassigned))
        return summary
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get analytics summary: {str(e)}"
        )


@router.get("/analytics/conversations")
async def get_conversations(
    limit: int = 50,
    offset: int = 0,
    outcome: str = None,
    sentiment: str = None,
    topic: str = None,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """
    Get list of conversations with optional filters

    Args:
        limit: Maximum number of conversations to return (default: 50)
        offset: Number of conversations to skip (default: 0)
        outcome: Filter by outcome ('resolved', 'escalated', 'abandoned', 'ongoing')
        sentiment: Filter by sentiment ('positive', 'neutral', 'negative')
        topic: Filter by primary topic
    """
    try:
        teams = analytics_teams(current_user, team_agent_id)
        if teams is not None and teams.empty:
            return {"conversations": [], "total": 0, "limit": limit, "offset": offset}
        conn = database.get_db_connection()
        cursor = conn.cursor()

        # Build query with filters (PostgreSQL syntax with %s)
        query = """
            SELECT
                c.id,
                c.session_id,
                c.started_at,
                c.ended_at,
                c.duration_seconds,
                c.total_messages,
                c.user_messages,
                c.agent_messages,
                c.agents_involved,
                c.tools_used,
                c.outcome,
                c.enrichment_status,
                c.team_agent_id,
                t.name as team_agent_name,
                ca.overall_sentiment,
                ca.sentiment_score,
                ca.primary_topic,
                ca.resolution_quality,
                ca.urgency_level
            FROM conversations c
            LEFT JOIN conversation_analytics ca ON c.id = ca.conversation_id
            LEFT JOIN team_agents t ON c.team_agent_id = t.id
            WHERE c.enrichment_status != 'skipped'
        """
        params = []

        if outcome:
            query += " AND c.outcome = %s"
            params.append(outcome)

        if sentiment:
            query += " AND ca.overall_sentiment = %s"
            params.append(sentiment)

        if topic:
            query += " AND ca.primary_topic = %s"
            params.append(topic)

        if teams is not None:
            query += " AND " + teams.sql("c.team_agent_id")
            params.extend(teams.params())

        query += " ORDER BY c.started_at DESC LIMIT %s OFFSET %s"
        params.extend([limit, offset])

        cursor.execute(query, params)
        rows = cursor.fetchall()

        # RealDictCursor returns dict-like rows, convert to regular dicts
        conversations = []
        for row in rows:
            conv_dict = dict(row)
            # Convert datetime to ISO format string
            if conv_dict.get('started_at'):
                conv_dict['started_at'] = conv_dict['started_at'].isoformat()
            if conv_dict.get('ended_at'):
                conv_dict['ended_at'] = conv_dict['ended_at'].isoformat()
            # agents_involved and tools_used are already Python lists from JSONB
            conversations.append(conv_dict)

        # Get total count for pagination (PostgreSQL syntax)
        count_query = "SELECT COUNT(*) FROM conversations c LEFT JOIN conversation_analytics ca ON c.id = ca.conversation_id WHERE c.enrichment_status != 'skipped'"
        count_params = []
        if outcome:
            count_query += " AND c.outcome = %s"
            count_params.append(outcome)
        if sentiment:
            count_query += " AND ca.overall_sentiment = %s"
            count_params.append(sentiment)
        if topic:
            count_query += " AND ca.primary_topic = %s"
            count_params.append(topic)
        if teams is not None:
            count_query += " AND " + teams.sql("c.team_agent_id")
            count_params.extend(teams.params())

        cursor.execute(count_query, count_params)
        total = cursor.fetchone()["count"]

        conn.close()

        return {
            "conversations": conversations,
            "total": total,
            "limit": limit,
            "offset": offset
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"❌ Get conversations error: {error_trace}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get conversations: {str(e)}"
        )


@router.get("/analytics/conversations/{conversation_id}")
async def get_conversation_detail(
    conversation_id: int,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """
    Get detailed conversation information including messages and analytics
    """
    try:
        teams = analytics_teams(current_user, team_agent_id)
        conn = database.get_db_connection()
        cursor = conn.cursor()

        # Get conversation metadata (PostgreSQL syntax)
        if teams is not None:
            cursor.execute(
                "SELECT * FROM conversations WHERE id = %s AND " + teams.sql("team_agent_id"),
                (conversation_id, *teams.params())
            )
        else:
            cursor.execute(
                "SELECT * FROM conversations WHERE id = %s",
                (conversation_id,)
            )
        conv_row = cursor.fetchone()

        if not conv_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found"
            )

        # RealDictCursor returns dict-like rows
        conversation = dict(conv_row)

        # Resolve team name if team_agent_id is set
        if conversation.get('team_agent_id'):
            team = database.get_team_agent_by_id(conversation['team_agent_id'])
            conversation['team_agent_name'] = team['name'] if team else None
        else:
            conversation['team_agent_name'] = None

        # Convert datetime to ISO format string
        if conversation.get('started_at'):
            conversation['started_at'] = conversation['started_at'].isoformat()
        if conversation.get('ended_at'):
            conversation['ended_at'] = conversation['ended_at'].isoformat()
        if conversation.get('created_at'):
            conversation['created_at'] = conversation['created_at'].isoformat()
        # agents_involved and tools_used are already Python lists from JSONB

        # Get messages
        messages = database.get_conversation_messages(conversation_id)

        # Get analytics if available (PostgreSQL syntax)
        cursor.execute(
            "SELECT * FROM conversation_analytics WHERE conversation_id = %s",
            (conversation_id,)
        )
        analytics_row = cursor.fetchone()

        analytics = None
        if analytics_row:
            # RealDictCursor returns dict-like rows
            analytics = dict(analytics_row)

            # Convert datetime to ISO format string
            if analytics.get('analyzed_at'):
                analytics['analyzed_at'] = analytics['analyzed_at'].isoformat()
            # JSON fields (topics, issues_identified, customer_pain_points, suggestions)
            # are already Python lists from JSONB, no need to parse

        conn.close()

        return {
            "conversation": conversation,
            "messages": messages,
            "analytics": analytics
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get conversation detail: {str(e)}"
        )


@router.get("/analytics/trends")
async def get_analytics_trends(
    period: str = "week",
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user)
):
    """
    Get analytics trends over time for charts

    Args:
        period: 'week' or 'month'
    """
    try:
        teams = analytics_teams(current_user, team_agent_id)
        conn = database.get_db_connection()
        cursor = conn.cursor()

        # Determine number of days
        days = 7 if period == "week" else 30

        team_filter = " AND " + teams.sql("team_agent_id") if teams is not None else ""
        team_join_filter = " AND " + teams.sql("c.team_agent_id") if teams is not None else ""

        # Daily conversation volume (PostgreSQL syntax)
        cursor.execute(
            f"""
            SELECT DATE(started_at) as date, COUNT(*) as count
            FROM conversations
            WHERE DATE(started_at) >= CURRENT_DATE - INTERVAL '{days} days'
            AND enrichment_status != 'skipped'
            {team_filter}
            GROUP BY DATE(started_at)
            ORDER BY date ASC
            """,
            teams.params() if teams is not None else None
        )
        volume_rows = cursor.fetchall()
        daily_volume = [{"date": str(row["date"]) if row["date"] else None, "count": row["count"]} for row in volume_rows]

        # Daily sentiment trend (PostgreSQL syntax)
        cursor.execute(
            f"""
            SELECT DATE(c.started_at) as date, AVG(ca.sentiment_score) as avg_sentiment
            FROM conversation_analytics ca
            JOIN conversations c ON ca.conversation_id = c.id
            WHERE DATE(c.started_at) >= CURRENT_DATE - INTERVAL '{days} days'
            AND c.enrichment_status != 'skipped'
            AND ca.sentiment_score IS NOT NULL
            {team_join_filter}
            GROUP BY DATE(c.started_at)
            ORDER BY date ASC
            """,
            teams.params() if teams is not None else None
        )
        sentiment_rows = cursor.fetchall()
        daily_sentiment = [{"date": str(row["date"]) if row["date"] else None, "sentiment": round(row["avg_sentiment"], 2) if row["avg_sentiment"] else 0} for row in sentiment_rows]

        # Agent performance (PostgreSQL JSON array access)
        cursor.execute(
            f"""
            SELECT
                c.agents_involved->>0 as agent_name,
                COUNT(*) as total_conversations,
                AVG(ca.agent_performance_score) as avg_performance,
                AVG(ca.empathy_score) as avg_empathy,
                AVG(ca.response_clarity_score) as avg_clarity,
                COUNT(CASE WHEN c.outcome = 'resolved' THEN 1 END) * 100.0 / COUNT(*) as resolution_rate
            FROM conversations c
            LEFT JOIN conversation_analytics ca ON c.id = ca.conversation_id
            WHERE c.agents_involved IS NOT NULL
            AND c.agents_involved::text != '[]'
            AND c.enrichment_status != 'skipped'
            {team_join_filter}
            GROUP BY c.agents_involved->>0
            HAVING COUNT(*) >= 1
            ORDER BY total_conversations DESC
            LIMIT 10
            """,
            teams.params() if teams is not None else None
        )
        agent_rows = cursor.fetchall()
        agent_performance = []
        for row in agent_rows:
            agent_name = row["agent_name"]
            if agent_name:
                # Remove quotes if present (JSON string value)
                if isinstance(agent_name, str):
                    agent_name = agent_name.strip('"')
                agent_performance.append({
                    "agent": agent_name,
                    "conversations": row["total_conversations"],
                    "performance": round(row["avg_performance"] * 100, 1) if row["avg_performance"] else 0,
                    "empathy": round(row["avg_empathy"] * 100, 1) if row["avg_empathy"] else 0,
                    "clarity": round(row["avg_clarity"] * 100, 1) if row["avg_clarity"] else 0,
                    "resolution_rate": round(row["resolution_rate"], 1) if row["resolution_rate"] else 0
                })

        conn.close()

        return {
            "daily_volume": daily_volume,
            "daily_sentiment": daily_sentiment,
            "agent_performance": agent_performance
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"❌ Analytics trends error: {error_trace}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get analytics trends: {str(e)}"
        )


@router.get("/analytics/sessions-by-team")
async def get_sessions_by_team(
    period: str = "day",
    current_user: str = Depends(get_current_user),
):
    """Get stacked session counts by time bucket and team with permission filtering."""
    try:
        if period not in {"day", "week", "month"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Period must be one of: day, week, month",
            )

        accessible_team_ids = database.get_accessible_team_ids(current_user, "viewer")
        conn = database.get_db_connection()
        cursor = conn.cursor()

        if accessible_team_ids == []:
            return {"series": [], "teams": []}

        if period == "day":
            bucket_trunc = "hour"
            bucket_step = "1 hour"
            start_expr = "date_trunc('day', CURRENT_TIMESTAMP)"
            end_expr = "date_trunc('day', CURRENT_TIMESTAMP) + interval '1 day'"
        elif period == "week":
            bucket_trunc = "day"
            bucket_step = "1 day"
            start_expr = "date_trunc('week', CURRENT_TIMESTAMP)"
            end_expr = "date_trunc('week', CURRENT_TIMESTAMP) + interval '7 days'"
        else:
            bucket_trunc = "day"
            bucket_step = "1 day"
            start_expr = "date_trunc('month', CURRENT_TIMESTAMP)"
            end_expr = "date_trunc('month', CURRENT_TIMESTAMP) + interval '1 month'"

        team_filter = ""
        params: list = []
        if accessible_team_ids is not None:
            team_filter = "AND c.team_agent_id = ANY(%s)"
            params.append(accessible_team_ids)

        cursor.execute(
            f"""
            WITH bounds AS (
                SELECT
                    {start_expr} AS start_ts,
                    {end_expr} AS end_ts
            ),
            buckets AS (
                SELECT
                    generate_series(
                        (SELECT start_ts FROM bounds),
                        (SELECT end_ts - interval '{bucket_step}' FROM bounds),
                        interval '{bucket_step}'
                    ) AS bucket_start
            ),
            session_counts AS (
                SELECT
                    date_trunc('{bucket_trunc}', c.started_at) AS bucket_start,
                    COALESCE(t.name, 'Unknown Team') AS team_agent_name,
                    COUNT(*) AS session_count
                FROM conversations c
                LEFT JOIN team_agents t ON t.id = c.team_agent_id
                WHERE c.started_at >= (SELECT start_ts FROM bounds)
                  AND c.started_at < (SELECT end_ts FROM bounds)
                  AND c.enrichment_status != 'skipped'
                  {team_filter}
                GROUP BY 1, 2
            )
            SELECT
                b.bucket_start,
                sc.team_agent_name,
                sc.session_count
            FROM buckets b
            LEFT JOIN session_counts sc ON sc.bucket_start = b.bucket_start
            ORDER BY b.bucket_start ASC, sc.team_agent_name ASC
            """,
            params,
        )
        rows = cursor.fetchall()
        conn.close()

        bucket_map: dict[str, dict] = {}
        teams: list[str] = []
        for row in rows:
            bucket_start = row["bucket_start"]
            if bucket_start is None:
                continue
            bucket_key = bucket_start.isoformat()
            if period == "day":
                label = bucket_start.strftime("%H:%M")
            elif period == "week":
                label = bucket_start.strftime("%a")
            else:
                label = bucket_start.strftime("%d")

            if bucket_key not in bucket_map:
                bucket_map[bucket_key] = {"label": label}

            team_name = row["team_agent_name"]
            count = row["session_count"]
            if not team_name or count is None:
                continue
            bucket_map[bucket_key][team_name] = count
            if team_name not in teams:
                teams.append(team_name)

        series = [bucket_map[k] for k in sorted(bucket_map.keys())]
        for point in series:
            for team_name in teams:
                point.setdefault(team_name, 0)

        return {"series": series, "teams": teams}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get sessions by team: {str(e)}",
        )


@router.delete("/conversations", response_model=MessageResponse)
async def delete_conversations(current_user: str = Depends(get_current_user)):
    """Delete all conversation history (messages, analytics, summaries)."""
    # It wipes every team's history, so only an administrator of the whole system may do it.
    require_super_admin(current_user)
    try:
        result = database.delete_all_conversations()
        return MessageResponse(
            message=(
                "Conversation history deleted "
                f"(conversations: {result.get('conversations', 0)}, "
                f"messages: {result.get('messages', 0)}, "
                f"analytics: {result.get('analytics', 0)}, "
                f"summaries: {result.get('summaries', 0)})"
            )
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete conversations: {str(e)}"
        )


# API Key endpoints
@router.get("/api-keys", response_model=List[ApiKeyResponse])
async def get_api_keys(
    response: Response,
    team_agent_id: Optional[int] = None,
    current_user: str = Depends(get_current_user),
):
    """Get all API keys"""
    require_team_access(current_user, team_agent_id, "viewer")
    if team_agent_id is None:
        response.headers["Deprecation"] = "true"
        response.headers["Sunset"] = "Sat, 01 Aug 2026 00:00:00 GMT"
    keys = database.get_all_api_keys(team_agent_id=team_agent_id)
    return keys


@router.get("/api-keys/{key_id}", response_model=ApiKeyResponse)
async def get_api_key(key_id: int, current_user: str = Depends(get_current_user)):
    """Get a single API key by ID"""
    key = database.get_api_key_by_id(key_id)

    if not key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found"
        )
    require_team_access(current_user, key.get("team_agent_id"), "viewer")

    return key


@router.post("/api-keys", response_model=MessageResponse)
async def create_api_key(
    request: CreateApiKeyRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new API key"""
    require_team_access(current_user, request.team_agent_id, "admin")
    import secrets
    from datetime import timedelta

    try:
        # Generate a secure random API key
        api_key = f"sk_{secrets.token_urlsafe(32)}"

        # Calculate expiration date if specified
        expires_at = None
        if request.expires_days:
            from datetime import datetime
            expires_at = datetime.utcnow() + timedelta(days=request.expires_days)

        # Create the API key
        key_id = database.create_api_key(
            name=request.name,
            key=api_key,
            expires_at=expires_at,
            created_by=current_user,
            allowed_domains=request.allowed_domains,
            voice_response_enabled=request.voice_response_enabled,
            team_agent_id=request.team_agent_id,
            channel_type=request.channel_type or "web_widget",
        )

        return MessageResponse(
            message=f"API key created successfully. Key: {api_key} (Save this key securely - it won't be shown again!)"
        )

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create API key: {str(e)}"
        )


@router.put("/api-keys/{key_id}", response_model=MessageResponse)
async def update_api_key(
    key_id: int,
    request: UpdateApiKeyRequest,
    current_user: str = Depends(get_current_user)
):
    """Update an API key"""
    existing_key = database.get_api_key_by_id(key_id)
    if not existing_key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found"
        )
    require_team_access(current_user, existing_key.get("team_agent_id"), "admin")
    require_team_access(current_user, request.team_agent_id, "admin")
    from datetime import datetime

    # Parse expires_at if provided
    expires_at = None
    if request.expires_at:
        expires_at = datetime.fromisoformat(request.expires_at)

    success = database.update_api_key(
        key_id=key_id,
        name=request.name,
        is_active=request.is_active,
        expires_at=expires_at,
        allowed_domains=request.allowed_domains,
        voice_response_enabled=request.voice_response_enabled,
        team_agent_id=request.team_agent_id,
        channel_type=request.channel_type,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found"
        )

    return MessageResponse(message="API key updated successfully")


@router.delete("/api-keys/{key_id}", response_model=MessageResponse)
async def delete_api_key(
    key_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete an API key"""
    key = database.get_api_key_by_id(key_id)
    if not key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found"
        )
    require_team_access(current_user, key.get("team_agent_id"), "admin")
    theme = database.get_api_key_theme(key_id) or {}
    success = database.delete_api_key(key_id)
    if success:
        widget_theme.delete_logo(theme.get("logo"))

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found"
        )

    return MessageResponse(message="API key deleted successfully")


# LLM Provider endpoints
@router.get("/llm-providers", response_model=List[LLMProviderResponse])
async def get_llm_providers(current_user: str = Depends(get_current_user)):
    """Get all LLM providers"""
    from app import provider_service
    with database.get_db() as db:
        providers = provider_service.get_all_providers(db)
        return [
            LLMProviderResponse(
                id=p.id,
                name=p.name,
                base_url=p.base_url,
                api_key=p.api_key,
                is_default=p.is_default,
                created_at=p.created_at.isoformat(),
                updated_at=p.updated_at.isoformat()
            )
            for p in providers
        ]


@router.post("/llm-providers", response_model=CreatedProviderResponse)
async def create_llm_provider(
    request: CreateLLMProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        try:
            provider = provider_service.create_provider(db, request)
            return CreatedProviderResponse(message=f"Provider created successfully with ID {provider.id}", provider_id=provider.id)
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create provider: {str(e)}"
            )


@router.put("/llm-providers/{provider_id}", response_model=MessageResponse)
async def update_llm_provider(
    provider_id: int,
    request: UpdateLLMProviderRequest,
    current_user: str = Depends(get_current_user)
):
    """Update an LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        provider = provider_service.update_provider(db, provider_id, request)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        return MessageResponse(message="Provider updated successfully")


@router.delete("/llm-providers/{provider_id}", response_model=MessageResponse)
async def delete_llm_provider(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Delete an LLM provider (super admin only)"""
    require_super_admin(current_user)
    from app import provider_service
    with database.get_db() as db:
        success = provider_service.delete_provider(db, provider_id)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        return MessageResponse(message="Provider deleted successfully")


@router.get("/llm-providers/{provider_id}/models", response_model=List[dict])
async def get_provider_models(
    provider_id: int,
    current_user: str = Depends(get_current_user)
):
    """Fetch available models from the provider"""
    from app import provider_service
    with database.get_db() as db:
        provider = provider_service.get_provider_by_id(db, provider_id)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )
        
        try:
            models = await provider_service.get_available_models(provider)
            # Return raw model data (usually list of objects or dicts)
            return [m.model_dump() if hasattr(m, 'model_dump') else m for m in models]
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to fetch models: {str(e)}"
            )


# ============================================================================
# Public Endpoints (No Authentication Required)
# ============================================================================

public_router = APIRouter(prefix="/api/public", tags=["public"])
public_router.include_router(convohub_registry_line_public)
public_router.include_router(convohub_whatsapp_public)
public_router.include_router(workspace_invite_router)


@public_router.post("/channels/line/webhook")
async def line_messaging_webhook(request: Request):
    from app.messaging import get_line_client_from_db, handle_message as run_agent
    import asyncio as _asyncio

    body = await request.body()
    body_str = body.decode("utf-8")
    signature = request.headers.get("X-Line-Signature", "")

    client = get_line_client_from_db(lambda channel_type: database.get_channel_config(channel_type))
    if not client:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="LINE channel is not configured")

    if not client.validate_signature(body_str, signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid LINE signature")

    events = client.parse_events(body_str, signature)

    # Process text events asynchronously
    for event in events:
        if event.get("message_type") != "text":
            continue
        reply_token = event.get("reply_token")
        user_id = event.get("user_id", "unknown")
        text = event.get("text", "")

        if reply_token and text:
            try:
                response_text = await run_agent("line", user_id, text)
                if response_text:
                    client.reply_text(reply_token, response_text)
            except Exception:
                pass  # Don't fail the webhook if one message fails

    return {
        "success": True,
        "channel": "line",
        "events_processed": len(events),
    }


@public_router.get("/channels/facebook/webhook")
async def facebook_messaging_verify(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    challenge = params.get("hub.challenge")
    verify_token = params.get("hub.verify_token")

    config = database.get_channel_config("facebook")
    expected_token = (config or {}).get("config", {}).get("verify_token")

    if mode == "subscribe" and challenge and expected_token and verify_token == expected_token:
        return Response(content=challenge, media_type="text/plain")

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid Facebook webhook verification token"
    )


@public_router.post("/channels/facebook/webhook")
async def facebook_messaging_webhook(request: Request):
    from app.messaging import get_facebook_client_from_db, handle_message as run_agent
    import asyncio as _asyncio

    payload = await request.json()

    client = get_facebook_client_from_db(lambda channel_type: database.get_channel_config(channel_type))
    if not client:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Facebook channel is not configured")

    events = client.parse_events(payload)

    for event in events:
        sender_id = event.get("sender_id")
        text = event.get("text")

        if event.get("message_type") != "text" or not text:
            continue
        if not sender_id:
            continue

        try:
            response_text = await run_agent("facebook", sender_id, text)
            if response_text:
                client.send_text(sender_id, response_text)
        except Exception:
            pass

    return {
        "success": True,
        "channel": "facebook",
        "entries_processed": len(events),
    }


# Team-scoped channel webhooks
@public_router.post("/teams/{team_slug}/channels/line/webhook")
async def team_line_webhook(team_slug: str, request: Request, background: BackgroundTasks):
    """LINE webhook scoped to a specific Team Agent"""
    from app.messaging import get_line_client_from_db, handle_message as run_agent

    # Resolve team
    team = database.get_team_agent_by_slug(team_slug)
    if not team:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

    if pilot_enabled(team["id"]):
        if team.get("status") != "active":
            raise HTTPException(404, "Team not available")
        return await receive_webhook(team["id"], request, background)

    body = await request.body()
    body_str = body.decode("utf-8")
    signature = request.headers.get("X-Line-Signature", "")

    client = get_line_client_from_db(database.get_channel_config, team_agent_id=team["id"])
    if not client:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="LINE channel is not configured")

    if not client.validate_signature(body_str, signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid LINE signature")

    events = client.parse_events(body_str, signature)
    team_agent_id = team["id"]

    for event in events:
        if event.get("message_type") != "text":
            continue
        reply_token = event.get("reply_token")
        user_id = event.get("user_id", "unknown")
        text = event.get("text", "")

        if reply_token and text:
            try:
                response_text = await run_agent("line", user_id, text, team_agent_id=team_agent_id)
                if response_text:
                    client.reply_text(reply_token, response_text)
            except Exception:
                pass

    return {
        "success": True,
        "channel": "line",
        "team": team_slug,
        "events_processed": len(events),
    }


@public_router.get("/teams/{team_slug}/channels/facebook/webhook")
async def team_facebook_verify(team_slug: str, request: Request):
    """Facebook webhook verification scoped to a specific Team Agent"""
    team = database.get_team_agent_by_slug(team_slug)
    if not team:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

    params = request.query_params
    mode = params.get("hub.mode")
    challenge = params.get("hub.challenge")
    verify_token = params.get("hub.verify_token")

    config = database.get_channel_config("facebook", team_agent_id=team["id"])
    expected_token = (config or {}).get("config", {}).get("verify_token")

    if mode == "subscribe" and challenge and expected_token and verify_token == expected_token:
        return Response(content=challenge, media_type="text/plain")

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid Facebook webhook verification token"
    )


@public_router.post("/teams/{team_slug}/channels/facebook/webhook")
async def team_facebook_webhook(team_slug: str, request: Request):
    """Facebook webhook scoped to a specific Team Agent"""
    from app.messaging import get_facebook_client_from_db, handle_message as run_agent

    team = database.get_team_agent_by_slug(team_slug)
    if not team:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

    body = await request.json()
    client = get_facebook_client_from_db(database.get_channel_config, team_agent_id=team["id"])
    if not client:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Facebook channel is not configured")

    events = client.parse_events(body)
    team_agent_id = team["id"]

    for event in events:
        if event.get("message_type") != "text":
            continue
        sender_id = event.get("sender_id")
        text = event.get("text", "")

        if sender_id and text:
            try:
                response_text = await run_agent("facebook", sender_id, text, team_agent_id=team_agent_id)
                if response_text:
                    client.send_text(sender_id, response_text)
            except Exception:
                pass

    return {
        "success": True,
        "channel": "facebook",
        "team": team_slug,
        "entries_processed": len(events),
    }


@public_router.get("/widget-config/{slug}")
async def get_widget_config_by_slug(slug: str):
    """
    Publicly accessible endpoint to get widget configuration by slug.
    This hides the API key from the frontend until the page loads.
    """
    key_data = database.get_api_key_by_slug(slug)
    
    if not key_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shortcut not found"
        )
        
    if not key_data.get("is_active"):
         raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Shortcut is inactive"
        )

    return {
        "apiKey": key_data["key"],
        "voice_response_enabled": key_data.get("voice_response_enabled", True),
        "team_agent_id": key_data.get("team_agent_id"),
        "channel_type": key_data.get("channel_type"),
        "theme": widget_theme.public_theme(database.get_api_key_theme(key_data["id"])),
    }


from app.workflow_preview import router as workflow_preview_router
router.include_router(workflow_preview_router)
